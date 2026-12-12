"""Stage 5 + 6: mix narration into the original audio, then mux onto the video.

The mix works like a broadcast audio-description mix:
- All narration clips go on one narration bus, which is brought to a steady
  loudness that sits a little above the soundtrack.
- The soundtrack keeps its original level everywhere, and is ducked (lowered by
  DUCK_DB with short fades) only while a line is being spoken.
- The two are summed without amix's input scaling, and a limiter catches peaks.
The narration bus can also be written on its own as a narration-only track.
"""

import re
import subprocess
import tempfile
from pathlib import Path

from pipeline.util import ffmpeg_bin, get_video_duration, has_audio_stream

SAMPLE_RATE = 48000
DUCK_DB = 9.0               # how far the soundtrack drops under narration
DUCK_FADE_SECONDS = 0.25    # fade down before a line, back up after it
NARRATION_MIN_LUFS = -20.0  # the narration level range; within it, narration
NARRATION_MAX_LUFS = -14.0  # sits NARRATION_OVER_BED_LU above the soundtrack
NARRATION_OVER_BED_LU = 2.0
NARRATION_DEFAULT_LUFS = -17.0  # when there is no soundtrack to match
LIMIT = 0.95                # limiter ceiling (linear)
AUDIO_BITRATE = "192k"

_LOUDNESS_RE = re.compile(r"I:\s+(-?[\d.]+|-inf)\s+LUFS")


def mix_and_mux(video_path, slots, out_path, narration_path=None):
    """Overlay each slot's narration onto the original audio at its start time,
    then mux the combined audio back onto the original video.

    slots: list of dicts each containing "start", "audio_path" and "audio_duration".
    narration_path: optional .m4a path for the narration bus on its own.
    Writes the final file to out_path and returns out_path.
    """
    video_path = Path(video_path)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    duration = get_video_duration(video_path)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_dir = Path(tmp_dir)
        bus_path = tmp_dir / "narration_bus.wav"
        _render_narration_bus(slots, duration, bus_path)

        has_bed = has_audio_stream(video_path)
        bed_lufs = _loudness(video_path) if has_bed else None
        bus_lufs = _loudness(bus_path)
        gain_db = _narration_gain_db(bus_lufs, bed_lufs)

        if narration_path:
            narration_path = Path(narration_path)
            narration_path.parent.mkdir(parents=True, exist_ok=True)
            _run([
                "-i", str(bus_path),
                "-af", f"volume={gain_db:.2f}dB,alimiter=limit={LIMIT}:level=0",
                "-c:a", "aac", "-b:a", "128k", str(narration_path),
            ])

        mixed_audio_path = tmp_dir / "mixed_audio.m4a"
        _build_mixed_audio(video_path, has_bed, duration, slots, bus_path, gain_db, mixed_audio_path)
        _mux(video_path, mixed_audio_path, out_path)

    return str(out_path)


def _render_narration_bus(slots, duration, out_path):
    """Every clip placed at its start time on one mono track as long as the video."""
    if not slots:
        _run(["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono", "-t", f"{duration:.3f}", str(out_path)])
        return
    inputs, chains = [], []
    for i, slot in enumerate(slots):
        inputs += ["-i", str(slot["audio_path"])]
        delay_ms = max(int(round(slot["start"] * 1000)), 0)
        chains.append(
            f"[{i}:a]aresample={SAMPLE_RATE},aformat=channel_layouts=mono,adelay={delay_ms}:all=1[c{i}]"
        )
    labels = "".join(f"[c{i}]" for i in range(len(slots)))
    graph = ";".join(chains) + (
        f";{labels}amix=inputs={len(slots)}:normalize=0:duration=longest:dropout_transition=0,"
        f"apad,atrim=0:{duration:.3f}[bus]"
    )
    _run([*inputs, "-filter_complex", graph, "-map", "[bus]", "-c:a", "pcm_s16le", str(out_path)])


def _build_mixed_audio(video_path, has_bed, duration, slots, bus_path, gain_db, out_path):
    if has_bed:
        bed_input = ["-i", str(video_path)]
    else:
        bed_input = ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=stereo"]

    duck = _duck_expression(slots)
    graph = (
        f"[0:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo,asetnsamples=n=256,"
        f"volume='{duck}':eval=frame[bed];"
        f"[1:a]volume={gain_db:.2f}dB,aformat=channel_layouts=stereo[narr];"
        f"[bed][narr]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,"
        f"alimiter=limit={LIMIT}:level=0[mixed]"
    )
    _run([
        *bed_input, "-i", str(bus_path),
        "-filter_complex", graph, "-map", "[mixed]",
        "-c:a", "aac", "-b:a", AUDIO_BITRATE, str(out_path),
    ])


def _duck_expression(slots):
    """A volume expression that is 1 outside narration and DUCK_DB lower under
    it, with linear fades of DUCK_FADE_SECONDS on either side of each line."""
    if not slots:
        return "1"
    depth = 1 - 10 ** (-DUCK_DB / 20)
    f = DUCK_FADE_SECONDS
    spans = _merge_spans(
        (s["start"], s["start"] + (s.get("audio_duration") or 0)) for s in slots
    )
    terms = [
        f"clip((t-{start - f:.3f})/{f},0,1)*clip(({end + f:.3f}-t)/{f},0,1)"
        for start, end in spans
    ]
    return f"1-{depth:.4f}*min(1,{'+'.join(terms)})"


def _merge_spans(spans):
    """Join spans closer than two fades apart, so the bed doesn't pop back up
    for a split second between lines."""
    merged = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if merged and start - merged[-1][1] < 2 * DUCK_FADE_SECONDS:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _narration_gain_db(bus_lufs, bed_lufs):
    if bus_lufs is None:
        return 0.0
    if bed_lufs is None:
        target = NARRATION_DEFAULT_LUFS
    else:
        target = min(max(bed_lufs + NARRATION_OVER_BED_LU, NARRATION_MIN_LUFS), NARRATION_MAX_LUFS)
    return max(min(target - bus_lufs, 20.0), -20.0)


def _loudness(path):
    """Integrated loudness (LUFS) of a file's audio, or None if it is silent.
    EBU R128 gating ignores the silence between narration lines."""
    result = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(path), "-vn",
         "-af", "ebur128=framelog=quiet", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    matches = _LOUDNESS_RE.findall(result.stderr)
    if not matches or matches[-1] == "-inf":
        return None
    value = float(matches[-1])
    return value if value > -70 else None


def _mux(video_path, audio_path, out_path):
    _run([
        "-i", str(video_path),
        "-i", str(audio_path),
        "-map", "0:v:0",
        "-map", "1:a",
        "-c:v", "copy",
        "-c:a", "copy",
        "-movflags", "+faststart",
        "-shortest",
        str(out_path),
    ])


def _run(args):
    subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", *args], check=True)
