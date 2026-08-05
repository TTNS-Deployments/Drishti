"""Stage 2: decide when narration should play.

Narration goes in silent stretches — periods with no dialogue — rather than
on every scene change. If an SRT is given, silence is the gaps between
subtitle blocks. Otherwise, silence is detected directly from the audio track
(or, if there's no audio track at all, the entire video counts as silent).
Each silent window can span multiple scene changes; all the frames within a
window are grouped into one slot so Describe can narrate the whole stretch
as one coherent, paced sequence.
"""

import math
import re
import subprocess
from pathlib import Path

from pipeline.util import get_video_duration, has_audio_stream

MIN_GAP_SECONDS = 1.5
MAX_SLOT_DURATION = 20.0
SILENCE_NOISE_DB = -30

_SRT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})"
)
_SILENCE_START_RE = re.compile(r"silence_start:\s*([\d.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([\d.]+)")


def build_timing_slots(video_path, scene_frames, srt_path=None, video_duration=None):
    """Build ordered, non-overlapping timing slots, one per silent window.

    video_path: path to the source video (used for audio silence detection).
    scene_frames: list of (timestamp_seconds, frame_image_path) from Stage 1.
    srt_path: optional path to an SRT file.

    Returns: [{"start": float, "max_duration": float, "frame_paths": [str, ...]}, ...]
    """
    video_path = Path(video_path)
    if video_duration is None:
        video_duration = get_video_duration(video_path)

    windows = _find_silent_windows(video_path, video_duration, srt_path)
    if not windows:
        windows = _fallback_scene_windows(scene_frames, video_duration)

    slots = []
    for start, end in windows:
        for w_start, w_end in _split_long_window(start, end):
            frame_paths = _frames_in_window(scene_frames, w_start, w_end)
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

    return _detect_audio_silence(video_path)


def _split_long_window(start, end):
    length = end - start
    if length <= MAX_SLOT_DURATION:
        return [(start, end)]

    n_chunks = math.ceil(length / MAX_SLOT_DURATION)
    chunk_len = length / n_chunks
    return [(start + i * chunk_len, start + (i + 1) * chunk_len) for i in range(n_chunks)]


def _frames_in_window(scene_frames, start, end):
    frames = [path for ts, path in scene_frames if start <= ts < end]
    if not frames:
        frames = [_nearest_frame(scene_frames, start)]
    return frames


def _nearest_frame(scene_frames, timestamp):
    """Pick the frame whose scene has already started by `timestamp`."""
    best = scene_frames[0][1]
    for ts, frame_path in scene_frames:
        if ts <= timestamp:
            best = frame_path
        else:
            break
    return best


def _fallback_scene_windows(scene_frames, video_duration):
    """Last resort when no silent stretch is found anywhere: narrate at each
    scene change directly, same as if every scene were its own tiny window."""
    windows = []
    for i, (ts, _) in enumerate(scene_frames):
        end = scene_frames[i + 1][0] if i + 1 < len(scene_frames) else video_duration
        windows.append((ts, end))
    return windows


def _detect_audio_silence(video_path):
    """Run ffmpeg's silencedetect filter and parse silent (start, end) ranges."""
    cmd = [
        "ffmpeg", "-i", str(video_path),
        "-af", f"silencedetect=noise={SILENCE_NOISE_DB}dB:d={MIN_GAP_SECONDS}",
        "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)

    windows = []
    pending_start = None
    for line in result.stderr.splitlines():
        start_match = _SILENCE_START_RE.search(line)
        if start_match:
            pending_start = float(start_match.group(1))
            continue
        end_match = _SILENCE_END_RE.search(line)
        if end_match and pending_start is not None:
            windows.append((pending_start, float(end_match.group(1))))
            pending_start = None

    if pending_start is not None:
        video_duration = get_video_duration(video_path)
        windows.append((pending_start, video_duration))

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
