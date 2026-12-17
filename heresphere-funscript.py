#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11,<3.15"
# dependencies = ["buttplug>=1.0,<2", "openvr>=2.12,<3", "pillow>=10.1"]
# ///
"""Drive an Intiface vibrator from the .funscript of the video playing in
HereSphere (PC VR), with its controls on a SteamVR dashboard tab.

Follows HereSphere's timestamp server (Settings → enable it; port 23554),
which sends length-prefixed JSON packets with the video's path, position and
play state. Videos streamed from Stash get their script from Stash; others
from beside the video. Runs until stopped, reconnecting as HereSphere comes
and goes.

    heresphere-funscript.py              run it
    heresphere-funscript.py --dump       also print every packet HereSphere sends
    heresphere-funscript.py --register   have SteamVR start it (SteamVR running)
    heresphere-funscript.py --unregister undo --register
"""

import argparse
import asyncio
import json
import logging
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlsplit

import vr_overlay
from bridge_core import DEFAULT_CONTRAST_WINDOW, STATE_DIR, Bridge, log

CONFIG_FILE = STATE_DIR / "heresphere.json"
CONFIG_DEFAULTS = {
    "host": "127.0.0.1",
    "port": 23554,
    # Start of the path HereSphere reports → local folder it stands for
    "path_map": {},
    # Folders searched (with subfolders) for <video name>.funscript when there
    # is none beside the video
    "script_dirs": [],
    # Stash's API key (Settings → Security), for fetching scripts from Stash
    # when the stream URL HereSphere reports doesn't carry it
    "stash_api_key": "",
    "intensity_step": 10,
    "offset_step": 25,
    "contrast_step": 0.1,
    "contrast_window": DEFAULT_CONTRAST_WINDOW,
}
MANIFEST_FILE = STATE_DIR / "heresphere-funscript.vrmanifest"
HERESPHERE_RETRY = 3
KEEPALIVE = 1
STASH_TIMEOUT = 10


def load_config():
    try:
        saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        saved = {}
    return {key: saved.get(key, default) for key, default in CONFIG_DEFAULTS.items()}


def stash_scene(resource, api_key):
    """Scene id and script request when the video streams from Stash, whose
    stream URLs look like http://host:9999/scene/<id>/stream?apikey=... (or,
    from stash-vr, stream.mp4?...&signature=...). With api_key the request
    authenticates with it; without, it reuses the stream URL's query, which
    only works when that carries the API key."""
    if not resource:
        return None
    url = urlsplit(resource)
    match = re.fullmatch(r"/scene/(\d+)/stream(?:\.\w+)?", url.path)
    if not match:
        return None
    script_url = f"{url.scheme}://{url.netloc}/scene/{match[1]}/funscript"
    if api_key:
        return match[1], urllib.request.Request(script_url, headers={"ApiKey": api_key})
    query = f"?{url.query}" if url.query else ""
    return match[1], urllib.request.Request(script_url + query)


def fetch_stash_script(scene, request):
    """The scene's funscript from Stash, or None if it has none or Stash
    can't be reached or won't let us in."""
    try:
        with urllib.request.urlopen(request, timeout=STASH_TIMEOUT) as response:
            # Stash sends requests it doesn't accept to its login page
            if urlsplit(response.geturl()).path == "/login":
                log.warning("Stash wants a login for scene %s: set stash_api_key in %s", scene, CONFIG_FILE)
                return None
            return response.read().decode("utf-8-sig")
    except urllib.error.HTTPError as e:
        # The URL can carry the API key, so it stays out of the log
        log.info("no script in Stash for scene %s: HTTP %d", scene, e.code)
    except (urllib.error.URLError, OSError) as e:
        log.warning("can't reach Stash for scene %s: %s", scene, getattr(e, "reason", e))
    return None


def funscript_for(path, config):
    if not path:
        return None
    for prefix, folder in config["path_map"].items():
        if path.startswith(prefix):
            path = str(Path(folder) / unquote(path[len(prefix):]).lstrip("/\\"))
            break
    if path.startswith("file:///"):
        path = unquote(path[len("file:///"):])

    if "://" not in path:
        try:
            candidate = Path(path).with_suffix(".funscript")
        except ValueError:
            return None
        if candidate.is_file():
            return candidate

    # Last part of a path or URL, without any query
    name = Path(unquote(re.split(r"[\\/]", path.split("?")[0])[-1])).stem + ".funscript"
    for folder in config["script_dirs"]:
        for candidate in Path(folder).rglob("*.funscript"):
            if candidate.name.lower() == name.lower():
                return candidate
    return None


