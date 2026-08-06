"""Orchestrates the full audio-description pipeline, stages 1-6."""

import argparse
import sys
import tempfile
from pathlib import Path

from pipeline.describe import _is_rate_limit_error, describe_scene_sequence
from pipeline.frames import extract_scene_frames
from pipeline.mix import mix_and_mux
from pipeline.narrate import fit_to_duration, narrate
from pipeline.timing import build_timing_slots
from pipeline.util import get_video_duration

OUTPUT_DIR = Path("output")
OUTPUT_FILENAME = "described_output.mp4"


def run_pipeline(video_path, srt_path=None):
    """Run the full pipeline on video_path, returning the output file path."""
    video_path = Path(video_path)

    with tempfile.TemporaryDirectory(prefix="drishti_") as tmp_dir:
        tmp_dir = Path(tmp_dir)

        frames_dir = tmp_dir / "frames"
        print(f"[1/6] Frames: detecting scene changes in {video_path.name}...")
        frames = extract_scene_frames(video_path, frames_dir)
        print(f"      -> found {len(frames)} scene(s)")

        print("[2/6] Timing: finding silent narration windows...")
        video_duration = get_video_duration(video_path)
        slots = build_timing_slots(
            video_path, frames, srt_path=srt_path, video_duration=video_duration, frames_dir=frames_dir
        )
        mode = "SRT gaps" if srt_path else "detected non-speech (VAD)"
        print(f"      -> {len(slots)} slot(s) using {mode}")

        print("[3/6] Describe: generating descriptions for each slot...")
        narration_history = []
        described_slots = []
        for i, slot in enumerate(slots):
            context = " ".join(narration_history) if narration_history else None
            context_frames = []
            if i > 0:
                context_frames.append(slots[i - 1]["frame_paths"][-1])
            if i + 1 < len(slots):
                context_frames.append(slots[i + 1]["frame_paths"][0])
            try:
                slot["description"], slot["style"] = describe_scene_sequence(
                    slot["frame_paths"], slot["max_duration"],
                    context=context, context_frame_paths=context_frames or None,
                )
            except Exception as exc:
                if not _is_rate_limit_error(exc):
                    raise
                print(
                    f"      Describe quota exhausted after {len(described_slots)}/{len(slots)} "
                    f"slot(s) — continuing with what's already described."
                )
                break
            narration_history.append(slot["description"])
            described_slots.append(slot)
            print(
                f"      -> {slot['start']:.2f}s ({len(slot['frame_paths'])} frame(s), "
                f"{slot['max_duration']:.2f}s available, style={slot['style']}): {slot['description']}"
            )

        if not described_slots:
            raise RuntimeError("No slots were successfully described — nothing to narrate.")
        slots = described_slots

        print("[4/6] Narrate: synthesizing narration audio for each slot...")
        audio_dir = tmp_dir / "narration"
        for i, slot in enumerate(slots):
            audio_path, duration = narrate(
                slot["description"], audio_dir / f"slot_{i:03d}.wav", style=slot["style"]
            )
            if duration > slot["max_duration"]:
                original_duration = duration
                audio_path, duration, was_trimmed = fit_to_duration(
                    audio_path, duration, slot["max_duration"]
                )
                if was_trimmed:
                    print(
                        f"      WARNING: slot at {slot['start']:.2f}s narration "
                        f"trimmed to fit ({original_duration:.2f}s -> {duration:.2f}s)"
                    )
                else:
                    print(
                        f"      slot at {slot['start']:.2f}s narration sped up to fit "
                        f"({original_duration:.2f}s -> {duration:.2f}s)"
                    )
            slot["audio_path"] = audio_path
            slot["audio_duration"] = duration
        print(f"      -> {len(slots)} narration clip(s) generated")

        print("[5/6] Mix: overlaying narration onto original audio...")
        print("[6/6] Output: muxing combined audio back onto video...")
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out_path = OUTPUT_DIR / OUTPUT_FILENAME
        mix_and_mux(video_path, slots, out_path)
        print(f"      -> wrote {out_path}")

    return str(out_path)


def main():
    parser = argparse.ArgumentParser(description="Generate an audio-described version of a video.")
    parser.add_argument("video", help="Path to the input video (e.g. samples/input.mp4)")
    parser.add_argument("--srt", default=None, help="Optional path to an SRT subtitle file")
    args = parser.parse_args()

    if args.srt and not Path(args.srt).exists():
        print(f"SRT file not found: {args.srt}", file=sys.stderr)
        sys.exit(1)

    output_path = run_pipeline(args.video, srt_path=args.srt)
    print(f"\nDone. Output: {output_path}")


if __name__ == "__main__":
    main()
