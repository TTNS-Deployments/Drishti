"""Stage 2: decide when narration should play, and what each line describes.

Narration goes in stretches with no dialogue — not just stretches with no
audio at all. If an SRT is given, that's the gaps between subtitle blocks.
Otherwise, dialogue is detected directly from the audio with a voice-activity
model (Silero VAD via onnxruntime): this correctly keeps narrating under
background music or ambient noise, since it looks for *speech* specifically
rather than just "is it quiet". If there's no audio track at all, the entire
video counts as one narratable window.

Speech the caller already knows about (speech_spans: the word timings of the
dialogue transcript) is cut out of those windows too, so a line shouted over
loud music, which the voice-activity model can miss, still never gets
narration on top of it.

Each window is padded away from the surrounding dialogue (LEAD_IN after it
stops, TAIL_GAP before it resumes), then split into **beats**: one per scene
(cut to cut), with very short scenes merged so a line has time to be spoken
and long shots split into beats of at most MAX_BEAT_SECONDS, each with its own
frames. Describe writes one line per beat (or none, if nothing new happens)
and Narrate starts each line when its beat starts, so what's said matches
what's on screen.
"""

import math
import re
import subprocess
import tempfile
from pathlib import Path

from pipeline.frames import extract_frame_at
from pipeline.util import ffmpeg_bin, get_video_duration, has_audio_stream

MIN_GAP_SECONDS = 1.5          # shortest dialogue gap worth narrating
MAX_SLOT_DURATION = 30.0       # longest window sent to Describe in one request
LEAD_IN_SECONDS = 0.6          # breathing room after dialogue stops, so a line never jumps on its heels
TAIL_GAP_SECONDS = 0.5         # breathing room before dialogue resumes
MIN_USABLE_SECONDS = 2.5       # windows shorter than this after padding are skipped: room for
                               # about four unhurried words, so no line is squeezed into a short gap
MIN_BEAT_SECONDS = 2.5         # scenes shorter than this are merged with a neighbour
MAX_BEAT_SECONDS = 8.0         # long shots are split into beats no longer than this
MID_FRAME_AFTER_SECONDS = 5.0  # beats longer than this also get a frame from their middle
MAX_FRAMES_PER_BEAT = 3
SAME_FRAME_TOLERANCE = 0.3     # a scene frame this close to a beat start counts as its frame

VAD_MODEL_PATH = Path(__file__).parent / "models" / "silero_vad.onnx"
VAD_SAMPLE_RATE = 16000
VAD_CHUNK_SAMPLES = 512  # Silero's required chunk size at 16kHz (~32ms)
VAD_CONTEXT_SAMPLES = 64  # samples of prior-chunk context the model requires
VAD_SPEECH_THRESHOLD = 0.5
VAD_MIN_SPEECH_RUN_SECONDS = 0.3  # shorter "speech" blips are treated as noise, not dialogue

_SRT_TIME_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})"
)


def build_timing_slots(video_path, scene_frames, srt_path=None, video_duration=None, frames_dir=None,
                       speech_spans=None):
    """Build ordered, non-overlapping slots, one per narratable window.

    video_path: path to the source video (used for speech detection and frames).
    scene_frames: list of (timestamp_seconds, frame_image_path) from Stage 1.
    srt_path: optional path to an SRT file.
    frames_dir: where to write the extra frames this stage extracts.
    speech_spans: optional [(start, end), ...] of known dialogue (e.g. transcript
        word timings), kept free of narration in addition to what is detected.

    Returns: [{"start", "max_duration",
               "beats": [{"start", "end", "frames": [path, ...]}, ...],
               "frame_paths": [every frame of every beat, in order]}, ...]
    """
    video_path = Path(video_path)
    if video_duration is None:
        video_duration = get_video_duration(video_path)
    frames_dir = Path(frames_dir) if frames_dir else Path(tempfile.mkdtemp(prefix="drishti_timing_"))
    frames_dir.mkdir(parents=True, exist_ok=True)

    windows = _find_silent_windows(video_path, video_duration, srt_path)
    if speech_spans:
        windows = _subtract_spans(windows, speech_spans)
    if not windows:
        windows = _fallback_scene_windows(scene_frames, video_duration)

    slots = []
    for start, end in windows:
        start, end = _pad_window(start, end, video_duration)
        if end - start < MIN_USABLE_SECONDS:
            continue
        for w_start, w_end in _split_long_window(start, end):
            beats = _beats_for_window(scene_frames, w_start, w_end, video_path, frames_dir)
            slots.append({
                "start": w_start,
                "max_duration": w_end - w_start,
                "beats": beats,
                "frame_paths": [f for beat in beats for f in beat["frames"]],
            })

    return sorted(slots, key=lambda s: s["start"])


def _subtract_spans(windows, spans):
    """Cut known speech spans out of the windows, keeping pieces >= MIN_GAP_SECONDS."""
    spans = sorted((s, e) for s, e in spans if e > s)
    result = []
    for start, end in windows:
        pieces = [(start, end)]
        for s, e in spans:
            if e <= start or s >= end:
                continue
            next_pieces = []
            for a, b in pieces:
                if e <= a or s >= b:
                    next_pieces.append((a, b))
                    continue
                if s > a:
                    next_pieces.append((a, s))
                if e < b:
                    next_pieces.append((e, b))
            pieces = next_pieces
        result.extend((a, b) for a, b in pieces if b - a >= MIN_GAP_SECONDS)
    return result


