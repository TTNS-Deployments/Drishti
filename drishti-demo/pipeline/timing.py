"""Stage 2: decide when narration should play.

Narration goes in stretches with no dialogue — not just stretches with no
audio at all. If an SRT is given, that's the gaps between subtitle blocks.
Otherwise, dialogue is detected directly from the audio with a voice-activity
model (Silero VAD via onnxruntime): this correctly keeps narrating under
background music or ambient noise, since it looks for *speech* specifically
rather than just "is it quiet" (a plain loudness threshold would wrongly
treat a musical score as "not silent" and stop narrating entirely). If there's
no audio track at all, the entire video counts as one narratable window.
Each window can span multiple scene changes; all the frames within it are
grouped into one slot so Describe can narrate the whole stretch as one
coherent, paced sequence.
"""

import math
import re
import subprocess
import tempfile
from pathlib import Path

from pipeline.frames import extract_frame_at
from pipeline.util import get_video_duration, has_audio_stream

MIN_GAP_SECONDS = 1.5
MAX_SLOT_DURATION = 20.0

VAD_MODEL_PATH = Path(__file__).parent / "models" / "silero_vad.onnx"
VAD_SAMPLE_RATE = 16000
VAD_CHUNK_SAMPLES = 512  # Silero's required chunk size at 16kHz (~32ms)
VAD_CONTEXT_SAMPLES = 64  # samples of prior-chunk context the model requires
VAD_SPEECH_THRESHOLD = 0.5
VAD_MIN_SPEECH_RUN_SECONDS = 0.3  # shorter "speech" blips are treated as noise, not dialogue

_SRT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})"
)


def build_timing_slots(video_path, scene_frames, srt_path=None, video_duration=None, frames_dir=None):
    """Build ordered, non-overlapping timing slots, one per silent window.

    video_path: path to the source video (used for audio silence detection).
    scene_frames: list of (timestamp_seconds, frame_image_path) from Stage 1.
    srt_path: optional path to an SRT file.
    frames_dir: where to write any fallback frames this stage extracts (see
        _frames_in_window). Defaults to a throwaway temp dir if not given.

    Returns: [{"start": float, "max_duration": float, "frame_paths": [str, ...]}, ...]
    """
    video_path = Path(video_path)
    if video_duration is None:
        video_duration = get_video_duration(video_path)
    frames_dir = Path(frames_dir) if frames_dir else Path(tempfile.mkdtemp(prefix="drishti_timing_"))
    frames_dir.mkdir(parents=True, exist_ok=True)

    windows = _find_silent_windows(video_path, video_duration, srt_path)
    if not windows:
        windows = _fallback_scene_windows(scene_frames, video_duration)

    slots = []
    for start, end in windows:
        for w_start, w_end in _split_long_window(start, end):
            frame_paths = _frames_in_window(scene_frames, w_start, w_end, video_path, frames_dir)
            slots.append(
                {"start": w_start, "max_duration": w_end - w_start, "frame_paths": frame_paths}
            )

    return sorted(slots, key=lambda s: s["start"])


def _find_silent_windows(video_path, video_duration, srt_path):
    if srt_path and Path(srt_path).exists():
        gaps = _find_srt_gaps(srt_path, video_duration)
        if gaps:
            return gaps

    if not has_audio_stream(video_path):
        return [(0.0, video_duration)]

    return _detect_non_speech_windows(video_path)


def _split_long_window(start, end):
    length = end - start
    if length <= MAX_SLOT_DURATION:
        return [(start, end)]

    n_chunks = math.ceil(length / MAX_SLOT_DURATION)
    chunk_len = length / n_chunks
    return [(start + i * chunk_len, start + (i + 1) * chunk_len) for i in range(n_chunks)]


def _frames_in_window(scene_frames, start, end, video_path, frames_dir):
    """Frames representing this window. Usually the scene-change frames that
    fall inside it — but a long continuous shot (no cut for tens of seconds)
    can leave a window with none, and reusing a stale frame from an earlier,
    unrelated window would show the model a snapshot from a different moment
    entirely. Instead, grab a fresh frame at this window's own timestamp."""
    frames = [path for ts, path in scene_frames if start <= ts < end]
    if not frames:
        fallback_path = frames_dir / f"fallback_{start:.2f}.jpg"
        extract_frame_at(video_path, start, fallback_path)
        frames = [str(fallback_path)]
    return frames


