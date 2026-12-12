"""Small shared helpers used across pipeline stages."""

import os
import re
import shutil
import subprocess
from functools import lru_cache

WORDS_PER_SECOND = 2.5
WORD_BUDGET_HEADROOM = 0.85

# Delivery styles en-US-AriaNeural supports via SSML <mstts:express-as>.
# Shared between describe.py (constrains what the model may choose) and
# narrate.py (validates before using it in SSML).
ARIA_STYLES = (
    "angry", "chat", "cheerful", "customerservice", "empathetic", "excited",
    "friendly", "hopeful", "narration-professional", "newscast-casual",
    "newscast-formal", "sad", "shouting", "terrified", "unfriendly", "whispering",
)
DEFAULT_NARRATION_STYLE = "narration-professional"

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+.*?: Audio:")
_VIDEO_STREAM_RE = re.compile(r"Stream #\d+:\d+.*?: Video:")


@lru_cache(maxsize=1)
def ffmpeg_bin():
    """Path of the ffmpeg executable.

    FFMPEG_BINARY wins if set; otherwise ffmpeg on PATH; otherwise the binary
    bundled with the imageio-ffmpeg wheel (App Service's Python image has no
    ffmpeg, so that wheel is how the deployed app gets one).
    """
    explicit = os.getenv("FFMPEG_BINARY", "").strip()
    if explicit:
        return explicit
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    try:
        import imageio_ffmpeg
    except ImportError as exc:  # pragma: no cover - depends on the machine
        raise RuntimeError("ffmpeg not found: install FFmpeg, or pip install imageio-ffmpeg") from exc
    # Look for the wheel's binary directly: imageio_ffmpeg.get_ffmpeg_exe() test-runs
    # it and gives up if it isn't executable, which happens when App Service runs the
    # app from a zip package that drops file modes.
    import glob

    candidates = sorted(glob.glob(os.path.join(os.path.dirname(imageio_ffmpeg.__file__), "binaries", "ffmpeg-*")))
    if not candidates:
        return imageio_ffmpeg.get_ffmpeg_exe()
    bundled = candidates[-1]
    if os.access(bundled, os.X_OK):
        return bundled
    # Not executable (read-only package mount): use an executable copy in the temp folder.
    import stat
    import tempfile

    copy = os.path.join(tempfile.gettempdir(), "drishti-ffmpeg", os.path.basename(bundled))
    if not os.access(copy, os.X_OK):
        os.makedirs(os.path.dirname(copy), exist_ok=True)
        shutil.copyfile(bundled, copy + ".part")
        os.chmod(copy + ".part", stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
        os.replace(copy + ".part", copy)
    return copy


def word_budget(duration, density=WORD_BUDGET_HEADROOM):
    """Approximate how many spoken words fit in `duration` seconds, scaled by
    `density` (the share of the time narration may fill) so the line fits
    comfortably and leaves the soundtrack some room."""
    return max(int(duration * WORDS_PER_SECOND * density), 3)


def probe_media(path):
    """Return {"duration": float|None, "has_audio": bool, "has_video": bool}.

    Uses `ffmpeg -i` (whose stream summary goes to stderr) rather than
    ffprobe, so only one binary is needed.
    """
    result = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-i", str(path)],
        capture_output=True, text=True,
    )
    info = result.stderr
    duration = None
    match = _DURATION_RE.search(info)
    if match:
        h, m, s = match.groups()
        duration = int(h) * 3600 + int(m) * 60 + float(s)
    return {
        "duration": duration,
        "has_audio": bool(_AUDIO_STREAM_RE.search(info)),
        "has_video": bool(_VIDEO_STREAM_RE.search(info)),
    }


def get_video_duration(video_path):
    """Return the duration of video_path in seconds."""
    duration = probe_media(video_path)["duration"]
    if duration is None:
        raise RuntimeError(f"Could not read the duration of {video_path}")
    return duration


def has_audio_stream(video_path):
    """Return True if video_path contains at least one audio stream."""
    return probe_media(video_path)["has_audio"]
