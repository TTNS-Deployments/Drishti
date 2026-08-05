"""Stage 5 + 6: mix narration into the original audio, then mux onto the video."""

import subprocess
import tempfile
from pathlib import Path

from pipeline.util import get_video_duration, has_audio_stream


def mix_and_mux(video_path, slots, out_path):
    """Overlay each slot's narration onto the original audio at its start time,
    then mux the combined audio back onto the original video.

    slots: list of dicts each containing "start" and "audio_path".
    Writes the final file to out_path and returns out_path.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        mixed_audio_path = Path(tmp_dir) / "mixed_audio.aac"
        _build_mixed_audio(video_path, slots, mixed_audio_path)
        _mux(video_path, mixed_audio_path, out_path)

    return str(out_path)


def _build_mixed_audio(video_path, slots, out_audio_path):
    if has_audio_stream(video_path):
        base_inputs = ["-i", str(video_path)]
    else:
        duration = get_video_duration(video_path)
        base_inputs = ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono:d={duration}"]

    inputs = base_inputs[:]
    for slot in slots:
        inputs += ["-i", slot["audio_path"]]

    delay_filters = []
    labels = []
    for i, slot in enumerate(slots):
        delay_ms = int(slot["start"] * 1000)
        label = f"a{i}"
        delay_filters.append(f"[{i + 1}:a]adelay={delay_ms}|{delay_ms}[{label}]")
        labels.append(label)

    if labels:
        mix_inputs = "[0:a]" + "".join(f"[{label}]" for label in labels)
        filter_complex = ";".join(delay_filters)
        filter_complex += (
            f";{mix_inputs}amix=inputs={len(slots) + 1}:duration=first:dropout_transition=0[mixed]"
        )
    else:
        filter_complex = "[0:a]acopy[mixed]"

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[mixed]",
        "-c:a", "aac",
        str(out_audio_path),
    ]
    subprocess.run(cmd, check=True)


def _mux(video_path, audio_path, out_path):
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(video_path),
        "-i", str(audio_path),
        "-map", "0:v",
        "-map", "1:a",
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)
