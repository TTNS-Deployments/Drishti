"""Stage 3: understand the whole video before any line is written.

The audio description narrates the pauses between dialogue one shot at a
time, so on its own each request sees only a few seconds of picture and never
hears what anyone says. This stage looks at the whole clip once and returns:

- a story guide: the people (how they look, their name if the dialogue or the
  screen gives one, and when), and a timeline of what happens. Describe gets
  the part of it that has already happened at each pause, plus the dialogue
  spoken just before it, so lines can use names once they are known, keep
  people consistent across cuts, follow the plot and avoid repeating what was
  just said, without ever giving away what comes later;
- a short spoken summary of the whole video, voiced later as its own audio
  file (never mixed into the video).

What the model is given: frames sampled across the whole runtime, each with
its time; and the dialogue, from the uploaded SRT if there is one, otherwise
a transcript from Azure Speech fast transcription (the same Speech key).

USE_MOCK returns a canned understanding, like the other stages.
"""

import json
import re
import subprocess
import time
from pathlib import Path

import requests

import config
from pipeline.describe import _get_azure_client, _image_data_url, _with_rate_limit_retry
from pipeline.frames import extract_frame_at
from pipeline.narrate import narrate
from pipeline.timing import _SRT_TIME_RE
from pipeline.util import ffmpeg_bin, has_audio_stream

TRANSCRIBE_API_VERSION = "2025-10-15"
TRANSCRIBE_MAX_ATTEMPTS = 4
MAX_DIALOGUE_CHARS = 20000     # ~10 minutes of talk; longer transcripts are cut
SUMMARY_LUFS = -16             # spoken-word loudness for the downloadable summary
DIALOGUE_BEFORE_SECONDS = 25   # dialogue Describe sees from just before a pause
MAX_GUIDE_EVENTS = 12          # most recent story events Describe sees
SPEECH_JOIN_SECONDS = 0.4      # word gaps shorter than this count as one stretch of speech

_MOCK_UNDERSTANDING = {
    "summary": (
        "This is a mock summary of the whole video. A man walks toward a window as the scene "
        "shifts to a busy street, where two people sit and talk at a table. A car pulls up "
        "outside, and the story ends with a door slowly opening."
    ),
    "people": [{"description": "a man in a dark coat", "name": "", "first_seen": 0.0, "named_at": -1}],
    "story": [{"time": 0.0, "event": "A man walks toward a window."}],
}

_SYSTEM_PROMPT = (
    "You watch a whole video once, through frames sampled across it and its dialogue, so "
    "that it can be described to blind and low-vision viewers. You get frames in time "
    "order, each labelled with its time, and the dialogue as subtitles or as an automatic "
    "transcript (which can contain recognition errors and does not say who is speaking).\n\n"
    "Return three things.\n\n"
    "people: every person who matters to the story. description is how they look, short "
    "and distinctive enough to tell them apart (for example 'a young woman in a red "
    "sari'). name is their name only if it is spoken in the dialogue or shown on screen, "
    "otherwise empty; never guess one. first_seen is the time in seconds they first "
    "appear; named_at is the time in seconds the name is first spoken or shown, or -1.\n\n"
    "story: what happens, in time order, as short factual events with the time in seconds "
    "each happens. Use both the pictures and the dialogue. About one event per important "
    "moment; no interpretation the material doesn't support.\n\n"
    "summary: a short spoken summary of the whole video for a listener, read aloud by an "
    "expressive narrator. Cover, in order and only as far as the material supports it: "
    "what kind of video it is and its setting; the main people, by name only if a name "
    "is known; what happens from beginning to end; and how it ends or what its point is. "
    "Mention the mood when the pictures and dialogue make it clear. Write flowing spoken "
    "prose: no headings, lists, markdown, quotation marks, exclamation marks or times. "
    "Never quote the dialogue or say which words are or aren't heard (the transcript can be "
    "incomplete); at most, give the gist of what is said in your own words.\n\n"
    "Mention skin colour or ethnicity either for every main person or for none; by default, "
    "leave it out. "
    "Stay accurate everywhere: never invent names, relationships, motives or events. When "
    "something is unclear, leave it out. If the dialogue is in another language, still "
    "write everything in English."
)

