#!/usr/bin/env bash
# Builds the deployable web app package: build/webapp.zip
#
#   Deployment/scripts/package.sh            app code (config.py, pipeline/, webapp/) and the showcase clips
#   Deployment/scripts/package.sh --vendor   the same, plus every Python library in .packages (no remote build needed)
#
# The package runs from a read-only mount on App Service (WEBSITE_RUN_FROM_PACKAGE). With --vendor, Linux x64 /
# Python 3.12 wheels are downloaded into .packages and the app runs with PYTHONPATH=/home/site/wwwroot/.packages.
# FFmpeg comes from the imageio-ffmpeg wheel, so nothing needs installing on the server. Uses tar and Python only
# (no rsync, no zip), so it runs in Azure Cloud Shell, a Codespace and CI.
set -euo pipefail

usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; }
VENDOR=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --vendor) VENDOR=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option $1 (see --help)" >&2; exit 1 ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
APP="$ROOT/drishti-demo"
BUILD="$ROOT/build"
STAGE="$BUILD/webapp"
PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
  for candidate in python3.12 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -m pip --version >/dev/null 2>&1; then PY="$candidate"; break; fi
  done
fi
[[ -n "$PY" ]] || { echo "python3 with pip is required" >&2; exit 1; }
PIP_TARGET_FLAGS=(--quiet --disable-pip-version-check --only-binary=:all: --implementation cp --python-version 3.12
  --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux_2_28_x86_64
  --platform manylinux2010_x86_64 --platform manylinux1_x86_64 --upgrade)

rm -rf "$BUILD" && mkdir -p "$STAGE"

echo "==> Staging the web app"
tar -C "$APP" --exclude='__pycache__' --exclude='*.pyc' -cf - config.py requirements.txt pipeline webapp \
  | tar -C "$STAGE" -xf -
mkdir -p "$STAGE/samples"
cp "$APP/samples/input2_short.mp4" "$APP/samples/input2_short_described.mp4" "$STAGE/samples/"

if [[ $VENDOR -eq 1 ]]; then
  echo "==> Downloading Python libraries for Linux / Python 3.12 into .packages (takes a minute or two)"
  "$PY" -m pip install "${PIP_TARGET_FLAGS[@]}" --target "$STAGE/.packages" -r "$STAGE/requirements.txt"
fi

echo "==> Writing build/webapp.zip"
"$PY" - "$STAGE" "$BUILD/webapp.zip" <<'PYZIP'
import os, sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for folder, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            if name.endswith(".pyc"):
                continue
            path = os.path.join(folder, name)
            z.write(path, os.path.relpath(path, src))  # keeps file modes, so ffmpeg stays executable
PYZIP
echo "Built $BUILD/webapp.zip ($(du -h "$BUILD/webapp.zip" | cut -f1))"
