#!/bin/bash
# Install the mpv-funscript bridge and its mpv script for the current user.
set -euo pipefail

cd "$(dirname "$0")"

command -v uv >/dev/null || { echo "uv is required (runs the bridge and its Python deps)" >&2; exit 1; }

mpv_dir=${MPV_HOME:-~/.config/mpv}
dir=$mpv_dir/scripts/funscript
install -Dm644 funscript.lua "$dir/main.lua"
install -Dm755 mpv-funscript.py "$dir/mpv-funscript.py"
install -Dm644 bridge_core.py "$dir/bridge_core.py"
# Where earlier versions installed; the old script would also load as "funscript"
rm -f "$mpv_dir/scripts/funscript.lua" ~/.local/bin/mpv-funscript
rm -rf ~/.local/lib/mpv-funscript

# Fetch the bridge's dependencies now, rather than on the first scripted video
uv sync --quiet --script "$dir/mpv-funscript.py"

echo "Installed $dir"
