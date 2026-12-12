"""Debug script — NOT part of the pipeline.

Runs Stages 1-3 only (Frames, Timing, Describe) and prints each beat's line
with its word budget — a fast way to check description quality and pacing
without waiting on Narrate/Mix/Mux. Delegates to
pipeline.describe.describe_window(), so it exercises whatever
provider config.DESCRIBE_PROVIDER + USE_MOCK currently select (real Gemini
usage requires GEMINI_API_KEY in .env and DESCRIBE_PROVIDER=gemini).

Usage:
    .venv/bin/python3 test_gemini_describe.py samples/input.mp4 [samples/input.srt]
"""

import sys
import tempfile
from pathlib import Path

import config
from pipeline.describe import beat_budget, describe_window
from pipeline.frames import extract_scene_frames
from pipeline.timing import build_timing_slots
from pipeline.util import get_video_duration


def main():
    if config.USE_MOCK:
        print("USE_MOCK=true — this will print mock descriptions, not real ones", file=sys.stderr)
    elif config.DESCRIBE_PROVIDER == "gemini" and not config.GEMINI_API_KEY:
        print("DESCRIBE_PROVIDER=gemini but GEMINI_API_KEY is not set in .env", file=sys.stderr)
        sys.exit(1)

    video_path = sys.argv[1] if len(sys.argv) > 1 else "samples/input.mp4"
    srt_path = sys.argv[2] if len(sys.argv) > 2 else None

    with tempfile.TemporaryDirectory(prefix="gemini_test_") as tmp_dir:
        tmp_dir = Path(tmp_dir)

        frames_dir = tmp_dir / "frames"
        frames = extract_scene_frames(video_path, frames_dir)
        video_duration = get_video_duration(video_path)
        slots = build_timing_slots(
            video_path, frames, srt_path=srt_path, video_duration=video_duration, frames_dir=frames_dir
        )

        print(f"{len(slots)} window(s) found\n")
        narration_history = []
        for i, slot in enumerate(slots):
            context = " ".join(narration_history[-12:]) if narration_history else None
            context_frames = []
            if i > 0:
                context_frames.append(slots[i - 1]["frame_paths"][-1])
            if i + 1 < len(slots):
                context_frames.append(slots[i + 1]["frame_paths"][0])
            lines = describe_window(slot["beats"], context=context, context_frame_paths=context_frames or None)
            print(f"Window {slot['start']:.2f}s, {slot['max_duration']:.2f}s, {len(slot['beats'])} beat(s)")
            for beat, (text, style) in zip(slot["beats"], lines):
                budget = beat_budget(beat)
                words = len(text.split())
                flag = "silent" if not text else ("OK" if words <= budget else "OVER BUDGET")
                print(
                    f"  [{beat['start']:.2f}-{beat['end']:.2f}s | {len(beat['frames'])} frame(s) | "
                    f"budget={budget}w | got={words}w | {flag} | style={style}]"
                )
                if text:
                    print(f"    {text}")
                    narration_history.append(text)
            print()


if __name__ == "__main__":
    main()
