"""Drishti web app: sign in, upload a video, watch it come back audio-described."""

import hmac
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (
    Flask, Response, abort, jsonify, redirect, render_template, request, session, url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

import config
from pipeline.narrate import narrate
from pipeline.run import STAGES
from pipeline.util import probe_media
from webapp import settings, voices
from webapp.jobs import JobManager
from webapp.storage import create_storage, guess_type

log = logging.getLogger("drishti.web")

DISPLAY_TZ = ZoneInfo(os.getenv("DISPLAY_TIME_ZONE", "Asia/Kolkata"))
MEDIA_KINDS = {
    "described": "described.mp4",
    "poster": "poster.jpg",
    "captions": "narration.vtt",
    "narration": "narration.m4a",
    "summary": "summary.m4a",
    "semantic": "semantic-information.json",
}
DOWNLOAD_SUFFIXES = {"described": "-described.mp4", "narration": "-narration.m4a", "summary": "-summary.m4a",
                    "semantic": "-semantic-information.json"}

# Voice previews call the paid Speech API: cap how often one session can ask.
PREVIEW_LIMIT = 20
PREVIEW_WINDOW_SECONDS = 300
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")

# Sign-in throttle: after LOCK_AFTER failures from one address, wait LOCK_SECONDS.
LOCK_AFTER = 5
LOCK_SECONDS = 60
_failures = {}
_failures_lock = threading.Lock()


def create_app(start_worker=True):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.update(
        SECRET_KEY=settings.SECRET_KEY,
        MAX_CONTENT_LENGTH=(settings.MAX_UPLOAD_MB + 2) * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.ENVIRONMENT_NAME != "local",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=settings.SESSION_HOURS),
    )

    storage = create_storage()
    jobs = JobManager(storage)
    try:
        if settings.SHOW_FEATURED:
            jobs.ensure_featured()
        else:
            jobs.remove_featured()
    except Exception:
        log.exception("Could not update the featured showcase")
    if start_worker:
        jobs.start()
    app.extensions["drishti_jobs"] = jobs
    app.extensions["drishti_storage"] = storage

    _register_template_helpers(app)
    _register_routes(app, jobs, storage)
    return app


# ---------------------------------------------------------------------- helpers
def _register_template_helpers(app):
    @app.template_filter("when")
    def when(iso):
        if not iso:
            return ""
        dt = datetime.fromisoformat(iso).astimezone(DISPLAY_TZ)
        return dt.strftime("%d %b %Y, %H:%M")

    @app.template_filter("clock")
    def clock(seconds):
        if seconds is None:
            return "–"
        seconds = int(round(seconds))
        m, s = divmod(seconds, 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    @app.context_processor
    def globals_():
        return {
            "csrf_token": _csrf_token(),
            "signed_in": bool(session.get("user")),
            "stages": STAGES,
            "max_upload_mb": settings.MAX_UPLOAD_MB,
            "max_video_minutes": settings.MAX_VIDEO_SECONDS // 60,
        }

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; "
            "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        if request.path.startswith(("/api/", "/jobs", "/login")):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp


def _csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _check_csrf():
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400, "Your session expired. Reload the page and try again.")


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("user"):
            if request.path.startswith(("/api/", "/media/")):
                abort(401)
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)

    return wrapper


def _auth_configured():
    return bool(settings.APP_USERNAME and settings.APP_PASSWORD)


def _credentials_match(username, password):
    user_ok = hmac.compare_digest(username.strip().lower().encode(), settings.APP_USERNAME.lower().encode())
    pass_ok = hmac.compare_digest(password.encode(), settings.APP_PASSWORD.encode())
    return user_ok and pass_ok


def _locked_out(addr):
    with _failures_lock:
        count, since = _failures.get(addr, (0, 0.0))
        if count >= LOCK_AFTER and time.monotonic() - since < LOCK_SECONDS:
            return True
        if count >= LOCK_AFTER:
            _failures.pop(addr, None)
        return False


def _record_failure(addr):
    with _failures_lock:
        count, _ = _failures.get(addr, (0, 0.0))
        _failures[addr] = (count + 1, time.monotonic())


def _safe_next(target):
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("studio")


def _preview_allowed():
    now = time.time()
    recent = [t for t in session.get("previews", []) if now - t < PREVIEW_WINDOW_SECONDS]
    if len(recent) >= PREVIEW_LIMIT:
        session["previews"] = recent
        return False
    session["previews"] = recent + [now]
    return True


