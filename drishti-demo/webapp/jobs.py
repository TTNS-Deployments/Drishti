"""Job records and the background runner that turns an upload into a described video.

One job = one uploaded video. Its files live in storage under "<job_id>/":
    job.json           the record below (status, progress, narration script)
    original.<ext>     the upload
    subtitles.srt      optional upload
    poster.jpg         a still for the library tile
    described.mp4      the result
    narration.m4a      the narration on its own
    summary.m4a        a short spoken summary of the whole video (a separate download)
    semantic-information.json  what was understood: people, story timeline, summary, dialogue
    narration.vtt      the narration script as captions, for the player

Jobs run one at a time on a single background thread: describing and
narrating are rate-limited API calls and FFmpeg is memory-hungry, and the web
app shares its App Service plan with other apps. The web app must therefore
run in ONE process (gunicorn --workers 1, any number of threads), because
the queue and the job index live in that process's memory.
"""

import json
import logging
import queue
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from pipeline.frames import extract_frame_at
from pipeline.run import STAGES, run_pipeline_detailed
from pipeline.util import probe_media
from webapp import settings, voices

log = logging.getLogger("drishti.jobs")

FEATURED_ID = "featured"
MAX_ATTEMPTS = 2
CLEANUP_EVERY_SECONDS = 6 * 3600


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def provider_label():
    if config.USE_MOCK:
        return "mock"
    return "gemini" if config.DESCRIBE_PROVIDER == "gemini" else "azure"


def _fresh_progress():
    """Progress fields, reset whenever a job is (re)queued."""
    return {"stage": 0, "stage_name": None, "windows_total": None, "windows_done": 0, "slots": []}


def make_poster(video_path, poster_path, duration):
    at = min(1.0, (duration or 0) / 2)
    try:
        extract_frame_at(video_path, at, poster_path)
        return Path(poster_path).is_file()
    except Exception:  # a missing poster is cosmetic
        log.warning("Could not extract a poster from %s", video_path, exc_info=True)
        return False


def build_vtt(slots):
    def ts(seconds):
        ms = int(round(seconds * 1000))
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"

    lines = ["WEBVTT", ""]
    for i, slot in enumerate(slots, 1):
        length = slot.get("audio_duration") or slot.get("max_duration") or 2.0
        lines += [str(i), f"{ts(slot['start'])} --> {ts(slot['start'] + length)}", slot["text"], ""]
    return "\n".join(lines)


