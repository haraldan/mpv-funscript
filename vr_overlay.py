"""SteamVR overlays for the HereSphere bridge, present only while a script is
loaded:

- a panel with the controls, floating in the room. Point at it with either
  controller: the trigger clicks (held on − or +, it repeats), holding grip
  moves it. It stays where it's let go, also next time, unless that's out of
  reach when a script loads: then it comes back in front of the viewer.
- a panel in front of the viewer for short messages (mpv's OSD, really).

The panel reads the controllers itself, through SteamVR input with its own
bindings: SteamVR's own laser would take all input away from
HereSphere while the panel shows. While a controller points at the panel the
bridge claims the trigger and grip, which keeps them from HereSphere if
SteamVR's "Experimental overlay input overrides" developer setting is on.

Drawn with Pillow and handed to SteamVR as raw pixels, only when something
changes. A new image takes SteamVR a moment, during which the overlay shows
nothing, so the panel is two overlays in the same place: a change is drawn on
the hidden one, which then takes over. Everything here runs on the bridge's
event loop; the OpenVR calls are quick and don't block.
"""

import asyncio
import ctypes
import json
import math
import subprocess
import sys
import time

import openvr
from PIL import Image, ImageDraw, ImageFont

from bridge_core import STATE_DIR, TICK, log

APP_KEY = "mpv-funscript.heresphere"
WIDTH, HEIGHT = 1000, 748
PANEL_WIDTH_M = 0.5
PANEL_HEIGHT_M = PANEL_WIDTH_M * HEIGHT / WIDTH
# The floating panel lets a little of the video through
PANEL_OPACITY = 0.9
# Long enough for SteamVR to take in a new image before it shows (seconds)
PANEL_SWAP_DELAY = 0.1
# Where the panel first appears, relative to the head: ahead and a bit down
PANEL_START = (0.0, -0.2, -0.8)
# Farther than this, or further round from straight ahead than this many
# degrees (behind, that is), and the panel comes back in front of the viewer
# when a script loads
PANEL_REACH_M = 3.0
PANEL_REACH_ANGLE = 120
PANEL_FILE = STATE_DIR / "heresphere-panel.json"
CORNER_RADIUS = 40
CURSOR_SIZE = 64
CURSOR_WIDTH_M = 0.015
LASER_SIZE = (64, 16)
LASER_THICKNESS_M = 0.004
# Holding the trigger on − or + repeats it: first after this long, then this
# often (seconds)
REPEAT_DELAY, REPEAT_EVERY = 0.4, 0.1
# Longest pointer ray that hits the panel
POINTER_REACH_M = 5.0
TOAST_SIZE = (900, 200)
TOAST_WIDTH_M = 0.7
# Where the message panel sits relative to the headset, in meters
TOAST_POSITION = (0.0, -0.2, -1.2)
STEAMVR_RETRY = 5
INPUT_DIR = STATE_DIR / "input"
ACTION_SET = "/actions/funscript"

BACKGROUND = (28, 31, 38, 255)
PANEL = (44, 48, 58, 255)
ACCENT = (232, 120, 60, 255)
TEXT = (235, 236, 240, 255)
DIM = (150, 155, 168, 255)

# Label, bridge command, config key of its step, how its value reads
ROWS = [
    ("Maximum", "max", "intensity_step", lambda s: f"{s['max']:.0%}"),
    ("Minimum", "min", "intensity_step", lambda s: f"{s['min']:.0%}"),
    ("Contrast", "contrast", "contrast_step", lambda s: f"{s['contrast']:.1f}"),
    ("Offset", "offset", "offset_step", lambda s: f"{s['offset_ms']:+d} ms"),
]
ROW_TOP, ROW_STEP, BUTTON_H = 170, 92, 72
MINUS_X, PLUS_X, BUTTON_W = 440, 800, 160
MODE_Y = ROW_TOP + len(ROWS) * ROW_STEP
# Rows of two buttons that each set a setting: label, y, setting, then each
# button's label and value
TOGGLES = [
    ("Mode", MODE_Y, "mode", [("Speed", "speed"), ("Position", "position")]),
    ("Range", MODE_Y + ROW_STEP, "invert", [("Normal", False), ("Inverted", True)]),
]


