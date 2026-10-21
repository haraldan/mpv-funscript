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
import bisect
import json
import logging
import os
import sys
import time
from pathlib import Path

from buttplug import ButtplugClient, DeviceOutputCommand, OutputType

INTIFACE_URL = "ws://127.0.0.1:12345"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "mpv-funscript"
SETTINGS_FILE = STATE_DIR / "settings.json"
DEFAULTS = {"min": 0.0, "max": 1.0, "offset_ms": 0, "mode": "speed", "contrast": 1.0}
# Stroke speed (funscript units per second) that counts as full intensity
FULL_SPEED = 400
TICK = 1 / 30
# Seconds of script that contrast's local mean is taken over, centered on now
DEFAULT_CONTRAST_WINDOW = 6
INTIFACE_RETRY = 5

log = logging.getLogger("mpv-funscript")


class Funscript:
    def __init__(self, path):
        data = json.loads(path.read_text())
        actions = sorted(data["actions"], key=lambda a: a["at"])
        invert = data.get("inverted", False)
        self.times = [a["at"] for a in actions]
        self.positions = [100 - a["pos"] if invert else a["pos"] for a in actions]

        # Running integral of each mode's value up to every action, so the mean
        # over any window is two lookups
        self.integrals = {}
        for mode in ("position", "speed"):
            total, integral = 0.0, [0.0]
            for i in range(1, len(self.times)):
                if self.times[i] > self.times[i - 1]:
                    total += self._segment_integral(i, self.times[i], mode)
                integral.append(total)
            self.integrals[mode] = integral

    def _segment_value(self, i, t_ms, mode):
        """Value 0..1 at t_ms within the segment ending at action i."""
        t0, t1 = self.times[i - 1], self.times[i]
        p0, p1 = self.positions[i - 1], self.positions[i]
        if mode == "position":
            return (p0 + (p1 - p0) * (t_ms - t0) / (t1 - t0)) / 100
        return min(abs(p1 - p0) / ((t1 - t0) / 1000) / FULL_SPEED, 1.0)

    def _segment_integral(self, i, t_ms, mode):
        """Integral of the value from action i-1 up to t_ms."""
        t0 = self.times[i - 1]
        if mode == "position":
            start = self.positions[i - 1] / 100
            return (start + self._segment_value(i, t_ms, mode)) / 2 * (t_ms - t0)
        return self._segment_value(i, t_ms, mode) * (t_ms - t0)

    def _integral(self, t_ms, mode):
        i = bisect.bisect_right(self.times, t_ms)
        if i == len(self.times):
            return self.integrals[mode][-1]
        return self.integrals[mode][i - 1] + self._segment_integral(i, t_ms, mode)

    def value(self, t_ms, mode):
        """Intensity 0..1 at t_ms, or None outside the script."""
        i = bisect.bisect_right(self.times, t_ms)
        if i == 0 or i == len(self.times):
            return None
        return self._segment_value(i, t_ms, mode)

    def mean(self, t_ms, mode, window_ms):
        """Mean value over a window centered on t_ms, cut to the script's span."""
        start = max(t_ms - window_ms / 2, self.times[0])
        end = min(t_ms + window_ms / 2, self.times[-1])
        if end <= start:
            return None
        return (self._integral(end, mode) - self._integral(start, mode)) / (end - start)


def funscript_for(path, working_dir):
    if not path or "://" in path:
        return None
    candidate = (Path(working_dir) / path).with_suffix(".funscript")
    return candidate if candidate.is_file() else None


def load_settings():
    try:
        saved = json.loads(SETTINGS_FILE.read_text())
        # Drops settings from older versions, like the former curve
        return {key: saved.get(key, default) for key, default in DEFAULTS.items()}
    except (OSError, ValueError):
        return dict(DEFAULTS)


