"""The narrator voice: a short catalog to compare, and the choice new jobs use.

The choice is stored in storage at _settings/voice.json, so it survives
restarts and redeploys, and is shared by every instance reading the same
storage. Without it, the deployment's AZURE_SPEECH_VOICE and
AZURE_SPEECH_HD_TEMPERATURE app settings apply.
"""

import json
import logging
import re

import config
from pipeline.narrate import is_hd_voice

log = logging.getLogger("drishti.voices")

SETTINGS_KEY = "_settings/voice.json"
MAX_PREVIEW_CHARS = 600
_VOICE_NAME_RE = re.compile(r"^[a-z]{2,3}-[A-Z]{2,4}-[A-Za-z0-9]+(:[A-Za-z0-9]+)?$")

CATALOG = [
    {
        "name": "en-US-Ava:DragonHDLatestNeural",
        "label": "Ava HD",
        "summary": "Warm, clear female narrator. Reads the mood from the words.",
    },
    {
        "name": "en-US-Andrew:DragonHDLatestNeural",
        "label": "Andrew HD",
        "summary": "Calm, grounded male narrator. Reads the mood from the words.",
    },
    {
        "name": "en-US-Emma:DragonHDLatestNeural",
        "label": "Emma HD",
        "summary": "Bright, friendly female voice. Reads the mood from the words.",
    },
    {
        "name": "en-US-Brian:DragonHDLatestNeural",
        "label": "Brian HD",
        "summary": "Relaxed, conversational male voice. Reads the mood from the words.",
    },
    {
        "name": "en-US-AriaNeural",
        "label": "Aria (standard)",
        "summary": "The voice the award-winning sample used. Mood comes from a style the writer picks.",
    },
]

SAMPLES = [
    {
        "label": "Calm",
        "text": "Morning light spills across the quiet harbour as a young woman walks to the end "
                "of the pier and sits, watching the boats drift out.",
    },
    {
        "label": "Tense",
        "text": "The corridor is dark. She stops. Somewhere behind the door, a lock clicks, "
                "and the handle slowly begins to turn.",
    },
    {
        "label": "Joyful",
        "text": "The crowd erupts as the ball hits the net. He sprints toward the stands, arms wide, "
                "and his teammates pile on top of him, laughing.",
    },
]


def valid_voice_name(name):
    return bool(name) and len(name) <= 80 and bool(_VOICE_NAME_RE.match(name))


def clamp_temperature(value, default=None):
    try:
        return round(min(max(float(value), 0.0), 1.0), 2)
    except (TypeError, ValueError):
        return default if default is not None else config.AZURE_SPEECH_HD_TEMPERATURE


def defaults():
    return {"voice": config.AZURE_SPEECH_VOICE, "temperature": clamp_temperature(config.AZURE_SPEECH_HD_TEMPERATURE)}


def load(storage):
    """The voice new jobs use: {"voice", "temperature", "custom": bool}."""
    current = defaults()
    try:
        data = json.loads(storage.get_bytes(SETTINGS_KEY) or b"{}")
    except ValueError:
        data = {}
    except Exception:  # storage hiccup: fall back to the deployment's voice
        log.warning("Could not read %s", SETTINGS_KEY, exc_info=True)
        data = {}
    if not isinstance(data, dict):
        data = {}
    if valid_voice_name(data.get("voice")):
        current = {"voice": data["voice"], "temperature": clamp_temperature(data.get("temperature"))}
        current["custom"] = True
    else:
        current["custom"] = False
    return current


def save(storage, voice, temperature):
    data = {"voice": voice, "temperature": clamp_temperature(temperature)}
    storage.put_bytes(SETTINGS_KEY, json.dumps(data).encode("utf-8"))
    return data


def reset(storage):
    storage.put_bytes(SETTINGS_KEY, b"{}")


def describe(name):
    """Catalog entry for a voice name, or a generic one for a custom name."""
    for entry in CATALOG:
        if entry["name"] == name:
            return dict(entry, hd=is_hd_voice(name))
    label = name.split("-", 2)[-1].replace(":DragonHDLatestNeural", " HD").replace("Neural", "")
    return {"name": name, "label": label, "summary": "Custom voice.", "hd": is_hd_voice(name)}
