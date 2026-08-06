"""Stage 4: turn a description sentence into a narration audio file.

USE_MOCK selects between the real Azure Speech (neural TTS) call and a mock
that generates a short beep via FFmpeg's sine source. Both paths share the
same signature and return type so downstream stages never branch on USE_MOCK.
"""

import html
import subprocess
from pathlib import Path

import config
from pipeline.util import ARIA_STYLES, WORDS_PER_SECOND

MIN_DURATION = 1.0
MAX_MOCK_DURATION = 20.0
MAX_SPEEDUP = 1.3

# Only en-US-AriaNeural is known to support the express-as styles Describe
# picks from; other voices would just ignore or error on the SSML tag.
STYLE_CAPABLE_VOICE = "en-US-AriaNeural"


def narrate(text, out_path, style=None):
    """Synthesize narration audio for `text`, writing it to out_path.

    style: an optional delivery style (see pipeline.util.ARIA_STYLES). Only
    applied when the configured voice supports it; ignored otherwise.

    Returns (audio_path, duration_seconds).
    """
    if config.USE_MOCK:
        return _narrate_mock(text, out_path)
    return _narrate_real(text, out_path, style)


def fit_to_duration(audio_path, duration, max_duration):
    """If audio_path is longer than max_duration, speed it up (capped at
    MAX_SPEEDUP to stay natural-sounding) and hard-trim any remainder.

    Returns (audio_path, duration_seconds, was_trimmed). was_trimmed is True
    only if content had to be cut off after speeding up.
    """
    if max_duration <= 0 or duration <= max_duration:
        return audio_path, duration, False

    speedup = min(duration / max_duration, MAX_SPEEDUP)
    sped_path = _with_suffix(audio_path, "_fit")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(audio_path),
         "-filter:a", f"atempo={speedup}", sped_path],
        check=True,
    )
    new_duration = duration / speedup

    if new_duration <= max_duration:
        return sped_path, new_duration, False

    trimmed_path = _with_suffix(audio_path, "_trim")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", sped_path,
         "-t", str(max_duration), trimmed_path],
        check=True,
    )
    return trimmed_path, max_duration, True


def _with_suffix(path, suffix):
    p = Path(path)
    return str(p.with_name(p.stem + suffix + p.suffix))


def _narrate_mock(text, out_path):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    word_count = max(len(text.split()), 1)
    duration = min(max(word_count / WORDS_PER_SECOND, MIN_DURATION), MAX_MOCK_DURATION)

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=880:duration={duration}",
        "-ar", "44100", "-ac", "1", str(out_path),
    ]
    subprocess.run(cmd, check=True)

    return str(out_path), duration


def _narrate_real(text, out_path, style=None):
    import azure.cognitiveservices.speech as speechsdk

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    voice = config.AZURE_SPEECH_VOICE
    speech_config = speechsdk.SpeechConfig(
        subscription=config.AZURE_SPEECH_KEY, region=config.AZURE_SPEECH_REGION
    )
    speech_config.speech_synthesis_voice_name = voice
    audio_config = speechsdk.audio.AudioOutputConfig(filename=str(out_path))

    synthesizer = speechsdk.SpeechSynthesizer(
        speech_config=speech_config, audio_config=audio_config
    )

    if style and style in ARIA_STYLES and voice == STYLE_CAPABLE_VOICE:
        result = synthesizer.speak_ssml_async(_build_ssml(text, voice, style)).get()
    else:
        result = synthesizer.speak_text_async(text).get()

    if result.reason != speechsdk.ResultReason.SynthesizingAudioCompleted:
        raise RuntimeError(f"Azure Speech synthesis failed: {result.reason}")

    duration = result.audio_duration.total_seconds()
    return str(out_path), duration


def _build_ssml(text, voice, style):
    escaped = html.escape(text)
    return (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
        'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="en-US">'
        f'<voice name="{voice}">'
        f'<mstts:express-as style="{style}">{escaped}</mstts:express-as>'
        "</voice></speak>"
    )