_UNDERSTANDING_FORMAT = {
    "type": "json_schema",
    "name": "video_understanding",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "people": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string"},
                        "name": {"type": "string"},
                        "first_seen": {"type": "number"},
                        "named_at": {"type": "number"},
                    },
                    "required": ["description", "name", "first_seen", "named_at"],
                    "additionalProperties": False,
                },
            },
            "story": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"time": {"type": "number"}, "event": {"type": "string"}},
                    "required": ["time", "event"],
                    "additionalProperties": False,
                },
            },
            "summary": {"type": "string"},
        },
        "required": ["people", "story", "summary"],
        "additionalProperties": False,
    },
}

_JSON_INSTRUCTION = (
    'Respond with ONLY compact JSON, no markdown fences: {"people": [{"description": "...", '
    '"name": "", "first_seen": <seconds>, "named_at": <seconds or -1>}], "story": [{"time": '
    '<seconds>, "event": "..."}], "summary": "..."}'
)


# ---------------------------------------------------------------- public API
def understand_video(video_path, scene_frames, video_duration, work_dir, srt_path=None, on_warning=None,
                     dialogue=None):
    """Look at the whole video once. Returns
    {"summary", "people", "story", "dialogue": [(t, text)], "dialogue_source", "frames"}.
    dialogue_source is "subtitles", "transcript" or "none".
    dialogue: the result of collect_dialogue() if the caller already has it."""
    warn = on_warning or (lambda message: None)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    frames = pick_frames(video_path, scene_frames, video_duration, work_dir / "frames")
    if dialogue is None:
        dialogue = collect_dialogue(video_path, srt_path, work_dir, warn)
    dialogue, source = dialogue["lines"], dialogue["source"]

    if config.USE_MOCK:
        data = json.loads(json.dumps(_MOCK_UNDERSTANDING))
    else:
        parts = _request_parts(frames, dialogue, source, video_duration)
        raw = _ask_gemini(parts) if config.DESCRIBE_PROVIDER == "gemini" else _ask_azure(parts)
        data = _parse(raw)

    return {**data, "dialogue": dialogue, "dialogue_source": source, "frames": len(frames)}


def semantic_information(understanding, video_duration):
    """What Understand found, as a plain document to save beside the job: the summary,
    the people (a name only where the video gives one), the story timeline and the
    dialogue it read. Times are in seconds from the start of the video."""
    if config.USE_MOCK:
        model = "mock"
    elif config.DESCRIBE_PROVIDER == "gemini":
        model = "gemini"
    else:
        model = config.AZURE_OPENAI_DEPLOYMENT or "azure-openai"
    people = []
    for p in understanding.get("people", []):
        named_at = p.get("named_at", -1)
        people.append({
            "description": p.get("description", ""),
            "name": (p.get("name") or "").strip() or None,
            "first_seen_seconds": round(float(p.get("first_seen", 0) or 0), 2),
            "named_at_seconds": round(float(named_at), 2) if named_at is not None and named_at >= 0 else None,
        })
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "model": model,
        "video_duration_seconds": round(float(video_duration), 2),
        "frames_analysed": understanding.get("frames", 0),
        "dialogue_source": understanding.get("dialogue_source", "none"),
        "summary": understanding.get("summary", ""),
        "people": people,
        "story": [
            {"time_seconds": round(float(e.get("time", 0) or 0), 2), "event": e.get("event", "")}
            for e in understanding.get("story", [])
        ],
        "dialogue": [{"time_seconds": round(float(t), 2), "text": text} for t, text in understanding.get("dialogue", [])],
    }


