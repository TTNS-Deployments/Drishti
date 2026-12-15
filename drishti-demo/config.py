"""Loads .env and exposes settings used across the pipeline."""

import os

from dotenv import load_dotenv

load_dotenv()


def _secret(name):
    """An env var that may hold a Key Vault reference. App Service passes the
    reference text through unchanged when it can't resolve it: treat that as unset."""
    value = os.getenv(name, "")
    return "" if value.startswith("@Microsoft.KeyVault(") else value


def _int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


USE_MOCK = os.getenv("USE_MOCK", "true").strip().lower() in ("1", "true", "yes")

# Which real vision provider Describe uses when USE_MOCK=false: "azure"
# (Azure OpenAI GPT-5.6, production) or "gemini" (fallback for local testing).
DESCRIBE_PROVIDER = os.getenv("DESCRIBE_PROVIDER", "azure").strip().lower()

# Azure OpenAI (GPT-5.6 through the Responses API on the v1 endpoint).
# AZURE_OPENAI_ENDPOINT: https://<resource>.openai.azure.com/
# AZURE_OPENAI_DEPLOYMENT: the deployment name (the ARM template names it after the model, e.g. gpt-5.6-terra)
# AZURE_OPENAI_KEY: leave empty on Azure — the web app signs in with its managed identity
#   (Entra ID); locally, empty means `az login` credentials are used.
AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT", "")
AZURE_OPENAI_KEY = _secret("AZURE_OPENAI_KEY")
AZURE_OPENAI_DEPLOYMENT = os.getenv("AZURE_OPENAI_DEPLOYMENT", "")
AZURE_OPENAI_TOKEN_SCOPE = os.getenv("AZURE_OPENAI_TOKEN_SCOPE", "https://ai.azure.com/.default")
# none | low | medium | high | xhigh | max. Narration is short and descriptive, so low is plenty.
AZURE_OPENAI_REASONING_EFFORT = os.getenv("AZURE_OPENAI_REASONING_EFFORT", "low").strip().lower()
# Upper bound on reasoning + visible output tokens per call.
AZURE_OPENAI_MAX_OUTPUT_TOKENS = _int("AZURE_OPENAI_MAX_OUTPUT_TOKENS", 4000)
# low | high | auto — how much image detail the model sees per frame (cost vs. accuracy).
AZURE_OPENAI_IMAGE_DETAIL = os.getenv("AZURE_OPENAI_IMAGE_DETAIL", "auto").strip().lower()

# Azure Speech (neural TTS through the REST API — no native SDK needed).
AZURE_SPEECH_KEY = _secret("AZURE_SPEECH_KEY")
AZURE_SPEECH_REGION = os.getenv("AZURE_SPEECH_REGION", "")
# HD voices (":DragonHD..." names) read the emotion from the text itself; the
# older en-US-AriaNeural is voiced with an explicit style instead.
AZURE_SPEECH_VOICE = os.getenv("AZURE_SPEECH_VOICE", "en-US-Ava:DragonHDLatestNeural")
# HD voices only: 0.0-1.0. Higher is more expressive and varied, lower is steadier.
AZURE_SPEECH_HD_TEMPERATURE = _float("AZURE_SPEECH_HD_TEMPERATURE", 0.8)

# Share of each gap the narration may fill (0.3-1.0). Lower leaves more room
# for the soundtrack to breathe between lines.
NARRATION_DENSITY = min(max(_float("NARRATION_DENSITY", 0.7), 0.3), 1.0)

# Understand (one pass over the whole video before narration): it writes the
# story guide Describe uses and the spoken summary, a separate audio download.
# Frames sampled across the whole video, and how much detail the model sees in each.
UNDERSTAND_MAX_FRAMES = min(max(_int("UNDERSTAND_MAX_FRAMES", 32), 4), 80)
UNDERSTAND_IMAGE_DETAIL = os.getenv("UNDERSTAND_IMAGE_DETAIL", "low").strip().lower()
# One call per video, so a little more reasoning than the per-pause Describe calls.
UNDERSTAND_REASONING_EFFORT = os.getenv("UNDERSTAND_REASONING_EFFORT", "medium").strip().lower()
UNDERSTAND_MAX_OUTPUT_TOKENS = _int("UNDERSTAND_MAX_OUTPUT_TOKENS", 12000)
# Length of the spoken summary in words (~2.5 words a second).
SUMMARY_WORDS = min(max(_int("SUMMARY_WORDS", 150), 50), 400)
# Transcribe the soundtrack (Azure Speech fast transcription) when no SRT is uploaded.
TRANSCRIBE_DIALOGUE = os.getenv("TRANSCRIBE_DIALOGUE", "true").strip().lower() in ("1", "true", "yes")
# Candidate languages of the dialogue; with several, Azure picks the main one per video.
TRANSCRIBE_LOCALES = [
    loc.strip() for loc in os.getenv("TRANSCRIBE_LOCALES", "en-IN,hi-IN").split(",") if loc.strip()
]

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