def _speech_error(exc):
    text = str(exc)
    if "HTTP 400" in text or "HTTP 404" in text:
        return "Azure Speech doesn't offer that voice in this region. Try another one."
    if "HTTP 401" in text or "HTTP 403" in text:
        return "Azure Speech rejected the key. Check the Speech settings of the app."
    if "HTTP 429" in text:
        return "Azure Speech is busy. Try again in a moment."
    if "AZURE_SPEECH" in text:
        return "Azure Speech isn't configured for this app."
    return "The voice preview failed. Try again."


def _job_view(job, jobs):
    """Job record plus a few fields the pages and the status API need."""
    job = dict(job)
    job["queue_position"] = jobs.queue_position(job["id"]) if job["status"] == "queued" else 0
    job["stages"] = list(STAGES)
    job["words"] = sum(len(s["text"].split()) for s in job.get("slots", []))
    job["narrated_seconds"] = round(sum((s.get("audio_duration") or 0) for s in job.get("slots", [])), 1)
    job["voice_info"] = voices.describe(job["voice"]) if job.get("voice") else None
    return job


# ----------------------------------------------------------------------- routes
def _register_routes(app, jobs, storage):
    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user"):
            return redirect(_safe_next(request.args.get("next")))
        error = None
        username = ""
        if request.method == "POST":
            _check_csrf()
            addr = request.remote_addr or "?"
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            if not _auth_configured():
                error = "Sign-in is not configured yet: set APP_USERNAME and APP_PASSWORD."
            elif _locked_out(addr):
                error = "Too many attempts. Wait a minute and try again."
            elif not username.strip() or not password:
                error = "Enter your username and password to continue."
            elif _credentials_match(username, password):
                session.clear()
                session.permanent = True
                session["user"] = settings.APP_USERNAME
                return redirect(_safe_next(request.form.get("next")))
            else:
                _record_failure(addr)
                error = "Incorrect username or password. Please try again."
        status = 401 if error else 200
        return render_template(
            "login.html", error=error, username=username,
            next=request.values.get("next", ""), configured=_auth_configured(),
        ), status

    @app.post("/logout")
    def logout():
        _check_csrf()
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    @login_required
    def studio():
        return render_template("studio.html", jobs=jobs.list(), featured=jobs.featured())

    @app.post("/jobs")
    @login_required
    def create_job():
        _check_csrf()
        video = request.files.get("video")
        srt = request.files.get("srt")
        title = (request.form.get("title") or "").strip()[:120]

        def fail(message, code=400):
            return jsonify(error=message), code

        if not video or not video.filename:
            return fail("Choose a video to upload.")
        ext = Path(video.filename).suffix.lower()
        if ext not in settings.VIDEO_EXTENSIONS:
            return fail(f"Upload a video file ({', '.join(settings.VIDEO_EXTENSIONS)}).")
        if srt and srt.filename and Path(srt.filename).suffix.lower() != ".srt":
            return fail("Subtitles must be an .srt file.")

        with tempfile.TemporaryDirectory(prefix="drishti_upload_") as tmp:
            video_path = Path(tmp) / f"upload{ext}"
            video.save(video_path)
            info = probe_media(video_path)
            if not info["has_video"] or not info["duration"]:
                return fail("That file doesn't look like a playable video.")
            if info["duration"] > settings.MAX_VIDEO_SECONDS:
                return fail(f"Videos can be at most {settings.MAX_VIDEO_SECONDS // 60} minutes long.")
            srt_path = None
            if srt and srt.filename:
                srt_path = Path(tmp) / "subtitles.srt"
                srt.save(srt_path)
                if srt_path.stat().st_size > 2 * 1024 * 1024:
                    return fail("The subtitle file is too large.")
            job = jobs.create(video_path, Path(video.filename).name, title, srt_path)
        return jsonify(id=job["id"], url=url_for("job_page", job_id=job["id"])), 201

    @app.get("/jobs/<job_id>")
    @login_required
    def job_page(job_id):
        job = jobs.get(job_id) or abort(404)
        return render_template("job.html", job=_job_view(job, jobs))

    @app.post("/jobs/<job_id>/retry")
    @login_required
    def retry_job(job_id):
        _check_csrf()
        jobs.retry(job_id)
        return redirect(url_for("job_page", job_id=job_id))

    @app.post("/jobs/<job_id>/delete")
    @login_required
    def delete_job(job_id):
        _check_csrf()
        jobs.delete(job_id)
        return redirect(url_for("studio"))

    @app.get("/api/jobs/<job_id>")
    @login_required
    def job_status(job_id):
        job = jobs.get(job_id) or abort(404)
        return jsonify(_job_view(job, jobs))

    @app.get("/media/<job_id>/<kind>")
    @login_required
    def media(job_id, kind):
        job = jobs.get(job_id) or abort(404)
        if kind == "original":
            key = job["original_key"]
        elif kind in MEDIA_KINDS:
            key = f"{job_id}/{MEDIA_KINDS[kind]}"
        else:
            abort(404)
        download_name = None
        if request.args.get("download"):
            if kind == "original":
                suffix = "-original" + (Path(job["original_key"]).suffix or ".mp4")
            else:
                suffix = DOWNLOAD_SUFFIXES.get(kind)
            if suffix:
                download_name = f"{Path(job['title']).stem or 'video'}{suffix}"
        return _stream(storage, key, download_name)

    @app.get("/voices")
    @login_required
    def voices_page():
        current = voices.load(storage)
        catalog = [dict(v, hd=voices.is_hd_voice(v["name"])) for v in voices.CATALOG]
        in_catalog = any(v["name"] == current["voice"] for v in catalog)
        return render_template(
            "voices.html", catalog=catalog, samples=voices.SAMPLES, current=current,
            current_info=voices.describe(current["voice"]), in_catalog=in_catalog,
            defaults=voices.defaults(), max_chars=voices.MAX_PREVIEW_CHARS,
            mock=config.USE_MOCK, speech_region=config.AZURE_SPEECH_REGION,
        )

    @app.post("/api/voice-preview")
    @login_required
    def voice_preview():
        _check_csrf()
        data = request.get_json(silent=True) or {}
        voice = str(data.get("voice", "")).strip()
        text = " ".join(str(data.get("text", "")).split())
        if not voices.valid_voice_name(voice):
            return jsonify(error="Pick a voice from the list, or enter a valid Azure voice name."), 400
        if not text:
            return jsonify(error="Type something for the voice to read."), 400
        if len(text) > voices.MAX_PREVIEW_CHARS:
            return jsonify(error=f"Keep the sample under {voices.MAX_PREVIEW_CHARS} characters."), 400
        if not _preview_allowed():
            return jsonify(error="That's a lot of previews. Wait a few minutes and try again."), 429
        with tempfile.TemporaryDirectory(prefix="drishti_voice_") as tmp:
            try:
                path, _ = narrate(text, Path(tmp) / "preview.wav", voice=voice,
                                  temperature=voices.clamp_temperature(data.get("temperature")))
            except Exception as exc:
                log.warning("Voice preview failed for %s: %s", voice, exc)
                return jsonify(error=_speech_error(exc)), 502
            audio = Path(path).read_bytes()
        return Response(audio, mimetype="audio/wav", headers={"Cache-Control": "no-store"})

    @app.post("/api/voice-settings")
    @login_required
    def voice_settings():
        _check_csrf()
        data = request.get_json(silent=True) or {}
        if data.get("reset"):
            voices.reset(storage)
        else:
            voice = str(data.get("voice", "")).strip()
            if not voices.valid_voice_name(voice):
                return jsonify(error="That isn't a valid Azure voice name."), 400
            voices.save(storage, voice, data.get("temperature"))
        current = voices.load(storage)
        log.info("Narrator voice set to %s (temperature %s)", current["voice"], current["temperature"])
        return jsonify(current=current, info=voices.describe(current["voice"]))

    @app.errorhandler(400)
    @app.errorhandler(404)
    def _error(err):
        if request.path.startswith(("/api/", "/jobs")) and request.method == "POST":
            return jsonify(error=err.description), err.code
        return render_template("error.html", code=err.code, message=err.description), err.code

    @app.errorhandler(413)
    def _too_large(err):
        return jsonify(error=f"Files can be at most {settings.MAX_UPLOAD_MB} MB."), 413


def _stream(storage, key, download_name=None):
    """Serve a stored file with HTTP Range support (video seeking needs it)."""
    size = storage.size(key)
    if size is None:
        abort(404)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": guess_type(key),
        "Cache-Control": "private, max-age=3600",
    }
    if download_name:
        safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", download_name)
        headers["Content-Disposition"] = f'attachment; filename="{safe}"'

    start, end, status = 0, size - 1, 200
    match = _RANGE_RE.match(request.headers.get("Range", "").strip())
    if match and size > 0:
        first, last = match.groups()
        if first:
            start = int(first)
            end = min(int(last), size - 1) if last else size - 1
        elif last:
            start = max(size - int(last), 0)
        if start > end or start >= size:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1 if size else 0
    headers["Content-Length"] = str(length)
    return Response(storage.iter_range(key, start, length), status=status, headers=headers, direct_passthrough=True)