def font(size):
    try:
        return ImageFont.truetype("segoeui.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


async def steamvr_running():
    """Whether SteamVR's server is up. Checked first because starting an
    overlay app would otherwise launch SteamVR."""
    if sys.platform != "win32":
        return True
    proc = await asyncio.create_subprocess_exec(
        "tasklist", "/FI", "IMAGENAME eq vrserver.exe", "/NH",
        stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    out, _ = await proc.communicate()
    return b"vrserver.exe" in out.lower()


# Poses as 3x4 row lists: a rotation and, in the last column, a translation

def to_rows(matrix):
    return [[matrix.m[i][j] for j in range(4)] for i in range(3)]


def to_matrix(rows):
    matrix = openvr.HmdMatrix34_t()
    for i in range(3):
        for j in range(4):
            matrix.m[i][j] = rows[i][j]
    return matrix


def compose(a, b):
    """The pose b, given relative to the pose a."""
    return [
        [sum(a[i][k] * b[k][j] for k in range(3)) + (a[i][3] if j == 3 else 0) for j in range(4)]
        for i in range(3)
    ]


def inverse(a):
    rotation = [[a[j][i] for j in range(3)] for i in range(3)]
    return [rotation[i] + [-sum(rotation[i][k] * a[k][3] for k in range(3))] for i in range(3)]


def column(a, j):
    return [a[i][j] for i in range(3)]


def dot(u, v):
    return sum(x * y for x, y in zip(u, v))


def cross(u, v):
    return [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]


def normalized(v):
    length = math.sqrt(dot(v, v))
    return [x / length for x in v] if length > 1e-6 else None


def facing(head, offset):
    """A pose offset from the head, upright and facing it."""
    forward = [-head[0][2], 0.0, -head[2][2]]
    length = math.hypot(forward[0], forward[2]) or 1.0
    fx, fz = forward[0] / length, forward[2] / length
    # The panel's z points back at the viewer, its y up
    x, y, z = (-fz, 0.0, fx), (0.0, 1.0, 0.0), (-fx, 0.0, -fz)
    right, up, back = offset[0], offset[1], -offset[2]
    position = [
        head[i][3] + x[i] * right + y[i] * up - z[i] * back for i in range(3)
    ]
    return [[x[i], y[i], z[i], position[i]] for i in range(3)]


def action_manifest():
    """SteamVR input actions and default bindings for the floating panel,
    written next to the state so SteamVR can read them."""
    hands = ("left", "right")
    bindings = {}
    for controller in ("oculus_touch", "knuckles", "vive_controller", "holographic_controller"):
        bindings[controller] = {
            "controller_type": controller,
            "action_manifest_version": 0,
            "name": "Funscript panel",
            "bindings": {
                ACTION_SET: {
                    "poses": [
                        {"output": f"{ACTION_SET}/in/pointer", "path": f"/user/hand/{hand}/pose/tip"} for hand in hands
                    ],
                    "sources": [
                        {
                            "path": f"/user/hand/{hand}/input/{source}",
                            "mode": "button",
                            "inputs": {"click": {"output": f"{ACTION_SET}/in/{action}"}},
                        }
                        for hand in hands
                        for source, action in (("trigger", "click"), ("grip", "grab"))
                    ],
                }
            },
        }
    manifest = {
        "default_bindings": [
            {"controller_type": controller, "binding_url": f"bindings_{controller}.json"} for controller in bindings
        ],
        "actions": [
            {"name": f"{ACTION_SET}/in/pointer", "type": "pose"},
            {"name": f"{ACTION_SET}/in/click", "type": "boolean", "requirement": "optional"},
            {"name": f"{ACTION_SET}/in/grab", "type": "boolean", "requirement": "optional"},
        ],
        "action_sets": [{"name": ACTION_SET, "usage": "single"}],
        "localization": [
            {
                "language_tag": "en_US",
                ACTION_SET: "Funscript panel",
                f"{ACTION_SET}/in/pointer": "Point at the panel",
                f"{ACTION_SET}/in/click": "Press a button",
                f"{ACTION_SET}/in/grab": "Move the panel",
            }
        ],
    }
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    for controller, binding in bindings.items():
        (INPUT_DIR / f"bindings_{controller}.json").write_text(json.dumps(binding, indent=2) + "\n")
    path = INPUT_DIR / "actions.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    return path


class Button:
    def __init__(self, box, label, action):
        self.box, self.label, self.action = box, label, action

    def contains(self, x, y):
        x0, y0, x1, y1 = self.box
        return x0 <= x <= x1 and y0 <= y <= y1


class Overlay:
    def __init__(self, bridge, config):
        self.bridge = bridge
        self.vr = self.system = self.input = None
        self.toast_handle = self.cursor = self.laser = None
        # The panel's two overlays, the one showing, and when they swap, if
        # a change is waiting to show
        self.panels = []
        self.front = 0
        self.swapping = None
        # Whether the overlays should exist, i.e. a script is loaded
        self.active = False
        self.dirty = True
        self.toast_until = 0.0
        self.fonts = {size: font(size) for size in (28, 36, 44, 56)}

        try:
            saved = json.loads(PANEL_FILE.read_text())
        except (OSError, ValueError):
            saved = {}
        self.panel_pose = saved.get("pose")
        self.panel_visible = False
        # Hand (input source) holding the panel, and the panel's pose relative
        # to that hand when it took hold
        self.grabbing = None
        self.grab_offset = None
        # Hand, button and when it next repeats, while the trigger is held on
        # a − or + button
        self.held = None
        # Whether the bridge claims the trigger and grip from HereSphere now,
        # and whether SteamVR lets it
        self.claiming = False
        self.can_claim = True

        self.buttons = []
        for i, (label, command, step, _) in enumerate(ROWS):
            y = ROW_TOP + i * ROW_STEP
            amount = config[step]
            self.buttons.append(Button((MINUS_X, y, MINUS_X + BUTTON_W, y + BUTTON_H), "−", (command, -amount)))
            self.buttons.append(Button((PLUS_X, y, PLUS_X + BUTTON_W, y + BUTTON_H), "+", (command, amount)))
        half = (PLUS_X + BUTTON_W - MINUS_X - 10) // 2
        for _, y, setting, ((left, left_value), (right, right_value)) in TOGGLES:
            self.buttons.append(Button((MINUS_X, y, MINUS_X + half, y + BUTTON_H), left, (setting, left_value)))
            self.buttons.append(
                Button((PLUS_X + BUTTON_W - half, y, PLUS_X + BUTTON_W, y + BUTTON_H), right, (setting, right_value))
            )

    async def run(self):
        """Keep the overlays in step with the bridge. Returns when SteamVR quits."""
        while True:
            if not self.vr:
                if await steamvr_running():
                    self.start()
                if not self.vr:
                    await asyncio.sleep(STEAMVR_RETRY)
                    continue
            if not self.update():
                return
            await asyncio.sleep(TICK)

    def start(self):
        try:
            self.system = openvr.init(openvr.VRApplication_Overlay)
            self.vr = openvr.VROverlay()
            self.toast_handle = self.vr.createOverlay(APP_KEY + ".message", "Funscript message")
            self.vr.setOverlayWidthInMeters(self.toast_handle, TOAST_WIDTH_M)
            transform = openvr.HmdMatrix34_t()
            for i in range(3):
                transform.m[i][i] = 1.0
                transform.m[i][3] = TOAST_POSITION[i]
            self.vr.setOverlayTransformTrackedDeviceRelative(
                self.toast_handle, openvr.k_unTrackedDeviceIndex_Hmd, transform
            )

            self.panels = []
            for i in range(2):
                panel = self.vr.createOverlay(f"{APP_KEY}.panel{i}", "Funscript panel")
                self.vr.setOverlayWidthInMeters(panel, PANEL_WIDTH_M)
                self.vr.setOverlayAlpha(panel, PANEL_OPACITY)
                self.panels.append(panel)
            self.cursor = self.vr.createOverlay(APP_KEY + ".cursor", "Funscript pointer")
            self.vr.setOverlayWidthInMeters(self.cursor, CURSOR_WIDTH_M)
            self.vr.setOverlaySortOrder(self.cursor, 1)
            self.upload(self.cursor, self.draw_cursor())
            self.laser = self.vr.createOverlay(APP_KEY + ".laser", "Funscript laser")
            self.upload(self.laser, self.draw_laser())
        except openvr.error_code.OpenVRError as e:
            log.info("SteamVR not available: %s", e)
            self.stop()
            return
        log.info("connected to SteamVR")
        self.start_input()
        self.panel_visible = False
        self.dirty = True

    def start_input(self):
        """SteamVR input for the panel. Without it the panel still shows the
        settings, but can't change them."""
        try:
            self.input = openvr.VRInput()
            # Must come before the first event poll
            self.input.setActionManifestPath(str(action_manifest()))
            self.action_set = self.input.getActionSetHandle(ACTION_SET)
            self.pointer_action = self.input.getActionHandle(f"{ACTION_SET}/in/pointer")
            self.click_action = self.input.getActionHandle(f"{ACTION_SET}/in/click")
            self.grab_action = self.input.getActionHandle(f"{ACTION_SET}/in/grab")
            self.hands = [self.input.getInputSourceHandle(f"/user/hand/{hand}") for hand in ("left", "right")]
        except (openvr.error_code.OpenVRError, OSError) as e:
            log.warning("no controller input for the floating panel: %s", e)
            self.input = None

    def stop(self):
        if self.system:
            openvr.shutdown()
        self.vr = self.system = self.input = None
        self.toast_handle = self.cursor = self.laser = None
        self.panels = []
        self.grabbing = self.held = self.swapping = None

    def update(self):
        """One tick: events, overlays, pointer, redraws. False once SteamVR quits."""
        event = openvr.VREvent_t()
        while self.system.pollNextEvent(event):
            if event.eventType == openvr.VREvent_Quit:
                log.info("SteamVR quitting")
                self.stop()
                return False

        self.show_panel(self.active)
        if self.input:
            self.pointer_input()
        if self.panel_visible:
            self.redraw_panel()
        if self.toast_until and time.monotonic() >= self.toast_until:
            self.toast_until = 0.0
            self.vr.hideOverlay(self.toast_handle)
        return True

    def click(self, button):
        setting, value = button.action
        if any(setting == toggle for _, _, toggle, _ in TOGGLES):
            # The bridge toggles these, so only a change of value is passed on
            if self.bridge.settings[setting] != value:
                self.bridge.command(setting)
        else:
            self.bridge.command(setting, value)
        self.dirty = True

    def button_at(self, x, y):
        return next((b for b in self.buttons if b.contains(x, y)), None)

    # Placing the panel

    def head_pose(self):
        poses = self.system.getDeviceToAbsoluteTrackingPose(
            openvr.TrackingUniverseStanding, 0, (openvr.TrackedDevicePose_t * 1)()
        )
        return to_rows(poses[0].mDeviceToAbsoluteTracking) if poses[0].bPoseIsValid else None

    def show_panel(self, visible):
        if visible == self.panel_visible:
            return
        if visible:
            self.bring_back()
            if self.panel_pose is None:
                # No head pose yet to put it in front of; next tick
                return
            self.place_panel()
            # Appearing, there's nothing to blink from
            self.dirty, self.swapping = False, None
            self.upload(self.panels[self.front], self.draw_panel())
            self.vr.showOverlay(self.panels[self.front])
        else:
            for panel in self.panels:
                self.vr.hideOverlay(panel)
            self.hide_pointer()
            self.grabbing = self.held = self.swapping = None
        self.panel_visible = visible

    def place_panel(self):
        for panel in self.panels:
            self.vr.setOverlayTransformAbsolute(panel, openvr.TrackingUniverseStanding, to_matrix(self.panel_pose))

    def redraw_panel(self):
        """Show changes without the panel blinking: draw them on the hidden
        overlay, give SteamVR a moment, then show that one and hide the other.
        Changes during a swap wait for the next."""
        if self.swapping:
            if time.monotonic() >= self.swapping:
                old, self.front = self.front, 1 - self.front
                # Back to back, so no frame shows both (doubly opaque, being
                # see-through) or neither
                self.vr.showOverlay(self.panels[self.front])
                self.vr.hideOverlay(self.panels[old])
                self.swapping = None
        elif self.dirty:
            self.dirty = False
            self.upload(self.panels[1 - self.front], self.draw_panel())
            self.swapping = time.monotonic() + PANEL_SWAP_DELAY

    def bring_back(self):
        """Put the panel in front of the viewer if it's not there already."""
        head = self.head_pose()
        if head is None:
            return
        if self.panel_pose is not None:
            to_panel = [self.panel_pose[i][3] - head[i][3] for i in range(3)]
            distance = math.sqrt(dot(to_panel, to_panel))
            forward = [-head[i][2] for i in range(3)]
            angle = math.degrees(math.acos(max(-1.0, min(1.0, dot(to_panel, forward) / (distance or 1)))))
            if distance <= PANEL_REACH_M and angle <= PANEL_REACH_ANGLE:
                return
        self.panel_pose = facing(head, PANEL_START)
        self.save_panel()

    def save_panel(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        PANEL_FILE.write_text(json.dumps({"pose": self.panel_pose}) + "\n")

    def pointer_input(self):
        sets = (openvr.VRActiveActionSet_t * 1)()
        sets[0].ulActionSet = self.action_set
        claim = self.claiming and self.can_claim
        sets[0].nPriority = openvr.k_nActionSetOverlayGlobalPriorityMax if claim else 0
        try:
            self.input.updateActionState(sets)
        except openvr.error_code.OpenVRError as e:
            if not claim:
                log.warning("controller input stopped: %s", e)
                self.input = None
                return
            # Taking input from HereSphere isn't allowed; share it instead
            log.info("can't claim the controllers from HereSphere: %s", e)
            self.can_claim = False
            sets[0].nPriority = 0
            self.input.updateActionState(sets)

        now = time.monotonic()
        nearest = None
        for hand in self.hands:
            pose = self.input.getPoseActionDataRelativeToNow(
                self.pointer_action, openvr.TrackingUniverseStanding, 0, hand
            )
            if not (pose.bActive and pose.pose.bPoseIsValid):
                continue
            controller = to_rows(pose.pose.mDeviceToAbsoluteTracking)
            grab = self.input.getDigitalActionData(self.grab_action, hand)
            click = self.input.getDigitalActionData(self.click_action, hand)

            if self.grabbing == hand:
                if grab.bState:
                    self.panel_pose = compose(controller, self.grab_offset)
                    self.place_panel()
                    continue
                self.grabbing = None
                self.save_panel()

            hit = self.intersect(controller) if self.panel_visible else None
            button = self.button_at(hit[2], hit[3]) if hit else None
            if self.held and self.held[0] == hand and not (click.bState and button is self.held[1]):
                self.held = None
            if not hit:
                continue

            if grab.bState and grab.bChanged and self.grabbing is None:
                self.grabbing = hand
                self.grab_offset = compose(inverse(controller), self.panel_pose)
            elif click.bState and click.bChanged and button:
                self.click(button)
                if button.label in ("−", "+"):
                    self.held = (hand, button, now + REPEAT_DELAY)
            elif self.held and self.held[0] == hand and now >= self.held[2]:
                self.click(button)
                self.held = (hand, button, now + REPEAT_EVERY)
            if nearest is None or hit[0] < nearest[0]:
                nearest = (hit[0], hit[1], column(controller, 3))

        self.claiming = nearest is not None or self.grabbing is not None
        if nearest and self.grabbing is None:
            self.show_pointer(nearest[2], nearest[1])
        else:
            self.hide_pointer()

    def show_pointer(self, start, end):
        """The dot where the controller at start points on the panel, at end,
        and the laser between them."""
        # Just in front of the panel, facing the same way
        normal = column(self.panel_pose, 2)
        cursor = [row[:] for row in self.panel_pose]
        for i in range(3):
            cursor[i][3] = end[i] + normal[i] * 0.003
        self.vr.setOverlayTransformAbsolute(self.cursor, openvr.TrackingUniverseStanding, to_matrix(cursor))
        self.vr.showOverlay(self.cursor)

        # The laser is a strip along the ray, turned towards the viewer
        ray = [e - b for e, b in zip(end, start)]
        length = math.sqrt(dot(ray, ray))
        middle = [(b + e) / 2 for b, e in zip(start, end)]
        head = self.head_pose()
        to_head = [head[i][3] - middle[i] for i in range(3)] if head else normal
        x = normalized(ray)
        z = x and normalized([t - v * dot(to_head, x) for t, v in zip(to_head, x)])
        if not z:
            self.vr.hideOverlay(self.laser)
            return
        y = cross(z, x)
        laser = [[x[i], y[i], z[i], middle[i]] for i in range(3)]
        self.vr.setOverlayWidthInMeters(self.laser, length)
        # Stretching it to the ray's length would thicken it too; this keeps
        # it LASER_THICKNESS_M thick
        self.vr.setOverlayTexelAspect(self.laser, length * LASER_SIZE[1] / (LASER_SIZE[0] * LASER_THICKNESS_M))
        self.vr.setOverlayTransformAbsolute(self.laser, openvr.TrackingUniverseStanding, to_matrix(laser))
        self.vr.showOverlay(self.laser)

    def hide_pointer(self):
        self.vr.hideOverlay(self.cursor)
        self.vr.hideOverlay(self.laser)

    def intersect(self, controller):
        """Where the controller points on the panel: distance, the point, and
        the pixel there. None if it points elsewhere."""
        origin = column(controller, 3)
        direction = [-v for v in column(controller, 2)]
        normal = column(self.panel_pose, 2)
        center = column(self.panel_pose, 3)
        facing_panel = dot(direction, normal)
        if abs(facing_panel) < 1e-6:
            return None
        distance = dot([c - o for c, o in zip(center, origin)], normal) / facing_panel
        if not 0 < distance <= POINTER_REACH_M:
            return None
        point = [o + d * distance for o, d in zip(origin, direction)]
        offset = [p - c for p, c in zip(point, center)]
        local_x, local_y = dot(offset, column(self.panel_pose, 0)), dot(offset, column(self.panel_pose, 1))
        if abs(local_x) > PANEL_WIDTH_M / 2 or abs(local_y) > PANEL_HEIGHT_M / 2:
            return None
        x = (local_x / PANEL_WIDTH_M + 0.5) * WIDTH
        y = (0.5 - local_y / PANEL_HEIGHT_M) * HEIGHT
        return distance, point, x, y

    # Drawing

    def draw_panel(self):
        b, s = self.bridge, self.bridge.settings
        image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        d = ImageDraw.Draw(image)
        d.rounded_rectangle((0, 0, WIDTH - 1, HEIGHT - 1), radius=CORNER_RADIUS, fill=BACKGROUND)
        d.text((40, 30), "Funscript", font=self.fonts[56], fill=TEXT)
        d.text((40, 100), f"{b.script_name}  ·  {b.device_status()}", font=self.fonts[28], fill=DIM)

        for i, (label, _, _, value) in enumerate(ROWS):
            middle = ROW_TOP + i * ROW_STEP + BUTTON_H // 2
            d.text((40, middle), label, font=self.fonts[44], fill=TEXT, anchor="lm")
            d.text(((MINUS_X + BUTTON_W + PLUS_X) // 2, middle), value(s), font=self.fonts[44], fill=TEXT, anchor="mm")
        for label, y, _, _ in TOGGLES:
            d.text((40, y + BUTTON_H // 2), label, font=self.fonts[44], fill=TEXT, anchor="lm")

        toggles = {setting for _, _, setting, _ in TOGGLES}
        for button in self.buttons:
            setting, value = button.action
            selected = setting in toggles and s[setting] == value
            d.rounded_rectangle(button.box, radius=14, fill=ACCENT if selected else PANEL)
            x0, y0, x1, y1 = button.box
            size = 56 if button.label in ("−", "+") else 36
            d.text(((x0 + x1) // 2, (y0 + y1) // 2), button.label, font=self.fonts[size], fill=TEXT, anchor="mm")
        return image

    def draw_cursor(self):
        image = Image.new("RGBA", (CURSOR_SIZE, CURSOR_SIZE), (0, 0, 0, 0))
        d = ImageDraw.Draw(image)
        d.ellipse((2, 2, CURSOR_SIZE - 3, CURSOR_SIZE - 3), fill=(20, 22, 28, 200))
        d.ellipse((14, 14, CURSOR_SIZE - 15, CURSOR_SIZE - 15), fill=TEXT)
        return image

    def draw_laser(self):
        """Brightest along its middle and towards the panel (the right)."""
        width, height = LASER_SIZE
        image = Image.new("RGBA", LASER_SIZE)
        for x in range(width):
            along = 0.35 + 0.65 * x / (width - 1)
            for y in range(height):
                across = 1 - abs(y - (height - 1) / 2) / (height / 2)
                image.putpixel((x, y), (*TEXT[:3], int(255 * along * across)))
        return image

    # Messages

    def toast(self, text, duration=2000):
        if not self.vr:
            return
        image = Image.new("RGBA", TOAST_SIZE, (0, 0, 0, 0))
        d = ImageDraw.Draw(image)
        d.rounded_rectangle((0, 0, *TOAST_SIZE), radius=24, fill=(20, 22, 28, 220))
        d.multiline_text(
            (TOAST_SIZE[0] // 2, TOAST_SIZE[1] // 2), text, font=self.fonts[36], fill=TEXT, anchor="mm", align="center"
        )
        self.upload(self.toast_handle, image)
        self.vr.showOverlay(self.toast_handle)
        self.toast_until = time.monotonic() + duration / 1000

    def upload(self, handle, image):
        data = image.tobytes()
        buffer = (ctypes.c_char * len(data)).from_buffer_copy(data)
        self.vr.setOverlayRaw(handle, buffer, image.width, image.height, 4)


def register(manifest_path, binary, arguments):
    """Have SteamVR start the bridge with itself, from now on."""
    manifest = {
        "source": "builtin",
        "applications": [
            {
                "app_key": APP_KEY,
                "launch_type": "binary",
                "binary_path_windows": binary,
                "arguments": arguments,
                # What SteamVR calls overlay apps it can start with itself;
                # there's no dashboard tab
                "is_dashboard_overlay": True,
                "action_manifest_path": str(action_manifest()),
                "strings": {
                    "en_us": {
                        "name": "Funscript for HereSphere",
                        "description": "Plays HereSphere's funscripts on an Intiface vibrator",
                    }
                },
            }
        ],
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    openvr.init(openvr.VRApplication_Utility)
    try:
        apps = openvr.VRApplications()
        try:
            # So SteamVR rereads it when registering again
            apps.removeApplicationManifest(str(manifest_path))
        except openvr.error_code.OpenVRError:
            pass
        apps.addApplicationManifest(str(manifest_path), False)
        apps.setApplicationAutoLaunch(APP_KEY, True)
    finally:
        openvr.shutdown()


def unregister(manifest_path):
    openvr.init(openvr.VRApplication_Utility)
    try:
        openvr.VRApplications().removeApplicationManifest(str(manifest_path))
    finally:
        openvr.shutdown()
    manifest_path.unlink(missing_ok=True)
