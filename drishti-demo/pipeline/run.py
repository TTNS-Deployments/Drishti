"""Orchestrates the full audio-description pipeline, stages 1-7.

run_pipeline(video_path, srt_path=None) -> output_path is the simple entry
point (and what the CLI uses). run_pipeline_detailed() does the same work but
also takes an output path and a progress callback, and returns the per-slot
narration script; the web app uses it to show live progress and the result.

Stage 3 (Understand) looks at the whole video once, dialogue included, before
any line is written: its story guide makes the per-pause narration aware of
the plot and of who's who, and its summary becomes a separate spoken file.
If it fails, the run carries on without them (with a warning). What it
understood can also be saved as JSON (semantic_path): the people, the story
timeline, the summary and the dialogue it read.
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

import config
from pipeline.describe import _is_rate_limit_error, describe_window
from pipeline.frames import extract_scene_frames
from pipeline.mix import mix_and_mux
from pipeline.narrate import fit_to_duration, narrate
from pipeline.timing import build_timing_slots
from pipeline.understand import (
    collect_dialogue, make_summary_audio, semantic_information, story_guide, understand_video,
)
from pipeline.util import get_video_duration

OUTPUT_DIR = Path("output")
OUTPUT_FILENAME = "described_output.mp4"

CONTEXT_LINES = 12  # how many earlier lines Describe sees as context

STAGES = ("Frames", "Timing", "Understand", "Describe", "Narrate", "Mix", "Output")


def _noop(event, **data):
    pass


def run_pipeline(video_path, srt_path=None):
    """Run the full pipeline on video_path, returning the output file path."""
    return run_pipeline_detailed(video_path, srt_path=srt_path)["output_path"]


def run_pipeline_detailed(video_path, srt_path=None, out_path=None, on_progress=None,
                          narration_path=None, voice=None, temperature=None, summary_path=None,
                          semantic_path=None):
    """Run the full pipeline and return a summary of what was narrated.

    out_path: where to write the described video (default output/described_output.mp4).
    narration_path: optional .m4a path for a narration-only track.
    summary_path: optional .m4a path for a short spoken summary of the whole video.
    semantic_path: optional .json path for what Understand found (see semantic_information()).
    voice, temperature: override config.AZURE_SPEECH_VOICE / AZURE_SPEECH_HD_TEMPERATURE.
    on_progress: optional callable(event, **data), called with
        ("stage", index=1..7, name=...)          when a stage starts
        ("windows", total=N)                     once timing has found N silent windows
        ("described", index=i, lines=[...])      after each window is described (lines may be [])
        ("warning", message=...)                 for non-fatal problems
    Exceptions from on_progress are not caught.

    Returns {"output_path", "narration_path", "summary_path", "semantic_path", "semantic",
    "summary", "dialogue_source", "video_duration", "voice", "slots": [...], "warnings": [...]}
    where summary is the summary text (None if Understand failed; summary_path and
    semantic_path are None unless written), semantic is {"people", "story"} or None, and
    each slot is one spoken line:
    {"start", "max_duration", "audio_duration", "text", "style", "frames", "fit"}
    and fit is "ok", "sped_up" or "trimmed".
    """
    progress = on_progress or _noop
    video_path = Path(video_path)
    out_path = Path(out_path) if out_path else OUTPUT_DIR / OUTPUT_FILENAME
    voice = voice or config.AZURE_SPEECH_VOICE
    warnings = []

    def stage(index, message):
        print(f"[{index}/{len(STAGES)}] {STAGES[index - 1]}: {message}")
        progress("stage", index=index, name=STAGES[index - 1])

    def warn(message):
        print(f"      WARNING: {message}")
        warnings.append(message)
        progress("warning", message=message)

    with tempfile.TemporaryDirectory(prefix="drishti_") as tmp_dir:
        tmp_dir = Path(tmp_dir)

        frames_dir = tmp_dir / "frames"
        stage(1, f"detecting scene changes in {video_path.name}...")
        frames = extract_scene_frames(video_path, frames_dir)
        print(f"      -> found {len(frames)} scene(s)")

        stage(2, "finding silent narration windows...")
        video_duration = get_video_duration(video_path)
        # The dialogue (SRT, or a transcript) serves twice: its word timings keep narration
        # off speech the voice-activity model misses, and Understand reads what is said.
        dialogue = collect_dialogue(video_path, srt_path, tmp_dir / "dialogue", warn)
        if dialogue["source"] == "transcript":
            print(f"      -> transcript: {len(dialogue['lines'])} phrase(s), "
                  f"{sum(e - s for s, e in dialogue['spans']):.1f}s of speech")
        windows = build_timing_slots(
            video_path, frames, srt_path=srt_path, video_duration=video_duration, frames_dir=frames_dir,
            speech_spans=dialogue["spans"],
        )
        mode = "SRT gaps + voice detection" if srt_path else (
            "detected non-speech (VAD + transcript)" if dialogue["spans"] else "detected non-speech (VAD)")
        n_beats = sum(len(w["beats"]) for w in windows)
        print(f"      -> {len(windows)} window(s), {n_beats} beat(s) using {mode}")
        progress("windows", total=len(windows))

        stage(3, "understanding the whole video (pictures and dialogue)...")
        understanding = None
        try:
            understanding = understand_video(
                video_path, frames, video_duration, tmp_dir / "understand", srt_path=srt_path, on_warning=warn,
                dialogue=dialogue,
            )
            print(
                f"      -> {understanding['frames']} frame(s), dialogue: {understanding['dialogue_source']}, "
                f"{len(understanding['people'])} people, {len(understanding['story'])} event(s)"
            )
            print(f"      -> summary: {understanding['summary']}")
        except Exception as exc:
            warn(f"Could not understand the whole video first, so the narration was written pause by pause "
                 f"and no summary was made ({_short_error(exc)}).")

        semantic_written = None
        if semantic_path and understanding:
            try:
                info = semantic_information(understanding, video_duration)
                Path(semantic_path).write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
                semantic_written = str(semantic_path)
            except Exception as exc:
                warn(f"Could not save the semantic information ({_short_error(exc)}).")

        stage(4, "writing narration for each window...")
        narration_history = []
        slots = []
        for i, window in enumerate(windows):
            context = " ".join(narration_history[-CONTEXT_LINES:]) if narration_history else None
            context_frames = []
            if i > 0:
                context_frames.append(windows[i - 1]["frame_paths"][-1])
            if i + 1 < len(windows):
                context_frames.append(windows[i + 1]["frame_paths"][0])
            try:
                guide = story_guide(understanding, window["start"], window["start"] + window["max_duration"])
                lines = describe_window(
                    window["beats"], context=context, context_frame_paths=context_frames or None, guide=guide
                )
            except Exception as exc:
                if not _is_rate_limit_error(exc):
                    raise
                warn(
                    f"Describe quota exhausted after {i}/{len(windows)} window(s); "
                    f"continuing with what's already described."
                )
                break
            window_slots = _place_lines(window, lines)
            for slot in window_slots:
                narration_history.append(slot["description"])
                print(
                    f"      -> {slot['start']:.2f}s ({slot['frames']} frame(s), {slot['max_duration']:.2f}s "
                    f"available, style={slot['style']}): {slot['description']}"
                )
            if not window_slots:
                print(f"      -> {window['start']:.2f}s: (left silent)")
            slots.extend(window_slots)
            progress("described", index=i, lines=[_public_slot(s) for s in window_slots])

        if not slots:
            raise RuntimeError("Nothing was narrated: no window produced a line.")

        stage(5, f"synthesizing narration audio ({voice})...")
        audio_dir = tmp_dir / "narration"
        for i, slot in enumerate(slots):
            audio_path, duration = narrate(
                slot["description"], audio_dir / f"slot_{i:03d}.wav", style=slot["style"],
                voice=voice, temperature=temperature,
            )
            slot["fit"] = "ok"
            if duration > slot["max_duration"]:
                original_duration = duration
                audio_path, duration, was_trimmed = fit_to_duration(
                    audio_path, duration, slot["max_duration"]
                )
                if was_trimmed:
                    slot["fit"] = "trimmed"
                    warn(
                        f"Narration at {slot['start']:.2f}s was trimmed to fit "
                        f"({original_duration:.2f}s -> {duration:.2f}s)"
                    )
                else:
                    slot["fit"] = "sped_up"
                    print(
                        f"      slot at {slot['start']:.2f}s narration sped up to fit "
                        f"({original_duration:.2f}s -> {duration:.2f}s)"
                    )
            slot["audio_path"] = audio_path
            slot["audio_duration"] = duration
        print(f"      -> {len(slots)} narration clip(s) generated")

        summary_written = None
        if summary_path and understanding:
            try:
                seconds = make_summary_audio(
                    understanding["summary"], summary_path, tmp_dir, voice=voice, temperature=temperature
                )
                summary_written = str(summary_path)
                print(f"      -> summary audio ({seconds:.0f}s) at {summary_path}")
            except Exception as exc:
                warn(f"Could not record the spoken summary ({_short_error(exc)}).")

        stage(6, "mixing narration over the soundtrack...")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        stage(7, "muxing combined audio back onto video...")
        mix_and_mux(video_path, slots, out_path, narration_path=narration_path)
        print(f"      -> wrote {out_path}")

        return {
            "output_path": str(out_path),
            "narration_path": str(narration_path) if narration_path else None,
            "summary_path": summary_written,
            "semantic_path": semantic_written,
            "semantic": (
                {"people": understanding.get("people", []), "story": understanding.get("story", [])}
                if understanding else None
            ),
            "summary": understanding["summary"] if understanding else None,
            "dialogue_source": understanding["dialogue_source"] if understanding else None,
            "video_duration": video_duration,
            "voice": voice,
            "slots": [_public_slot(s) for s in slots],
            "warnings": warnings,
        }


def _short_error(exc):
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text[:200]


def _place_lines(window, lines):
    """One slot per non-empty line, starting when its beat starts. A line may
    run on through following beats that stay silent, up to the next line or
    the end of the window, so it rarely needs speeding up."""
    beats = window["beats"]
    spoken = [i for i, (text, _) in enumerate(lines) if text.strip()]
    window_end = window["start"] + window["max_duration"]
    slots = []
    for n, i in enumerate(spoken):
        beat = beats[i]
        end = beats[spoken[n + 1]]["start"] if n + 1 < len(spoken) else window_end
        text, style = lines[i]
        slots.append({
            "start": beat["start"],
            "max_duration": max(end - beat["start"], 0.5),
            "description": text.strip(),
            "style": style,
            "frames": len(beat["frames"]),
        })
    return slots


def _public_slot(slot):
    """The parts of a slot worth keeping after the temp files are gone."""
    return {
        "start": round(slot["start"], 3),
        "max_duration": round(slot["max_duration"], 3),
        "audio_duration": round(slot["audio_duration"], 3) if "audio_duration" in slot else None,
        "text": slot.get("description", ""),
        "style": slot.get("style"),
        "frames": slot.get("frames", 0),
        "fit": slot.get("fit"),
    }


def main():
    parser = argparse.ArgumentParser(description="Generate an audio-described version of a video.")
    parser.add_argument("video", help="Path to the input video (e.g. samples/input.mp4)")
    parser.add_argument("--srt", default=None, help="Optional path to an SRT subtitle file")
    parser.add_argument("--out", default=None, help=f"Output path (default {OUTPUT_DIR / OUTPUT_FILENAME})")
    parser.add_argument("--narration", default=None, help="Also write the narration alone to this .m4a path")
    parser.add_argument("--summary", default=None, help="Also write a spoken summary of the whole video to this .m4a path")
    parser.add_argument("--semantic", default=None, help="Also write what was understood (people, story, summary) to this .json path")
    parser.add_argument("--voice", default=None, help="Azure Speech voice (default from AZURE_SPEECH_VOICE)")
    args = parser.parse_args()

    if args.srt and not Path(args.srt).exists():
        print(f"SRT file not found: {args.srt}", file=sys.stderr)
        sys.exit(1)

    result = run_pipeline_detailed(
        args.video, srt_path=args.srt, out_path=args.out, narration_path=args.narration, voice=args.voice,
        summary_path=args.summary, semantic_path=args.semantic,
    )
    print(f"\nDone. Output: {result['output_path']}")
    if result["summary_path"]:
        print(f"Summary: {result['summary_path']}")


if __name__ == "__main__":
    main()
