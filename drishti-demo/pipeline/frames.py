"""Stage 1: extract one representative frame per scene change from a video."""

import subprocess
from pathlib import Path

from pipeline.util import ffmpeg_bin

SCENE_THRESHOLD = 0.3


def extract_scene_frames(video_path, out_dir):
    """Detect scene changes in video_path and extract one frame per scene.

    Returns a list of (timestamp_seconds, frame_image_path), ordered by time.
    Always includes a frame at t=0 for the opening scene.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    timestamps = _detect_scene_timestamps(video_path)
    if not timestamps or timestamps[0] > 0.01:
        timestamps = [0.0] + timestamps

    frames = []
    for i, ts in enumerate(timestamps):
        frame_path = out_dir / f"scene_{i:03d}.jpg"
        extract_frame_at(video_path, ts, frame_path)
        frames.append((ts, str(frame_path)))

    return frames


def _detect_scene_timestamps(video_path):
    """Run ffmpeg scene-detection filter and parse scene-change timestamps."""
    cmd = [
        ffmpeg_bin(), "-loglevel", "info", "-i", str(video_path),
        "-vf", f"select='gt(scene,{SCENE_THRESHOLD})',showinfo",
        "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)

    timestamps = []
    for line in result.stderr.splitlines():
        if "pts_time:" not in line:
            continue
        for token in line.split():
            if token.startswith("pts_time:"):
                timestamps.append(float(token.split(":", 1)[1]))
                break

    return sorted(timestamps)


def extract_frame_at(video_path, timestamp, out_path):
    cmd = [
        ffmpeg_bin(), "-y", "-loglevel", "error",
        "-ss", str(timestamp), "-i", str(video_path),
        "-frames:v", "1", "-q:v", "2", str(out_path),
    ]
    subprocess.run(cmd, check=True)
