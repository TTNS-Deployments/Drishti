"""Stage 4: turn a description sentence into a narration audio file.

USE_MOCK selects between the real Azure Speech (neural TTS) call and a mock
that generates a short beep via FFmpeg's sine source. The real path uses the
Speech REST API rather than the Speech SDK: the SDK needs native Linux
libraries (ALSA, OpenSSL) that App Service's Python image doesn't ship, and a
plain HTTPS call returning a WAV file is all this pipeline needs. Both paths share the
same signature and return type so downstream stages never branch on USE_MOCK.

Two kinds of voice are supported:
- HD voices (names containing ":DragonHD", e.g. en-US-Ava:DragonHDLatestNeural)
  read the emotion from the text itself, so the line is sent as plain text with
  a temperature: higher is more expressive and varied, lower is steadier.
- en-US-AriaNeural, voiced with the style Describe picked through express-as.
Any other standard neural voice gets the plain text.
"""

import html
import subprocess
import time
import wave
from pathlib import Path

import requests

import config
from pipeline.util import ARIA_STYLES, WORDS_PER_SECOND, ffmpeg_bin

MIN_DURATION = 1.0
MAX_MOCK_DURATION = 20.0
MAX_SPEEDUP = 1.3

# Only en-US-AriaNeural is known to support the express-as styles Describe
# picks from; other voices would just ignore or error on the SSML tag.
STYLE_CAPABLE_VOICE = "en-US-AriaNeural"
HD_VOICE_MARKER = ":DragonHD"

TTS_OUTPUT_FORMAT = "riff-24khz-16bit-mono-pcm"
TTS_MAX_ATTEMPTS = 4


def narrate(text, out_path, style=None, voice=None, temperature=None):
    """Synthesize narration audio for `text`, writing it to out_path.

    style: an optional delivery style (see pipeline.util.ARIA_STYLES). Only
        applied when the voice supports it; ignored otherwise.
    voice: Azure Speech voice name (default config.AZURE_SPEECH_VOICE).
    temperature: HD voices only (default config.AZURE_SPEECH_HD_TEMPERATURE).

    Returns (audio_path, duration_seconds).
    """
    if config.USE_MOCK:
        return _narrate_mock(text, out_path)
    voice = voice or config.AZURE_SPEECH_VOICE
    if temperature is None:
        temperature = config.AZURE_SPEECH_HD_TEMPERATURE
    return _narrate_real(text, out_path, style, voice, temperature)


def is_hd_voice(voice):
    return HD_VOICE_MARKER in (voice or "")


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
        [ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(audio_path),
         "-filter:a", f"atempo={speedup}", sped_path],
        check=True,
    )
    new_duration = duration / speedup

    if new_duration <= max_duration:
        return sped_path, new_duration, False

    trimmed_path = _with_suffix(audio_path, "_trim")
    subprocess.run(
        [ffmpeg_bin(), "-y", "-loglevel", "error", "-i", sped_path,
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
        ffmpeg_bin(), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=880:duration={duration}",
        "-ar", "44100", "-ac", "1", str(out_path),
    ]
    subprocess.run(cmd, check=True)

    return str(out_path), duration


def _narrate_real(text, out_path, style, voice, temperature):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not config.AZURE_SPEECH_KEY or not config.AZURE_SPEECH_REGION:
        raise RuntimeError("Set AZURE_SPEECH_KEY and AZURE_SPEECH_REGION (or USE_MOCK=true)")

    use_style = style if (style and style in ARIA_STYLES and voice == STYLE_CAPABLE_VOICE) else None
    url = f"https://{config.AZURE_SPEECH_REGION}.tts.speech.microsoft.com/cognitiveservices/v1"
    headers = {
        "Ocp-Apim-Subscription-Key": config.AZURE_SPEECH_KEY,
        "Content-Type": "application/ssml+xml",
        "X-Microsoft-OutputFormat": TTS_OUTPUT_FORMAT,
        "User-Agent": "drishti",
    }
    body = _build_ssml(text, voice, use_style, temperature).encode("utf-8")

    for attempt in range(1, TTS_MAX_ATTEMPTS + 1):
        resp = requests.post(url, headers=headers, data=body, timeout=60)
        if resp.status_code == 200 and resp.content:
            break
        retryable = resp.status_code == 429 or resp.status_code >= 500
        if not retryable or attempt == TTS_MAX_ATTEMPTS:
            raise RuntimeError(
                f"Azure Speech synthesis failed: HTTP {resp.status_code} {resp.text[:200]}"
            )
        delay = float(resp.headers.get("Retry-After") or 2 ** attempt)
        print(f"      speech throttled (HTTP {resp.status_code}), retrying in {delay:.0f}s...")
        time.sleep(delay)

    out_path.write_bytes(resp.content)
    with wave.open(str(out_path), "rb") as wav:
        duration = wav.getnframes() / float(wav.getframerate())
    return str(out_path), duration


def _build_ssml(text, voice, style=None, temperature=None):
    escaped = html.escape(text)
    attributes = f'name="{html.escape(voice)}"'
    if is_hd_voice(voice):
        style = None  # HD voices infer the delivery from the words
        if temperature is not None:
            temperature = min(max(float(temperature), 0.0), 1.0)
            attributes += f' parameters="temperature={temperature:.2f}"'
    inner = f'<mstts:express-as style="{style}">{escaped}</mstts:express-as>' if style else escaped
    return (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
        'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="en-US">'
        f'<voice {attributes}>{inner}</voice></speak>'
    )