def story_guide(understanding, start, end):
    """The part of the story guide Describe may use for the pause [start, end]:
    only what has already happened, so a line never gives away what comes later.
    Returns None when there is nothing useful to say."""
    if not understanding:
        return None
    sections = []

    people = []
    for p in understanding.get("people", []):
        if p.get("first_seen", 0) > end:
            continue
        name = p.get("name", "").strip()
        named_at = p.get("named_at", -1)
        known = name and 0 <= named_at <= start
        people.append(f"- {p['description']}" + (f" (named {name})" if known else ""))
    if people:
        sections.append("People seen so far:\n" + "\n".join(people))

    events = [e for e in understanding.get("story", []) if e.get("time", 0) < start]
    if events:
        events = events[-MAX_GUIDE_EVENTS:]
        sections.append("What has happened so far:\n" + "\n".join(
            f"[{_clock(e['time'])}] {e['event']}" for e in events))

    said = [(t, text) for t, text in understanding.get("dialogue", [])
            if start - DIALOGUE_BEFORE_SECONDS <= t < start]
    if said:
        sections.append("Dialogue just before this stretch:\n" + "\n".join(f"- {text}" for _, text in said))

    return "\n".join(sections) if sections else None


def make_summary_audio(text, out_path, work_dir, voice=None, temperature=None):
    """Voice the summary and write it as an .m4a at a steady spoken-word loudness.
    Returns the audio duration in seconds."""
    wav_path, duration = narrate(text, Path(work_dir) / "summary.wav", voice=voice, temperature=temperature)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    encode = ["-ar", "48000", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out_path)]
    try:
        subprocess.run(
            [ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(wav_path),
             "-af", f"loudnorm=I={SUMMARY_LUFS}:TP=-1.5:LRA=11", *encode],
            check=True, capture_output=True,
        )
    except subprocess.CalledProcessError:
        # loudnorm can fail on near-silent input; keep the recording at its own level instead.
        subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(wav_path), *encode], check=True)
    return duration


# ---------------------------------------------------------------- frames
def pick_frames(video_path, scene_frames, video_duration, frames_dir, limit=None):
    """Up to `limit` (time, path) frames spread over the whole video.

    Scene-change frames come first; when there are fewer than `limit`, evenly
    spaced frames fill the long stretches between them (a slow scene with no
    cuts would otherwise be represented by a single frame)."""
    limit = max(limit or config.UNDERSTAND_MAX_FRAMES, 2)
    frames = sorted(scene_frames)
    if len(frames) < limit and video_duration:
        frames_dir = Path(frames_dir)
        frames_dir.mkdir(parents=True, exist_ok=True)
        step = video_duration / limit
        for k in range(limit):
            t = round((k + 0.5) * step, 2)
            if any(abs(t - ts) < step / 2 for ts, _ in frames):
                continue
            path = frames_dir / f"even_{k:03d}.jpg"
            try:
                extract_frame_at(video_path, t, path)
            except subprocess.CalledProcessError:
                continue
            if path.is_file():
                frames.append((t, str(path)))
        frames.sort()
    if len(frames) > limit:
        # Keep the first and the last, spread the rest evenly.
        idx = sorted({round(i * (len(frames) - 1) / (limit - 1)) for i in range(limit)})
        frames = [frames[i] for i in idx]
    return frames