class HereSphereBridge(Bridge):
    # HereSphere reports the position less often than mpv
    max_extrapolation = 1.5

    def __init__(self, config, dump):
        super().__init__(config["contrast_window"] * 1000)
        self.config = config
        self.dump = dump
        self.video = None
        self.finding = None
        # Scripts fetched from Stash, by scene id
        self.stash_scripts = {}
        self.overlay = vr_overlay.Overlay(self, config)

    def notify(self, text, duration=2000):
        self.overlay.toast(text, duration)
        self.overlay.dirty = True

    def set_script(self, text, name=None, source=None):
        super().set_script(text, name, source)
        self.overlay.active = self.script is not None
        self.overlay.dirty = True

    async def run(self, exit_with_steamvr):
        ticker = asyncio.create_task(self.tick_loop())
        overlay = asyncio.create_task(self.overlay.run())
        follower = asyncio.create_task(self.follow_heresphere())
        try:
            while True:
                done, _ = await asyncio.wait([overlay, follower], return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                if follower in done or exit_with_steamvr:
                    return
                # SteamVR quit but we keep playing; pick it up if it comes back
                overlay = asyncio.create_task(self.overlay.run())
        finally:
            for task in (ticker, overlay, follower):
                task.cancel()
            self.overlay.stop()
            await self.shutdown()

    async def follow_heresphere(self):
        host, port = self.config["host"], self.config["port"]
        while True:
            try:
                reader, writer = await asyncio.open_connection(host, port)
            except OSError:
                await asyncio.sleep(HERESPHERE_RETRY)
                continue
            log.info("connected to HereSphere at %s:%d", host, port)
            keepalive = asyncio.create_task(self.keep_alive(writer))
            try:
                while True:
                    length = int.from_bytes(await reader.readexactly(4), "little")
                    if length:
                        self.handle(json.loads(await reader.readexactly(length)))
            except (OSError, asyncio.IncompleteReadError) as e:
                log.info("HereSphere gone: %s", e)
            finally:
                keepalive.cancel()
                writer.close()
            self.video = self.time_pos = None
            self.paused = True
            if self.finding:
                self.finding.cancel()
            self.set_script(None)
            await asyncio.sleep(HERESPHERE_RETRY)

    async def find_script(self, path, resource):
        """Load the video's script: from Stash if it streams from there, else
        from beside the video (both can take a while, so off the event loop)."""
        # Stash puts the scene's title last in the path
        title = re.split(r"[\\/]", path)[-1] if path else None
        stash = stash_scene(resource, self.config["stash_api_key"])
        log.info("video: %s", path or (f"Stash scene {stash[0]}" if stash else "?"))
        if stash:
            scene, request = stash
            if scene not in self.stash_scripts:
                text = await asyncio.to_thread(fetch_stash_script, scene, request)
                if text is None:
                    text = await self.local_script_text(path)
                    if text is None:
                        return
                self.stash_scripts[scene] = text
            self.set_script(self.stash_scripts[scene], title or f"Stash scene {scene}", f"Stash scene {scene}")
            return
        self.load_script(await asyncio.to_thread(funscript_for, path, self.config))

    async def local_script_text(self, path):
        script_path = await asyncio.to_thread(funscript_for, path, self.config)
        if not script_path:
            return None
        try:
            return await asyncio.to_thread(script_path.read_text, encoding="utf-8-sig")
        except OSError as e:
            log.warning("can't read %s: %s", script_path, e)
            return None

    async def keep_alive(self, writer):
        """Empty packets, which HereSphere expects to keep the connection open."""
        while True:
            writer.write(b"\0\0\0\0")
            await writer.drain()
            await asyncio.sleep(KEEPALIVE)

    def handle(self, msg):
        if self.dump:
            print(json.dumps(msg), flush=True)
        video = msg.get("resource") or msg.get("path") or None
        if video != self.video:
            self.video = video
            # Nothing plays until the new video's script is found
            self.set_script(None)
            if self.finding:
                self.finding.cancel()
            self.finding = asyncio.create_task(self.find_script(msg.get("path"), msg.get("resource")))
        if msg.get("currentTime") is not None:
            self.time_pos, self.anchor = msg["currentTime"], time.monotonic()
        # 0 is playing, 1 paused
        self.paused = msg.get("playerState", 1) != 0
        self.speed = msg.get("playbackSpeed") or 1.0


def main():
    parser = argparse.ArgumentParser(description="Play HereSphere's funscripts on an Intiface vibrator.")
    parser.add_argument("--dump", action="store_true", help="print every packet HereSphere sends")
    parser.add_argument("--register", action="store_true", help="have SteamVR start this with itself")
    parser.add_argument("--unregister", action="store_true", help="stop SteamVR starting this")
    # Passed by SteamVR, through the manifest --register writes
    parser.add_argument("--exit-with-steamvr", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve()
    if args.register:
        # uvw is uv without a console window
        uv = shutil.which("uvw") or shutil.which("uv")
        if not uv:
            sys.exit("uv isn't on PATH")
        vr_overlay.register(MANIFEST_FILE, uv, f'run --quiet --script "{script}" --exit-with-steamvr')
        print(f"Registered with SteamVR; it starts {script.name} from now on.")
        return
    if args.unregister:
        vr_overlay.unregister(MANIFEST_FILE)
        print("Unregistered from SteamVR.")
        return

    logging.basicConfig(
        filename=STATE_DIR / "heresphere.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    config = load_config()
    try:
        asyncio.run(HereSphereBridge(config, args.dump).run(args.exit_with_steamvr))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
