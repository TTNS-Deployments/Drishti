"""Loads .env and exposes settings used across the pipeline."""

import os

from dotenv import load_dotenv

load_dotenv()

USE_MOCK = os.getenv("USE_MOCK", "true").strip().lower() in ("1", "true", "yes")

# Which real vision provider Describe uses when USE_MOCK=false: "azure" or
# "gemini". Temporary escape hatch for while Azure OpenAI quota is being
# sorted out — Narrate always uses Azure Speech regardless of this setting.
DESCRIBE_PROVIDER = os.getenv("DESCRIBE_PROVIDER", "azure").strip().lower()

AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT", "")
AZURE_OPENAI_KEY = os.getenv("AZURE_OPENAI_KEY", "")
AZURE_OPENAI_DEPLOYMENT = os.getenv("AZURE_OPENAI_DEPLOYMENT", "")

AZURE_SPEECH_KEY = os.getenv("AZURE_SPEECH_KEY", "")
AZURE_SPEECH_REGION = os.getenv("AZURE_SPEECH_REGION", "")
AZURE_SPEECH_VOICE = os.getenv("AZURE_SPEECH_VOICE", "en-US-AriaNeural")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