# ---------------------------------------------------------------- dialogue
def collect_dialogue(video_path, srt_path, work_dir, warn):
    """The dialogue of the video: {"lines": [(start_seconds, text), ...],
    "spans": [(start, end), ...] when speech is heard (word timings), "source"}.
    source is "subtitles", "transcript" or "none"."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    if srt_path and Path(srt_path).is_file():
        lines = parse_srt_text(srt_path)
        if lines:
            return {"lines": lines, "spans": [], "source": "subtitles"}  # timing reads the SRT itself
    if config.USE_MOCK or not config.TRANSCRIBE_DIALOGUE or not has_audio_stream(video_path):
        return {"lines": [], "spans": [], "source": "none"}
    try:
        lines, spans = transcribe(video_path, work_dir)
        return {"lines": lines, "spans": spans, "source": "transcript"}
    except Exception as exc:  # timing falls back to voice detection, understanding to the pictures
        warn(f"Could not transcribe the dialogue, so pauses come from voice detection alone and the video "
             f"was understood from its pictures only ({exc}).")
        return {"lines": [], "spans": [], "source": "none"}


def parse_srt_text(srt_path):
    """[(start_seconds, text), ...] from an SRT file, in time order."""
    raw = Path(srt_path).read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
    lines = []
    for block in re.split(r"\n\s*\n", raw):
        match = _SRT_TIME_RE.search(block)
        if not match:
            continue
        h, m, s, ms = (int(g) for g in match.groups()[:4])
        text = re.sub(r"<[^>]+>|\{[^}]+\}", "", block[match.end():])  # formatting tags
        text = " ".join(text.split())
        if text:
            lines.append((h * 3600 + m * 60 + s + ms / 1000, text))
    return sorted(lines)


def transcribe(video_path, work_dir):
    """Transcript of the soundtrack through Azure Speech fast transcription.
    Returns ([(start_seconds, text), ...], [(start, end) of speech, ...]); the
    spans come from word timings, so the pauses inside a phrase stay narratable."""
    if not config.AZURE_SPEECH_KEY or not config.AZURE_SPEECH_REGION:
        raise RuntimeError("Azure Speech is not configured")
    audio_path = Path(work_dir) / "dialogue.wav"
    subprocess.run(
        [ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(video_path), "-vn",
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(audio_path)],
        check=True,
    )
    url = (f"https://{config.AZURE_SPEECH_REGION}.api.cognitive.microsoft.com/speechtotext/"
           f"transcriptions:transcribe?api-version={TRANSCRIBE_API_VERSION}")
    definition = {"locales": config.TRANSCRIBE_LOCALES, "profanityFilterMode": "None"}
    headers = {"Ocp-Apim-Subscription-Key": config.AZURE_SPEECH_KEY, "User-Agent": "drishti"}

    for attempt in range(1, TRANSCRIBE_MAX_ATTEMPTS + 1):
        with open(audio_path, "rb") as audio:
            resp = requests.post(
                url, headers=headers, timeout=600,
                files={"audio": ("dialogue.wav", audio, "audio/wav"),
                       "definition": (None, json.dumps(definition), "application/json")},
            )
        if resp.status_code == 200:
            break
        retryable = resp.status_code == 429 or resp.status_code >= 500
        if not retryable or attempt == TRANSCRIBE_MAX_ATTEMPTS:
            raise RuntimeError(f"HTTP {resp.status_code} {resp.text[:200]}")
        delay = float(resp.headers.get("Retry-After") or 2 ** attempt)
        print(f"      transcription throttled (HTTP {resp.status_code}), retrying in {delay:.0f}s...")
        time.sleep(delay)

    phrases = resp.json().get("phrases", [])
    lines, spans = [], []
    for p in phrases:
        text = " ".join(str(p.get("text", "")).split())
        if not text:
            continue
        lines.append((p.get("offsetMilliseconds", 0) / 1000, text))
        words = p.get("words") or [p]
        for w in words:
            start = w.get("offsetMilliseconds", 0) / 1000
            spans.append((start, start + w.get("durationMilliseconds", 0) / 1000))
    return sorted(lines), _merge_spans(spans)


def _merge_spans(spans, join_under=SPEECH_JOIN_SECONDS):
    """Join word spans separated by less than join_under seconds."""
    merged = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if merged and start - merged[-1][1] < join_under:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


# ---------------------------------------------------------------- the request
def _clock(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _request_parts(frames, dialogue, source, video_duration):
    """The user message as an ordered list of ("text", str) / ("image", path)."""
    words = config.SUMMARY_WORDS
    parts = [("text", (
        f"The video is {_clock(video_duration)} ({video_duration:.0f} seconds) long. The summary "
        f"should be about {words} words (at most {int(words * 1.2)}), about {round(words / 2.5)} "
        "seconds when spoken."
    ))]
    if dialogue:
        label = "Dialogue (subtitles)" if source == "subtitles" else (
            "Dialogue (automatic transcript; speakers not identified, may contain errors)")
        body = "\n".join(f"[{t:.1f}s] {text}" for t, text in dialogue)
        if len(body) > MAX_DIALOGUE_CHARS:
            body = body[:MAX_DIALOGUE_CHARS].rsplit("\n", 1)[0] + "\n[... dialogue cut for length ...]"
        parts.append(("text", f"{label}:\n{body}"))
    else:
        parts.append(("text", "Dialogue: none available (no subtitles, and no speech was transcribed)."))

    parts.append(("text", f"{len(frames)} frames from across the video, in time order:"))
    for t, path in frames:
        parts.append(("text", f"Frame at {t:.1f}s"))
        parts.append(("image", path))
    return parts


def _parse(raw):
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    data = json.loads(text)
    people = [
        {"description": " ".join(str(p.get("description", "")).split()),
         "name": " ".join(str(p.get("name", "")).split()),
         "first_seen": float(p.get("first_seen") or 0),
         "named_at": float(p.get("named_at") if p.get("named_at") is not None else -1)}
        for p in data.get("people", []) if isinstance(p, dict) and p.get("description")
    ]
    story = sorted(
        ({"time": float(e.get("time") or 0), "event": " ".join(str(e.get("event", "")).split())}
         for e in data.get("story", []) if isinstance(e, dict) and e.get("event")),
        key=lambda e: e["time"],
    )
    summary = " ".join(str(data.get("summary", "")).split())
    if not summary:
        raise RuntimeError("The video understanding came back without a summary.")
    return {"summary": summary, "people": people, "story": story}


def _ask_azure(parts):
    client = _get_azure_client()
    content = []
    for kind, value in parts:
        if kind == "text":
            content.append({"type": "input_text", "text": value})
        else:
            content.append({"type": "input_image", "image_url": _image_data_url(value),
                            "detail": config.UNDERSTAND_IMAGE_DETAIL})
    response = _with_rate_limit_retry(
        lambda: client.responses.create(
            model=config.AZURE_OPENAI_DEPLOYMENT,
            instructions=_SYSTEM_PROMPT,
            input=[{"role": "user", "content": content}],
            reasoning={"effort": config.UNDERSTAND_REASONING_EFFORT},
            text={"format": _UNDERSTANDING_FORMAT, "verbosity": "low"},
            max_output_tokens=config.UNDERSTAND_MAX_OUTPUT_TOKENS,
            store=False,
        )
    )
    text = (response.output_text or "").strip()
    if not text:
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None) or response.status
        raise RuntimeError(
            f"Azure OpenAI returned no understanding of the video ({reason}). If this is "
            f"max_output_tokens, raise UNDERSTAND_MAX_OUTPUT_TOKENS or lower UNDERSTAND_REASONING_EFFORT."
        )
    return text


def _ask_gemini(parts):
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=config.GEMINI_API_KEY)

    def image_part(frame_path):
        with open(frame_path, "rb") as f:
            return types.Part.from_bytes(data=f.read(), mime_type="image/jpeg")

    contents = [value if kind == "text" else image_part(value) for kind, value in parts]
    response = _with_rate_limit_retry(
        lambda: client.models.generate_content(
            model="gemini-flash-latest", contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=_SYSTEM_PROMPT + "\n\n" + _JSON_INSTRUCTION,
                response_mime_type="application/json",
            ),
        )
    )
    return response.text
