# Drishti Demo — Backend

A local pipeline that takes a video clip and produces a copy with an
AI-generated audio-description track mixed into its audio, for blind or
low-vision viewers.

## Setup

Requires Python 3.12+. FFmpeg comes from the `imageio-ffmpeg` wheel, so nothing
else needs installing; an `ffmpeg` on PATH (or `FFMPEG_BINARY`) is used instead if present.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

`USE_MOCK=true` in `.env` runs the pipeline with mock descriptions and beep
narration — no Azure keys needed. Flip it to `false` once
`AZURE_OPENAI_*` / `AZURE_SPEECH_*` are filled in to use real GPT-5.6
descriptions and Azure neural TTS narration. With `AZURE_OPENAI_KEY` empty,
Describe signs in with Entra ID (`az login`), as the deployed app does with its
managed identity.

## Usage

Drop a clip at `samples/input.mp4` (optionally `samples/input.srt`), then:

```
.venv/bin/python3 -m pipeline.run samples/input.mp4
.venv/bin/python3 -m pipeline.run samples/input.mp4 --srt samples/input.srt
```

Output lands at `output/described_output.mp4` (or pass `--out <path>`). Add
`--summary summary.m4a` to also get a short spoken summary of the whole video,
`--semantic semantic-information.json` for what was understood about it (people,
story timeline, summary, dialogue), and `--narration narration.m4a` for the
narration on its own.

## Web app

`webapp/` is a Flask front end in the style of the Morpheus centralized portal:
sign in, upload a video (optionally with an SRT), watch progress live, then play
the result with a Described / Original switch and a clickable narration script,
and download the described video, the narration on its own, or a short spoken
summary of the whole video (**Summary audio**, a separate file, never mixed into the video).
Under the player, **Semantic information** shows what Drishti understood from the
whole video before writing any line: the summary, the people (named only once the
video names them) and a story timeline whose moments jump the player there. The
same data downloads as `semantic-information.json`, which also holds the dialogue
it read. The **Voice** page
plays sample lines in each narrator voice and sets the one new videos use
(stored in `_settings/voice.json` in the job storage).

```
.venv/bin/gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 4 --timeout 600 webapp.wsgi:app
```

Open http://127.0.0.1:8000 and sign in with `APP_USERNAME` / `APP_PASSWORD` from `.env`.

- Run **one** gunicorn worker: the job queue lives in that process (see `webapp/jobs.py`).
  Videos are processed one at a time on a background thread.
- `STORAGE_BACKEND=local` keeps jobs under `.localdata/`; `azure` uses Blob Storage
  through the app's managed identity (`AZURE_STORAGE_ACCOUNT_URL`).
- The award-winning clip (`samples/input2_short.mp4` and
  `samples/input2_short_described.mp4`) is shown as the Featured showcase only when
  `SHOW_FEATURED=true`. It is off by default, and a stored copy is removed when the app starts.
- With `USE_MOCK=true` the whole flow works offline (canned text, beeps), and the
  job page shows a "Mock mode" badge.

## Pipeline stages

1. `pipeline/frames.py` — extract a frame per scene change (FFmpeg scene filter).
2. `pipeline/timing.py` — find non-dialogue windows to narrate in: SRT gaps if
   given (still minus any speech the voice-activity model hears, since subtitle
   timings are often a second off), else actual speech is detected directly from the audio with a
   voice-activity model (Silero VAD, run via onnxruntime — see
   `pipeline/models/silero_vad.onnx`), so narration correctly continues under
   background music/noise and only pauses for real dialogue. If there's no
   audio track at all, the whole video counts as one narratable window. Without
   an SRT, the soundtrack is also transcribed (Azure Speech fast transcription),
   and every word it hears is kept free of narration too, which catches lines
   the voice-activity model misses (for example, shouted over loud music).
   Gaps shorter than 2.5 s after padding are left alone rather than squeezed. Each
   window is padded away from dialogue, then split into **beats**: one per shot
   (cut to cut), short shots merged, long shots split at 8 s, each beat with
   its own frames.
3. `pipeline/understand.py` — one GPT-5.6 request over the **whole** video before
   any line is written: about 32 timestamped frames across the runtime, plus the
   dialogue (the SRT if given, else a transcript from Azure Speech fast
   transcription, same key and region). It returns a story guide (people, with
   their names once spoken or shown, and a timeline of events) and a ~150-word
   summary (`SUMMARY_WORDS`). If it fails, the run continues without them.
4. `pipeline/describe.py` — one request per window (Azure OpenAI GPT-5.6 through
   the Responses API with a strict JSON schema, Gemini, or mock) returns one
   line per beat, each within that beat's word budget (`NARRATION_DENSITY`),
   or an empty line when nothing new happens. A line is spoken when its beat
   starts, so it only describes what is on screen then. Each request also gets
   the story guide **up to that pause only** (no spoilers) and the dialogue just
   before it, so lines can name people, follow the plot and not repeat what was said.
5. `pipeline/narrate.py` — narration audio per line (Azure Speech REST API or
   mock beep). HD voices get the plain text and a temperature; AriaNeural gets
   the chosen style. `fit_to_duration()` speeds up (and, as a last resort,
   trims) narration that still runs long. Also voices the summary as `summary.m4a`.
6. `pipeline/mix.py` — puts all lines on one narration track at a steady
   loudness, keeps the soundtrack at its original level and dips it 9 dB only
   while a line plays, then limits peaks and muxes onto the video. Can also
   write the narration alone (`--narration out.m4a`).
7. `pipeline/run.py` — orchestrates stages 1-6 end to end; also importable as
   `run_pipeline(video_path, srt_path=None) -> output_path`, or
   `run_pipeline_detailed(..., out_path=, on_progress=, narration_path=, voice=, temperature=, summary_path=)`
   which reports progress and returns the narration script and summary (used by the web app).

## Deploying to Azure

See [Deployment/README.md](../Deployment/README.md): one command from Cloud Shell
deploys the web app on the shared B2 plan plus Azure OpenAI (GPT-5.6), Speech,
Storage, Key Vault and Application Insights.

## Notes

- All Azure config comes from `.env` (never commit real keys — `.env` is gitignored).
- Mock and real modes return identical shapes from `describe_window()`
  and `narrate()`, so nothing downstream branches on `USE_MOCK`.
- `samples/input.srt` in this repo is a small test fixture — its timings
  don't correspond to any particular sample clip, it just exercises the
  SRT-gap code path.
- `test_gemini_describe.py` is a standalone debug script — not part of the
  pipeline — that runs stages 1-3 and prints each beat's line against its
  word budget, using whichever provider `.env` selects (Azure GPT-5.6 too).
