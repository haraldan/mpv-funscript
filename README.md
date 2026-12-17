# mpv-funscript

Plays the `.funscript` that goes with a video on an Intiface Central vibrator,
following the player's own playback position. Works with mpv (Linux and
Windows) and with HereSphere in PC VR (Windows, through SteamVR).

- `bridge_core.py`: shared by both. Turns the script into a vibration
  intensity and sends it to Intiface (`ws://127.0.0.1:12345`).
- `funscript.lua`: mpv script. When a file with a matching `<video>.funscript`
  loads, it opens mpv's IPC socket (a named pipe on Windows), starts the mpv
  bridge and adds the key bindings. Other files are left alone.
- `mpv-funscript.py`: the mpv bridge. Follows mpv's position and exits with
  mpv. Run by `uv`, which fetches its one dependency (`buttplug`).
- `heresphere-funscript.py` and `vr_overlay.py`: the HereSphere bridge, with
  its controls on a panel floating in VR. See [HereSphere](#heresphere).

# mpv

## Install

Linux:

    ./install.sh

Windows (PowerShell; installs [uv](https://docs.astral.sh/uv/) with winget
first if it's missing):

    .\install.ps1

Both install `funscript.lua` and the bridge as one script folder,
`scripts/funscript/` in mpv's config folder: `$MPV_HOME` if set, else
`~/.config/mpv` on Linux, and `portable_config` beside `mpv.exe` or
`%APPDATA%\mpv` on Windows (`-MpvDir` picks another). Rerun after changing any
of the files. On Windows mpv starts the bridge with `uvw`, uv's windowless
variant, so no console pops up.

## Use

Start Intiface Central and its server, connect the toy, then open a video that
has a funscript in mpv.

| Key                     | Action                                  |
|-------------------------|-----------------------------------------|
| Ctrl+Up / Ctrl+Down     | Raise / lower maximum intensity (10%)   |
| Ctrl+Right / Ctrl+Left  | Raise / lower minimum intensity (10%)   |
| Ctrl+] / Ctrl+[         | Shift timing earlier / later (25 ms)    |
| Ctrl+m                  | Toggle speed / position mode            |
| Ctrl+i                  | Toggle inverted range                   |
| Alt+] / Alt+[ (or AltGr) | Raise / lower contrast (0.1)           |

These are the defaults. Change keys and step sizes in
`script-opts/funscript.conf` in mpv's config folder; `funscript.conf` here lists every
option. Bindings are also available as `script-binding funscript/<name>`
(`max-up`, `max-down`, `min-up`, `min-down`, `offset-up`, `offset-down`, `mode`,
`invert`, `contrast-up`, `contrast-down`).

In **position** mode (the default) intensity follows the script's position; in
**speed** mode it follows how fast the script moves (400 units/s is full).
Speed is scaled into the min–max range, so faster movement vibrates harder.
Position is mapped onto it the other way round: high positions give the
minimum, low ones the maximum. With the range **inverted**, high positions give
the maximum and low ones the minimum; inverting has no effect in speed mode.
**Contrast** then scales the movement around its
average over the surrounding seconds of script (`contrast_window`, 6 s by
default): below 1 flattens it towards the scene's overall level (0 leaves only
that level), above 1 exaggerates it, up to 2. Anything pushed past the range is
cut off at min or max. Settings persist in
`~/.local/state/mpv-funscript/settings.json` (`%LOCALAPPDATA%\mpv-funscript`
on Windows), the log in `bridge.log` next to it.

# HereSphere

Windows, PC VR. HereSphere has to run through SteamVR (from Steam, or with
SteamVR as the OpenXR runtime): the controls are a SteamVR overlay.

## Setup

1. In HereSphere's settings, enable the timestamp server.
2. With SteamVR running, from this folder:

       .\install.ps1 -SteamVR

   This installs uv if needed, copies the bridge to
   `%LOCALAPPDATA%\mpv-funscript\heresphere` and has SteamVR start that copy
   with itself from the next SteamVR start on (it's listed under SteamVR's
   startup overlay apps, where it can be switched off). Rerun `.\install.ps1`
   after changing the bridge; it registers the new copy again while SteamVR
   runs. `uv run heresphere-funscript.py --unregister` undoes it.

   To try it without registering, run `uv run heresphere-funscript.py` here
   before starting HereSphere; errors then show in the terminal.

Start Intiface Central and its server, connect the toy, then play a video
that has a funscript. While one is loaded, a **Funscript** panel floats in
front of you with the same settings as mpv's key bindings. Point at it with
either controller and pull the trigger to press a button; point at it and
hold grip to move it. It stays where you let go, also next time; if that's
out of reach (over 3 m away, or behind you) when a scripted video starts, it
comes back in front of you.
Short messages show in front of you. With no script, or outside HereSphere,
none of it shows.

While you point at the panel, the bridge claims the trigger and grip so
HereSphere doesn't react to them too. SteamVR only allows that with
**Experimental overlay input overrides** on (SteamVR settings → Developer);
without it HereSphere sees those presses as well. Trigger and grip are bound
for Quest/Rift, Index, Vive and Windows Mixed Reality controllers; others can
be bound in SteamVR's controller bindings, under "Funscript for HereSphere".

## Finding the script

Videos streamed from [Stash](https://stashapp.cc) get their script straight
from Stash: HereSphere reports the stream URL, which carries the scene, and
the bridge downloads `/scene/<id>/funscript` from the same server, so file
names don't matter. If Stash asks for a login, the bridge needs Stash's API
key (Settings → Security): `install.ps1` asks for it while none is set, or
takes it as `-StashApiKey <key>`, and saves it as `stash_api_key` in
`heresphere.json` (below). Without it the bridge reuses the stream URL's
query, which only works when that carries the API key; links from stash-vr
are signed for the stream alone.

Other videos, or a Stash scene whose script Stash can't serve, fall back to
the path HereSphere reports. The script is looked for:

1. beside the video, after `path_map` turns the reported start of a URL into
   a local folder;
2. otherwise by name (`<video name>.funscript`) in `script_dirs` and their
   subfolders.

Both are set in `%LOCALAPPDATA%\mpv-funscript\heresphere.json`, along with
the Stash API key, step sizes and contrast window (all optional):

```json
{
  "path_map": { "http://192.168.1.10:9999/videos/": "D:\\VR" },
  "script_dirs": ["D:\\Funscripts"],
  "stash_api_key": "",
  "intensity_step": 10,
  "offset_step": 25,
  "contrast_step": 0.1,
  "contrast_window": 6,
  "host": "127.0.0.1",
  "port": 23554
}
```

To see what HereSphere actually reports, run `uv run heresphere-funscript.py
--dump` and open a video: every packet is printed. Settings are shared with
the mpv bridge (`settings.json` in the same folder); the log is
`heresphere.log` there.
