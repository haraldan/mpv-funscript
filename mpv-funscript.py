#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11,<3.15"
# dependencies = ["buttplug>=1.0,<2"]
# ///
"""Drive an Intiface vibrator from the .funscript next to the video playing in mpv.

Started by the funscript.lua mpv script with the path of mpv's IPC socket,
and exits when mpv closes. Intensity follows the script's stroke speed (or its
position), scaled into a min-max range that mpv key bindings adjust.
"""

import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from bridge_core import DEFAULT_CONTRAST_WINDOW, STATE_DIR, Bridge, log


def funscript_for(path, working_dir):
    if not path or "://" in path:
        return None
    candidate = (Path(working_dir) / path).with_suffix(".funscript")
    return candidate if candidate.is_file() else None


async def connect(socket_path):
    """Streams for mpv's IPC: a Unix socket, or a named pipe on Windows."""
    if sys.platform != "win32":
        return await asyncio.open_unix_connection(socket_path, limit=2**20)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=2**20)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.create_pipe_connection(lambda: protocol, socket_path)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


class MpvBridge(Bridge):
    def __init__(self, contrast_window_ms):
        super().__init__(contrast_window_ms)
        self.writer = None
        self.working_dir = ""

    async def mpv(self, *command):
        self.writer.write(json.dumps({"command": list(command)}).encode() + b"\n")
        await self.writer.drain()

    async def osd(self, text, duration=2000):
        await self.mpv("show-text", text, duration)

    def notify(self, text, duration=2000):
        asyncio.create_task(self.osd(text, duration))

    async def run(self, socket_path):
        reader, self.writer = await connect(socket_path)
        for i, name in enumerate(["working-directory", "path", "time-pos", "pause", "paused-for-cache", "speed"], 1):
            await self.mpv("observe_property", i, name)

        ticker = asyncio.create_task(self.tick_loop())
        try:
            while line := await reader.readline():
                await self.handle(json.loads(line))
        finally:
            ticker.cancel()
            await self.shutdown()

    async def handle(self, msg):
        event = msg.get("event")
        if event == "property-change":
            name, data = msg["name"], msg.get("data")
            if name == "working-directory":
                self.working_dir = data or ""
            elif name == "path":
                self.load_script(funscript_for(data, self.working_dir))
            elif name == "time-pos":
                self.time_pos, self.anchor = data, time.monotonic()
            elif name == "pause":
                self.paused = bool(data)
            elif name == "paused-for-cache":
                self.stalled = bool(data)
            elif name == "speed":
                self.speed = data or 1.0
        elif event == "client-message":
            args = msg.get("args", [])
            if len(args) >= 2 and args[0] == "funscript":
                text = self.command(args[1], float(args[2]) if len(args) > 2 else 0)
                if text:
                    await self.osd(text)


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit("usage: mpv-funscript <mpv-ipc-socket-or-pipe> [contrast-window-seconds]")
    window_s = float(sys.argv[2]) if len(sys.argv) == 3 else DEFAULT_CONTRAST_WINDOW
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=STATE_DIR / "bridge.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    socket_path = sys.argv[1]
    try:
        asyncio.run(MpvBridge(window_s * 1000).run(socket_path))
    except (ConnectionError, FileNotFoundError) as e:
        log.info("mpv gone: %s", e)
    finally:
        # mpv leaves the socket funscript.lua created for it behind (pipes go
        # away by themselves)
        if sys.platform != "win32" and Path(socket_path).name.startswith("mpv-funscript-"):
            Path(socket_path).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
