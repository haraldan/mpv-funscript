"""Shared by the mpv and HereSphere bridges: the funscript, the settings that
turn it into a vibration intensity, and the Intiface connection that plays it.

A player-specific subclass of Bridge feeds in the player's position and state
and shows the bridge's messages.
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
if sys.platform == "win32":
    STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "mpv-funscript"
else:
    STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "mpv-funscript"
SETTINGS_FILE = STATE_DIR / "settings.json"
DEFAULTS = {"min": 0.0, "max": 1.0, "offset_ms": 0, "mode": "position", "contrast": 1.0, "invert": False}
# Stroke speed (funscript units per second) that counts as full intensity
FULL_SPEED = 400
TICK = 1 / 30
# Seconds of script that contrast's local mean is taken over, centered on now
DEFAULT_CONTRAST_WINDOW = 6
INTIFACE_RETRY = 5

log = logging.getLogger("mpv-funscript")


class Funscript:
    def __init__(self, text):
        data = json.loads(text)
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


def load_settings():
    try:
        saved = json.loads(SETTINGS_FILE.read_text())
        # Drops settings from older versions, like the former curve
        return {key: saved.get(key, default) for key, default in DEFAULTS.items()}
    except (OSError, ValueError):
        return dict(DEFAULTS)


class Bridge:
    # Longest the position is run ahead of the player's last report, so a
    # stall doesn't run ahead of the video
    max_extrapolation = 0.25

    def __init__(self, contrast_window_ms):
        self.settings = load_settings()
        self.contrast_window_ms = contrast_window_ms
        self.script = None
        self.script_name = ""
        # Load message waits for the Intiface connection attempt, so the two
        # don't replace each other on a single-message OSD
        self.announce_pending = False
        self.time_pos = None
        self.anchor = 0.0
        self.paused = True
        # Playing but waiting on the player, like mpv's paused-for-cache
        self.stalled = False
        self.speed = 1.0
        # Last intensity worked out, for display
        self.intensity = 0.0

        self.client = None
        self.device = None
        self.connecting = False
        self.next_connect = 0.0
        self.sent = 0.0
        self.sent_at = 0.0

    def notify(self, text, duration=2000):
        """Show a message to the viewer. Subclasses decide how."""

    def device_status(self):
        if self.device:
            return self.device.name
        if self.client:
            return "waiting for device"
        if self.next_connect:
            return "Intiface Central isn't running"
        return "connecting to Intiface"

    def announce(self):
        self.announce_pending = False
        self.notify(f"Funscript loaded: {self.script_name}\nDevice: {self.device_status()}", 4000)

    def load_script(self, script_path):
        """Play the script at script_path from now on, or nothing if it's None."""
        if not script_path:
            self.set_script(None)
            return
        try:
            text = script_path.read_text(encoding="utf-8-sig")
        except OSError as e:
            log.warning("can't read %s: %s", script_path, e)
            self.set_script(None)
            self.notify(f"Funscript unreadable: {script_path.name}")
            return
        self.set_script(text, script_path.name, script_path)

    def set_script(self, text, name=None, source=None):
        """Play the funscript JSON in text from now on, or nothing if it's None.
        name is what the viewer sees, source what the log names."""
        self.script = None
        if text is None:
            return
        try:
            self.script = Funscript(text)
        except (ValueError, KeyError, TypeError) as e:
            log.warning("can't read %s: %s", source, e)
            self.notify(f"Funscript unreadable: {name}")
            return
        log.info("loaded %s (%d actions)", source, len(self.script.times))
        self.script_name = name
        if self.client or self.next_connect:
            # Connection state is already known, from an earlier file
            self.announce()
        else:
            self.announce_pending = True

    def command(self, name, amount=0):
        """Adjust a setting and save it. Returns a message describing it."""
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
        elif name == "invert":
            s["invert"] = not s["invert"]
        else:
            return None

        STATE_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(s, indent=2) + "\n")

        if name in ("min", "max"):
            return f"Intensity {s['min']:.0%}–{s['max']:.0%}"
        if name == "offset":
            return f"Funscript offset {s['offset_ms']:+d} ms"
        if name == "contrast":
            return f"Funscript contrast {s['contrast']:.1f}"
        if name == "invert":
            note = " (position mode only)" if s["mode"] == "speed" else ""
            return f"Funscript range {'inverted' if s['invert'] else 'normal'}{note}"
        return f"Funscript mode: {s['mode']}"

    def playback_ms(self):
        """Script time now, extrapolated between the player's position reports."""
        if self.time_pos is None:
            return None
        t = self.time_pos
        if not (self.paused or self.stalled):
            t += min(time.monotonic() - self.anchor, self.max_extrapolation) * self.speed
        return t * 1000 + self.settings["offset_ms"]

    def target(self):
        if not self.script or self.paused or self.stalled:
            return 0.0
        t = self.playback_ms()
        value = None if t is None else self.script.value(t, self.settings["mode"])
        if value is None:
            return 0.0
        s = self.settings
        # In position mode high positions normally give the minimum and low
        # ones the maximum, the other way round when inverted. Speed always
        # gives more intensity for faster movement.
        flip = s["mode"] == "position" and not s["invert"]
        if flip:
            value = 1 - value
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
        if flip:
            mean = 1 - mean
        mean = s["min"] + mean * span
        return min(max(mean + (intensity - mean) * s["contrast"], s["min"]), s["max"])

    async def tick_loop(self):
        while True:
            if self.script and not self.client and not self.connecting and time.monotonic() >= self.next_connect:
                asyncio.create_task(self.connect_intiface())
            self.intensity = self.target()
            await self.send(self.intensity)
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
                self.announce()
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
            self.announce()

    def device_added(self, device):
        if self.device or not device.has_output(OutputType.VIBRATE):
            return
        self.device, self.sent = device, 0.0
        log.info("using %s", device.name)
        if not self.announce_pending:
            self.notify(f"Funscript device: {device.name}")
        if self.client and self.client.scanning:
            asyncio.create_task(self.client.stop_scanning())

    def device_removed(self, device):
        if self.device and device.index == self.device.index:
            log.info("lost %s", device.name)
            self.device = None
            self.notify(f"Funscript device disconnected: {device.name}")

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
