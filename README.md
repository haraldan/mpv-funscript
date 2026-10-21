# mpv-funscript

Plays the `.funscript` next to a video in mpv on an Intiface Central vibrator,
following mpv's own playback position.

- `funscript.lua`: mpv script. When a file with a matching `<video>.funscript`
  loads, it opens mpv's IPC socket, starts the bridge and adds the key bindings.
  Other files are left alone.
- `mpv-funscript.py`: the bridge. Follows mpv's position, turns the script into
  a vibration intensity and sends it to Intiface (`ws://127.0.0.1:12345`). Exits
  with mpv. Run by `uv`, which fetches its one dependency (`buttplug`).

## Install

    ./install.sh

Copies the bridge to `~/.local/bin/mpv-funscript` and the mpv script to
`~/.config/mpv/scripts/funscript.lua`. Rerun after changing either file.

## Use

Start Intiface Central and its server, connect the toy, then open a video that
has a funscript in mpv.

| Key                     | Action                                  |
|-------------------------|-----------------------------------------|
| Ctrl+Up / Ctrl+Down     | Raise / lower maximum intensity (5%)    |
| Ctrl+Right / Ctrl+Left  | Raise / lower minimum intensity (5%)    |
| Ctrl+] / Ctrl+[         | Shift timing earlier / later (25 ms)    |
| Ctrl+m                  | Toggle speed / position mode            |
| Alt+] / Alt+[ (or AltGr) | Raise / lower contrast (0.1)           |

These are the defaults. Change keys and step sizes in
`~/.config/mpv/script-opts/funscript.conf`; `funscript.conf` here lists every
option. Bindings are also available as `script-binding funscript/<name>`
(`max-up`, `max-down`, `min-up`, `min-down`, `offset-up`, `offset-down`, `mode`,
`contrast-up`, `contrast-down`).

In **speed** mode intensity follows how fast the script moves (400 units/s is
full); in **position** mode it follows the script's position. Either is scaled
into the min–max range. **Contrast** then scales the movement around its
average over the surrounding seconds of script (`contrast_window`, 6 s by
default): below 1 flattens it towards the scene's overall level (0 leaves only
that level), above 1 exaggerates it, up to 2. Anything pushed past the range is
cut off at min or max. Settings persist in
`~/.local/state/mpv-funscript/settings.json`, the log in `bridge.log` next to it.
