"""Web app settings, all from environment variables (.env locally, app settings on Azure)."""

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

APP_ROOT = Path(__file__).resolve().parent.parent  # drishti-demo/
load_dotenv(APP_ROOT / ".env")


def _secret(name):
    """An env var that may hold a Key Vault reference. App Service passes the
    reference text through unchanged when it can't resolve it (secret not set
    yet, identity not authorized yet): treat that as unset, never as a value."""
    value = os.getenv(name, "")
    return "" if value.startswith("@Microsoft.KeyVault(") else value


def _int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


# Sign-in: one fixed username and password. On Azure both come from Key Vault references.
APP_USERNAME = os.getenv("APP_USERNAME", "").strip()
APP_PASSWORD = _secret("APP_PASSWORD")

# Signs the session cookie. If unset a random key is used, which signs everyone out on restart.
SECRET_KEY = _secret("FLASK_SECRET_KEY") or secrets.token_hex(32)
SESSION_HOURS = _int("SESSION_HOURS", 12)

# Where jobs (uploads, results, job records) are kept.
#   local: files under DATA_DIR      azure: Blob Storage, signed in with the managed identity
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "local").strip().lower()
DATA_DIR = Path(os.getenv("DATA_DIR", APP_ROOT / ".localdata"))
AZURE_STORAGE_ACCOUNT_URL = os.getenv("AZURE_STORAGE_ACCOUNT_URL", "")
AZURE_STORAGE_CONNECTION_STRING = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
STORAGE_CONTAINER = os.getenv("STORAGE_CONTAINER", "jobs")

# Upload limits (cost and memory guard on the shared plan)
# App Service closes requests after ~230 s, so keep uploads modest for slower connections.
MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 100)
MAX_VIDEO_SECONDS = _int("MAX_VIDEO_SECONDS", 600)
# Uploaded videos and results are deleted this many days after upload (0 = keep forever).
# The featured showcase is never deleted.
RETENTION_DAYS = _int("RETENTION_DAYS", 0)
VIDEO_EXTENSIONS = (".mp4", ".mov", ".m4v", ".mkv", ".webm")

# The award-winning sample on the Studio page. Off by default: when off, a stored copy is removed at startup.
SHOW_FEATURED = os.getenv("SHOW_FEATURED", "false").strip().lower() in ("1", "true", "yes")
FEATURED_ORIGINAL = APP_ROOT / "samples" / "input2_short.mp4"
FEATURED_DESCRIBED = APP_ROOT / "samples" / "input2_short_described.mp4"

ENVIRONMENT_NAME = os.getenv("ENVIRONMENT_NAME", "local")