class JobManager:
    def __init__(self, storage):
        self.storage = storage
        self._lock = threading.RLock()
        self._jobs = {}
        self._queue = queue.Queue()
        self._worker = None
        self._load()

    # ------------------------------------------------------------------ records
    def _load(self):
        for key in self.storage.list_keys("/job.json"):
            data = self.storage.get_bytes(key)
            try:
                job = json.loads(data)
                self._jobs[job["id"]] = job
            except (TypeError, ValueError, KeyError):
                log.warning("Skipping unreadable job record %s", key)

    def _save(self, job):
        job["updated_at"] = _now()
        self.storage.put_bytes(f"{job['id']}/job.json", json.dumps(job, indent=1).encode("utf-8"))

    def _update(self, job_id, **changes):
        with self._lock:
            job = self._jobs[job_id]
            job.update(changes)
            self._save(job)
            return dict(job)

    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return json.loads(json.dumps(job)) if job else None

    def list(self):
        with self._lock:
            jobs = [dict(j) for j in self._jobs.values() if not j.get("featured")]
        return sorted(jobs, key=lambda j: j["created_at"], reverse=True)

    def featured(self):
        return self.get(FEATURED_ID)

    def queue_position(self, job_id):
        with self._lock:
            waiting = sorted(
                (j for j in self._jobs.values() if j["status"] == "queued"), key=lambda j: j["created_at"]
            )
            running = any(j["status"] == "running" for j in self._jobs.values())
        for i, job in enumerate(waiting):
            if job["id"] == job_id:
                return i + (1 if running else 0)
        return 0

    # ------------------------------------------------------------------ actions
    def create(self, video_path, original_name, title, srt_path=None):
        """Store an uploaded video (already validated) and queue it."""
        info = probe_media(video_path)
        job_id = uuid.uuid4().hex[:12]
        ext = Path(original_name).suffix.lower() or ".mp4"
        job = {
            "id": job_id,
            "title": title or Path(original_name).stem,
            "source_name": original_name,
            "original_key": f"{job_id}/original{ext}",
            "has_srt": bool(srt_path),
            "has_poster": False,
            "video_duration": info["duration"],
            "has_audio": info["has_audio"],
            "status": "queued",
            **_fresh_progress(),
            "warnings": [],
            "voice": None,
            "temperature": None,
            "has_narration": False,
            "has_summary": False,
            "summary": None,
            "has_semantic": False,
            "semantic": None,
            "error": None,
            "provider": provider_label(),
            "attempts": 0,
            "featured": False,
            "created_at": _now(),
            "started_at": None,
            "finished_at": None,
        }
        self.storage.put_file(job["original_key"], video_path)
        if srt_path:
            self.storage.put_file(f"{job_id}/subtitles.srt", srt_path)
        with tempfile.TemporaryDirectory() as tmp:
            poster = Path(tmp) / "poster.jpg"
            if make_poster(video_path, poster, info["duration"]):
                self.storage.put_file(f"{job_id}/poster.jpg", poster)
                job["has_poster"] = True
        with self._lock:
            self._jobs[job_id] = job
            self._save(job)
        self._queue.put(job_id)
        return dict(job)

    def retry(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["status"] != "failed" or job.get("featured"):
                return False
            job.update(status="queued", error=None, warnings=[], attempts=0, finished_at=None,
                       provider=provider_label(), **_fresh_progress())
            self._save(job)
        self._queue.put(job_id)
        return True

    def delete(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.get("featured") or job["status"] == "running":
                return False
            del self._jobs[job_id]
        self.storage.delete_prefix(job_id)
        return True

    def cleanup_expired(self):
        """Delete finished jobs older than RETENTION_DAYS (never the showcase)."""
        if settings.RETENTION_DAYS <= 0:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=settings.RETENTION_DAYS)
        with self._lock:
            expired = [
                j["id"] for j in self._jobs.values()
                if not j.get("featured") and j["status"] in ("done", "failed")
                and datetime.fromisoformat(j["created_at"]) < cutoff
            ]
        for job_id in expired:
            try:
                self.delete(job_id)
            except Exception:
                log.warning("Could not delete expired job %s", job_id, exc_info=True)
        if expired:
            log.info("Deleted %d job(s) older than %d days", len(expired), settings.RETENTION_DAYS)
        return len(expired)

    def remove_featured(self):
        """Delete the stored showcase job, if any (used when SHOW_FEATURED is off)."""
        with self._lock:
            if self._jobs.pop(FEATURED_ID, None) is None:
                return False
        self.storage.delete_prefix(FEATURED_ID)
        return True

    def ensure_featured(self):
        """Seed the award-winning sample as a read-only showcase job (once)."""
        if self.featured() or not (settings.FEATURED_ORIGINAL.is_file() and settings.FEATURED_DESCRIBED.is_file()):
            return
        info = probe_media(settings.FEATURED_ORIGINAL)
        job = {
            "id": FEATURED_ID,
            "title": "Award-winning showcase",
            "source_name": settings.FEATURED_ORIGINAL.name,
            "original_key": f"{FEATURED_ID}/original.mp4",
            "has_srt": False,
            "has_poster": False,
            "video_duration": info["duration"],
            "has_audio": info["has_audio"],
            "status": "done",
            "stage": len(STAGES),
            "stage_name": STAGES[-1],
            "windows_total": None,
            "windows_done": 0,
            "slots": [],
            "voice": "en-US-AriaNeural",
            "temperature": None,
            "has_narration": False,
            "has_summary": False,
            "summary": None,
            "has_semantic": False,
            "semantic": None,
            "warnings": [],
            "error": None,
            "provider": "azure",
            "attempts": 1,
            "featured": True,
            "created_at": _now(),
            "started_at": None,
            "finished_at": _now(),
        }
        self.storage.put_file(job["original_key"], settings.FEATURED_ORIGINAL)
        self.storage.put_file(f"{FEATURED_ID}/described.mp4", settings.FEATURED_DESCRIBED)
        with tempfile.TemporaryDirectory() as tmp:
            poster = Path(tmp) / "poster.jpg"
            if make_poster(settings.FEATURED_ORIGINAL, poster, info["duration"]):
                self.storage.put_file(f"{FEATURED_ID}/poster.jpg", poster)
                job["has_poster"] = True
        with self._lock:
            self._jobs[FEATURED_ID] = job
            self._save(job)

    # ------------------------------------------------------------------ worker
    def start(self):
        """Start the worker thread and requeue work interrupted by a restart."""
        if self._worker:
            return
        with self._lock:
            pending = sorted(
                (j for j in self._jobs.values() if j["status"] in ("queued", "running")),
                key=lambda j: j["created_at"],
            )
            for job in pending:
                if job["status"] == "running" and job.get("attempts", 0) >= MAX_ATTEMPTS:
                    job.update(status="failed", error="Stopped by an app restart, twice. Try again.",
                               finished_at=_now())
                    self._save(job)
                    continue
                job.update(status="queued", **_fresh_progress())
                self._save(job)
                self._queue.put(job["id"])
        self._worker = threading.Thread(target=self._work, name="drishti-worker", daemon=True)
        self._worker.start()

    def _work(self):
        last_cleanup = 0.0
        while True:
            if time.monotonic() - last_cleanup > CLEANUP_EVERY_SECONDS:
                last_cleanup = time.monotonic()
                try:
                    self.cleanup_expired()
                except Exception:
                    log.exception("Retention cleanup failed")
            try:
                job_id = self._queue.get(timeout=600)
            except queue.Empty:
                continue
            try:
                job = self.get(job_id)
                if job and job["status"] == "queued":
                    self._process(job)
            except Exception:  # never let the worker die
                log.exception("Job %s crashed the worker loop", job_id)
            finally:
                self._queue.task_done()

    def _process(self, job):
        job_id = job["id"]
        voice = voices.load(self.storage)
        self._update(job_id, status="running", started_at=_now(), attempts=job.get("attempts", 0) + 1,
                     provider=provider_label(), voice=voice["voice"],
                     temperature=voice["temperature"] if voices.is_hd_voice(voice["voice"]) else None)
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="drishti_job_") as tmp:
                tmp = Path(tmp)
                video = tmp / Path(job["original_key"]).name
                self.storage.download_to(job["original_key"], video)
                srt = None
                if job.get("has_srt"):
                    srt = tmp / "subtitles.srt"
                    self.storage.download_to(f"{job_id}/subtitles.srt", srt)

                described = []

                def on_progress(event, **data):
                    if event == "stage":
                        self._update(job_id, stage=data["index"], stage_name=data["name"])
                    elif event == "windows":
                        self._update(job_id, windows_total=data["total"])
                    elif event == "described":
                        described.extend(data["lines"])
                        self._update(job_id, slots=list(described), windows_done=data["index"] + 1)
                    elif event == "warning":
                        with self._lock:
                            warnings = self._jobs[job_id]["warnings"] + [data["message"]]
                        self._update(job_id, warnings=warnings)

                out = tmp / "described.mp4"
                narration = tmp / "narration.m4a"
                summary = tmp / "summary.m4a"
                semantic = tmp / "semantic-information.json"
                result = run_pipeline_detailed(
                    video, srt_path=srt, out_path=out, on_progress=on_progress, narration_path=narration,
                    voice=voice["voice"], temperature=voice["temperature"], summary_path=summary,
                    semantic_path=semantic,
                )
                self.storage.put_file(f"{job_id}/described.mp4", out)
                self.storage.put_file(f"{job_id}/narration.m4a", narration)
                if result["summary_path"]:
                    self.storage.put_file(f"{job_id}/summary.m4a", summary)
                if result["semantic_path"]:
                    self.storage.put_file(f"{job_id}/semantic-information.json", semantic)
                self.storage.put_bytes(f"{job_id}/narration.vtt", build_vtt(result["slots"]).encode("utf-8"))
                self._update(
                    job_id, status="done", slots=result["slots"], has_narration=True,
                    has_summary=bool(result["summary_path"]), summary=result["summary"],
                    has_semantic=bool(result["semantic_path"]), semantic=result["semantic"],
                    dialogue_source=result["dialogue_source"], finished_at=_now(),
                    processing_seconds=round(time.monotonic() - started, 1),
                )
                log.info("Job %s done in %.0fs", job_id, time.monotonic() - started)
        except Exception as exc:
            log.exception("Job %s failed", job_id)
            self._update(job_id, status="failed", error=_friendly_error(exc), finished_at=_now())


def _friendly_error(exc):
    text = str(exc).strip() or type(exc).__name__
    if "429" in text or "RESOURCE_EXHAUSTED" in text or "RateLimit" in text:
        return "The description service is rate-limited right now. Wait a few minutes and try again."
    if "CalledProcessError" in type(exc).__name__ or "ffmpeg" in text.lower():
        return "The video could not be processed. Check that it is a valid video file and try again."
    return text[:500]