class Bridge:
    def __init__(self, contrast_window_ms):
        self.settings = load_settings()
        self.contrast_window_ms = contrast_window_ms
        self.writer = None
        self.working_dir = ""
        self.script = None
        self.script_name = ""
        # Load message waits for the Intiface connection attempt, so the two
        # don't replace each other on mpv's single-message OSD
        self.announce_pending = False
        self.time_pos = None
        self.anchor = 0.0
        self.paused = True
        self.cache_paused = False
        self.speed = 1.0

        self.client = None
        self.device = None
        self.connecting = False
        self.next_connect = 0.0
        self.sent = 0.0
        self.sent_at = 0.0

    # mpv side

    async def mpv(self, *command):
        self.writer.write(json.dumps({"command": list(command)}).encode() + b"\n")
        await self.writer.drain()

    async def osd(self, text, duration=2000):
        await self.mpv("show-text", text, duration)

    async def announce(self):
        self.announce_pending = False
        if self.device:
            device = self.device.name
        elif self.client:
            device = "waiting for device"
        else:
            device = "Intiface Central isn't running"
        await self.osd(f"Funscript loaded: {self.script_name}\nDevice: {device}", 4000)

    async def run(self, socket_path):
        reader, self.writer = await asyncio.open_unix_connection(socket_path, limit=2**20)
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
                await self.load_script(data)
            elif name == "time-pos":
                self.time_pos, self.anchor = data, time.monotonic()
            elif name == "pause":
                self.paused = bool(data)
            elif name == "paused-for-cache":
                self.cache_paused = bool(data)
            elif name == "speed":
                self.speed = data or 1.0
        elif event == "client-message":
            args = msg.get("args", [])
            if len(args) >= 2 and args[0] == "funscript":
                await self.command(args[1], float(args[2]) if len(args) > 2 else 0)

    async def load_script(self, path):
        self.script = None
        script_path = funscript_for(path, self.working_dir)
        if not script_path:
            return
        try:
            self.script = Funscript(script_path)
        except (OSError, ValueError, KeyError) as e:
            log.warning("can't read %s: %s", script_path, e)
            await self.osd(f"Funscript unreadable: {script_path.name}")
            return
        log.info("loaded %s (%d actions)", script_path, len(self.script.times))
        self.script_name = script_path.name
        if self.client or self.next_connect:
            # Connection state is already known, from an earlier file
            await self.announce()
        else:
            self.announce_pending = True

    async def command(self, name, amount):
        s = self.settings
        if name == "max":
            s["max"] = round(min(max(s["max"] + amount / 100, s["min"]), 1.0), 2)
        elif name == "min":
            s["min"] = round(min(max(s["min"] + amount / 100, 0.0), s["max"]), 2)
        elif name == "offset":
            s["offset_ms"] += int(amount)
        elif name == "mode":
            s["mode"] = "position" if s["mode"] == "speed" else "speed"
        elif name == "contrast":
            s["contrast"] = round(min(max(s["contrast"] + amount, 0.0), 2.0), 2)
        else:
            return

        STATE_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(s, indent=2) + "\n")

        if name in ("min", "max"):
            await self.osd(f"Intensity {s['min']:.0%}–{s['max']:.0%}")
        elif name == "offset":
            await self.osd(f"Funscript offset {s['offset_ms']:+d} ms")
        elif name == "contrast":
            await self.osd(f"Funscript contrast {s['contrast']:.1f}")
        else:
            await self.osd(f"Funscript mode: {s['mode']}")

    def playback_ms(self):
        """Script time now, extrapolated between mpv's time-pos updates."""
        if self.time_pos is None:
            return None
        t = self.time_pos
        if not (self.paused or self.cache_paused):
            # Cap the extrapolation so a stall doesn't run ahead of the video
            t += min(time.monotonic() - self.anchor, 0.25) * self.speed
        return t * 1000 + self.settings["offset_ms"]

    def target(self):
        if not self.script or self.paused or self.cache_paused:
            return 0.0
        t = self.playback_ms()
        value = None if t is None else self.script.value(t, self.settings["mode"])
        if value is None:
            return 0.0
        s = self.settings
        span = s["max"] - s["min"]
        intensity = s["min"] + value * span
        if s["contrast"] == 1.0:
            return intensity
        # Contrast scales the movement around its local mean (in the range
        # already), so below 1 it flattens towards the scene's level and above
        # 1 it exaggerates; anything pushed past the range is cut off
        mean = self.script.mean(t, s["mode"], self.contrast_window_ms)
        if mean is None:
            return intensity
        mean = s["min"] + mean * span
        return min(max(mean + (intensity - mean) * s["contrast"], s["min"]), s["max"])

    async def tick_loop(self):
        while True:
            if self.script and not self.client and not self.connecting and time.monotonic() >= self.next_connect:
                asyncio.create_task(self.connect_intiface())
            await self.send(self.target())
            await asyncio.sleep(TICK)

    # Intiface side

    async def connect_intiface(self):
        self.connecting = True
        client = ButtplugClient("mpv-funscript")
        client.on_device_added = self.device_added
        client.on_device_removed = self.device_removed
        client.on_server_disconnect = self.server_disconnected
        try:
            await client.connect(INTIFACE_URL)
        except Exception as e:
            log.info("Intiface not reachable: %s", e)
            self.next_connect = time.monotonic() + INTIFACE_RETRY
            if self.announce_pending:
                await self.announce()
            return
        finally:
            self.connecting = False

        self.client = client
        log.info("connected to %s", client.server_name)
        for device in client.devices.values():
            self.device_added(device)
        if not self.device:
            await client.start_scanning()
        if self.announce_pending:
            await self.announce()

    def device_added(self, device):
        if self.device or not device.has_output(OutputType.VIBRATE):
            return
        self.device, self.sent = device, 0.0
        log.info("using %s", device.name)
        if not self.announce_pending:
            asyncio.create_task(self.osd(f"Funscript device: {device.name}"))
        if self.client and self.client.scanning:
            asyncio.create_task(self.client.stop_scanning())

    def device_removed(self, device):
        if self.device and device.index == self.device.index:
            log.info("lost %s", device.name)
            self.device = None
            asyncio.create_task(self.osd(f"Funscript device disconnected: {device.name}"))

    def server_disconnected(self):
        log.info("Intiface disconnected")
        self.client = self.device = None
        self.next_connect = time.monotonic() + INTIFACE_RETRY

    async def send(self, value):
        if not self.device:
            return
        now = time.monotonic()
        if abs(value - self.sent) < 0.01 and (value > 0 or self.sent == 0):
            return
        if now - self.sent_at < self.device.message_timing_gap / 1000:
            return
        self.sent, self.sent_at = value, now
        try:
            await self.device.run_output(DeviceOutputCommand(OutputType.VIBRATE, value))
        except Exception as e:
            log.warning("vibrate failed: %s", e)

    async def shutdown(self):
        if self.client:
            try:
                if self.device:
                    await self.device.stop()
                await self.client.disconnect()
            except Exception as e:
                log.warning("shutdown: %s", e)


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit("usage: mpv-funscript <mpv-ipc-socket> [contrast-window-seconds]")
    window_s = float(sys.argv[2]) if len(sys.argv) == 3 else DEFAULT_CONTRAST_WINDOW
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=STATE_DIR / "bridge.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    socket_path = Path(sys.argv[1])
    try:
        asyncio.run(Bridge(window_s * 1000).run(socket_path))
    except (ConnectionError, FileNotFoundError) as e:
        log.info("mpv gone: %s", e)
    finally:
        # mpv leaves the socket funscript.lua created for it behind
        if socket_path.name.startswith("mpv-funscript-"):
            socket_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
