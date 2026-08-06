"""Small shared helpers used across pipeline stages."""

import subprocess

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


def word_budget(duration):
    """Approximate how many spoken words fit in `duration` seconds, with
    headroom so the resulting narration comfortably fits before speeding up
    or trimming becomes necessary."""
    return max(int(duration * WORDS_PER_SECOND * WORD_BUDGET_HEADROOM), 3)


def get_video_duration(video_path):
    """Return the duration of video_path in seconds, via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def has_audio_stream(video_path):
    """Return True if video_path contains at least one audio stream."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=index",
        "-of", "csv=p=0",
        str(video_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return bool(result.stdout.strip())
