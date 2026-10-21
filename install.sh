#!/bin/bash
# Install the mpv-funscript bridge and its mpv script for the current user.
set -euo pipefail

cd "$(dirname "$0")"

command -v uv >/dev/null || { echo "uv is required (runs the bridge and its Python deps)" >&2; exit 1; }

install -Dm755 mpv-funscript.py ~/.local/bin/mpv-funscript
install -Dm644 funscript.lua ~/.config/mpv/scripts/funscript.lua

# Fetch the bridge's dependencies now, rather than on the first scripted video
uv sync --quiet --script ~/.local/bin/mpv-funscript

echo "Installed ~/.local/bin/mpv-funscript and ~/.config/mpv/scripts/funscript.lua"
