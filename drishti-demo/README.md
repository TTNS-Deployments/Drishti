# Drishti Demo — Backend

A local pipeline that takes a video clip and produces a copy with an
AI-generated audio-description track mixed into its audio, for blind or
low-vision viewers.

## Setup

Requires Python 3 and **FFmpeg** on PATH (`ffmpeg -version` to check).

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

`USE_MOCK=true` in `.env` runs the pipeline with mock descriptions and beep
narration — no Azure keys needed. Flip it to `false` once
`AZURE_OPENAI_*` / `AZURE_SPEECH_*` are filled in to use real GPT-5 vision
descriptions and Azure neural TTS narration.

## Usage

Drop a clip at `samples/input.mp4` (optionally `samples/input.srt`), then:

```
.venv/bin/python3 -m pipeline.run samples/input.mp4
.venv/bin/python3 -m pipeline.run samples/input.mp4 --srt samples/input.srt
```

Output lands at `output/described_output.mp4`.

## Pipeline stages

1. `pipeline/frames.py` — extract a frame per scene change (FFmpeg scene filter).
2. `pipeline/timing.py` — find non-dialogue windows to narrate in: SRT gaps if
   given, else actual speech is detected directly from the audio with a
   voice-activity model (Silero VAD, run via onnxruntime — see
   `pipeline/models/silero_vad.onnx`), so narration correctly continues under
   background music/noise and only pauses for real dialogue. If there's no
   audio track at all, the whole video counts as one narratable window. Long
   windows are capped and split; all scene-change frames inside a window are
   grouped into one slot so Describe can narrate the whole stretch coherently.
3. `pipeline/describe.py` — one budget-aware, multi-phrase narration per slot
   (GPT-5 vision or mock), sized to how many words actually fit in that
   slot's duration.
4. `pipeline/narrate.py` — narration audio per slot (Azure Speech or mock
   beep); `fit_to_duration()` speeds up (and, as a last resort, trims)
   narration that still runs long.
5. `pipeline/mix.py` — overlay narration onto original audio (or a silent bed,
   if the source has no audio track), mux onto video.
6. `pipeline/run.py` — orchestrates stages 1-5 end to end; also importable as
   `run_pipeline(video_path, srt_path=None) -> output_path`.

## Notes

- All Azure config comes from `.env` (never commit real keys — `.env` is gitignored).
- Mock and real modes return identical shapes from `describe_scene_sequence()`
  and `narrate()`, so nothing downstream branches on `USE_MOCK`.
- `samples/input.srt` in this repo is a small test fixture — its timings
  don't correspond to any particular sample clip, it just exercises the
  SRT-gap code path.
- `test_gemini_describe.py` (repo root) is a temporary, standalone validation
  script — not part of the pipeline — for sanity-checking the timing/word-budget
  design against a real vision model before Azure keys exist. Safe to delete
  once `pipeline.describe._describe_real()` can be tested directly.