def _pad_window(start, end, video_duration):
    """Keep narration off the edges of dialogue (but not off the video's own edges)."""
    if start > 0.05:
        start += LEAD_IN_SECONDS
    if end < video_duration - 0.05:
        end -= TAIL_GAP_SECONDS
    return start, end


def _find_silent_windows(video_path, video_duration, srt_path):
    has_audio = has_audio_stream(video_path)
    if srt_path and Path(srt_path).exists():
        gaps = _find_srt_gaps(srt_path, video_duration)
        if gaps:
            if not has_audio:
                return gaps
            # Subtitle timings are often a second off, and whispered or shouted
            # lines can escape the voice-activity model: keep narration off
            # anything either one marks as speech.
            quiet = _detect_non_speech_windows(video_path)
            return _subtract_spans(gaps, _complement(quiet, video_duration))

    if not has_audio:
        return [(0.0, video_duration)]

    return _detect_non_speech_windows(video_path)


def _complement(windows, video_duration):
    """The stretches of [0, video_duration] not covered by windows."""
    spans, t = [], 0.0
    for start, end in sorted(windows):
        if start > t:
            spans.append((t, start))
        t = max(t, end)
    if t < video_duration:
        spans.append((t, video_duration))
    return spans


def _split_long_window(start, end):
    length = end - start
    if length <= MAX_SLOT_DURATION:
        return [(start, end)]

    n_chunks = math.ceil(length / MAX_SLOT_DURATION)
    chunk_len = length / n_chunks
    return [(start + i * chunk_len, start + (i + 1) * chunk_len) for i in range(n_chunks)]


def _beats_for_window(scene_frames, start, end, video_path, frames_dir):
    """Split [start, end) into beats: at scene cuts, then long shots into parts of
    at most MAX_BEAT_SECONDS, then too-short pieces merged with a neighbour.
    Each beat gets the frames that show what is on screen during it."""
    cuts = [(ts, path) for ts, path in scene_frames if start < ts < end]
    bounds = [start] + [ts for ts, _ in cuts] + [end]
    segments = []
    for a, b in zip(bounds, bounds[1:]):
        parts = max(1, math.ceil((b - a) / MAX_BEAT_SECONDS))
        step = (b - a) / parts
        segments += [(a + i * step, a + (i + 1) * step) for i in range(parts)]

    # Merge pieces too short to narrate on their own. A short piece borrows just
    # enough time from the next one to reach MIN_BEAT_SECONDS when the rest of
    # that next piece can still stand alone (so a 2 s shot followed by a 4 s shot
    # gives two lines, not one line that swallows the second shot); otherwise it
    # extends forward over the whole next piece. A short tail folds back into the
    # previous beat. Pieces are (start, end, borrowed); a borrowed sliver adds no
    # frame, so the line never describes the next shot early.
    segments = [(a, b, False) for a, b in segments]
    groups, current = [], [segments[0]]
    for seg in segments[1:]:
        current_len = current[-1][1] - current[0][0]
        if current_len >= MIN_BEAT_SECONDS:
            groups.append(current)
            current = [seg]
            continue
        need = MIN_BEAT_SECONDS - current_len
        if (seg[1] - seg[0]) - need >= MIN_BEAT_SECONDS:
            split = seg[0] + need
            current.append((seg[0], split, True))
            groups.append(current)
            current = [(split, seg[1], False)]
        else:
            current.append(seg)
    if groups and current[-1][1] - current[0][0] < MIN_BEAT_SECONDS:
        groups[-1].extend(current)
    else:
        groups.append(current)

    scene_frame_at = {round(ts, 3): path for ts, path in cuts}
    beats = []
    for group in groups:
        frames = []
        for seg_start, seg_end, borrowed in group:
            if borrowed:
                continue
            frames.append(_frame_for(seg_start, scene_frames, scene_frame_at, video_path, frames_dir))
            if seg_end - seg_start > MID_FRAME_AFTER_SECONDS:
                frames.append(_extract(video_path, (seg_start + seg_end) / 2, frames_dir))
        beats.append({"start": group[0][0], "end": group[-1][1], "frames": _thin(frames, MAX_FRAMES_PER_BEAT)})
    return beats


def _frame_for(t, scene_frames, scene_frame_at, video_path, frames_dir):
    """The scene-change frame at t if there is one, otherwise a fresh frame at t
    (a window usually starts mid-scene, long after that scene's own frame)."""
    if round(t, 3) in scene_frame_at:
        return scene_frame_at[round(t, 3)]
    for ts, path in scene_frames:
        if abs(ts - t) <= SAME_FRAME_TOLERANCE:
            return path
    return _extract(video_path, t + 0.1, frames_dir)


def _extract(video_path, t, frames_dir):
    path = frames_dir / f"frame_{t:09.3f}.jpg"
    if not path.exists():
        extract_frame_at(video_path, t, path)
    return str(path)


def _thin(frames, limit):
    """Keep at most `limit` frames, evenly spread, always keeping the first."""
    if len(frames) <= limit:
        return frames
    step = (len(frames) - 1) / (limit - 1)
    return [frames[round(i * step)] for i in range(limit)]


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
        ffmpeg_bin(), "-i", str(video_path),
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