def _fallback_scene_windows(scene_frames, video_duration):
    """Last resort when no silent stretch is found anywhere: narrate at each
    scene change directly, same as if every scene were its own tiny window."""
    windows = []
    for i, (ts, _) in enumerate(scene_frames):
        end = scene_frames[i + 1][0] if i + 1 < len(scene_frames) else video_duration
        windows.append((ts, end))
    return windows


def _detect_non_speech_windows(video_path):
    """Use Silero VAD to find stretches with no spoken dialogue, regardless
    of background music/noise level. Returns (start, end) windows >=
    MIN_GAP_SECONDS."""
    import numpy as np
    import onnxruntime as ort

    audio = _extract_pcm(video_path)
    if len(audio) < VAD_CHUNK_SAMPLES:
        return []

    session = ort.InferenceSession(str(VAD_MODEL_PATH))
    state = np.zeros((2, 1, 128), dtype=np.float32)
    context = np.zeros((1, VAD_CONTEXT_SAMPLES), dtype=np.float32)
    sr = np.array(VAD_SAMPLE_RATE, dtype=np.int64)

    n_chunks = len(audio) // VAD_CHUNK_SAMPLES
    speech_flags = []
    for i in range(n_chunks):
        chunk = audio[i * VAD_CHUNK_SAMPLES:(i + 1) * VAD_CHUNK_SAMPLES].reshape(1, -1)
        x = np.concatenate([context, chunk], axis=1)
        out, state = session.run(["output", "stateN"], {"input": x, "state": state, "sr": sr})
        context = x[:, -VAD_CONTEXT_SAMPLES:]
        speech_flags.append(bool(out[0][0] > VAD_SPEECH_THRESHOLD))

    chunk_duration = VAD_CHUNK_SAMPLES / VAD_SAMPLE_RATE
    speech_flags = _smooth_speech_flags(speech_flags, chunk_duration)
    windows = _flags_to_non_speech_windows(speech_flags, chunk_duration)

    return [(start, end) for start, end in windows if end - start >= MIN_GAP_SECONDS]


def _extract_pcm(video_path):
    """Return the video's audio as raw mono 16kHz 16-bit PCM samples."""
    import numpy as np

    cmd = [
        "ffmpeg", "-i", str(video_path),
        "-ar", str(VAD_SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, check=True)
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def _smooth_speech_flags(flags, chunk_duration):
    """Absorb brief speech blips (shorter than VAD_MIN_SPEECH_RUN_SECONDS)
    into the surrounding non-speech run, so a stray misfire doesn't fragment
    an otherwise clean narratable stretch."""
    min_run = max(1, round(VAD_MIN_SPEECH_RUN_SECONDS / chunk_duration))
    smoothed = list(flags)

    i = 0
    while i < len(smoothed):
        if not smoothed[i]:
            i += 1
            continue
        j = i
        while j < len(smoothed) and smoothed[j]:
            j += 1
        if j - i < min_run:
            for k in range(i, j):
                smoothed[k] = False
        i = j

    return smoothed


def _flags_to_non_speech_windows(flags, chunk_duration):
    windows = []
    start = None
    for i, is_speech in enumerate(flags):
        t = i * chunk_duration
        if is_speech:
            if start is not None:
                windows.append((start, t))
                start = None
        elif start is None:
            start = t

    if start is not None:
        windows.append((start, len(flags) * chunk_duration))

    return windows


def _find_srt_gaps(srt_path, video_duration=None):
    """Parse an SRT file and return (gap_start, gap_end) for gaps >= MIN_GAP_SECONDS."""
    blocks = _parse_srt(srt_path)
    if not blocks:
        return []

    gaps = []

    if blocks[0][0] >= MIN_GAP_SECONDS:
        gaps.append((0.0, blocks[0][0]))

    for (_, prev_end), (next_start, _) in zip(blocks, blocks[1:]):
        if next_start - prev_end >= MIN_GAP_SECONDS:
            gaps.append((prev_end, next_start))

    if video_duration is not None:
        if video_duration - blocks[-1][1] >= MIN_GAP_SECONDS:
            gaps.append((blocks[-1][1], video_duration))

    return gaps


def _parse_srt(srt_path):
    """Return a sorted list of (start_seconds, end_seconds) for each subtitle block."""
    text = Path(srt_path).read_text(encoding="utf-8", errors="ignore")
    blocks = []
    for match in _SRT_TIME_RE.finditer(text):
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in match.groups())
        start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000
        end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000
        blocks.append((start, end))
    return sorted(blocks)
