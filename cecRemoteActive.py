#!/usr/bin/env python3
"""
CEC TV remote -> mouse/keyboard bridge for a Raspberry Pi.

Arrows move the pointer (with acceleration), a triple-press of up/down scrolls,
select clicks, exit is Esc (hold for F5), and media keys map to keyboard keys.

When the on-screen keyboard (Squeekboard) appears, the pointer position is
saved, the pointer jumps to the 'a' key, and the arrows switch to per-key hops.
When the keyboard closes, the pointer goes back to where it was.
"""
import os
import pwd
import re
import subprocess
import sys
import threading
import time
import traceback

from evdev import AbsInfo, UInput, ecodes

# ---------------------------------------------------------------------------
# Screen
# ---------------------------------------------------------------------------
# The virtual mouse uses absolute coordinates so the script always knows where
# the pointer is. Set these to the TV's resolution so 1 unit = 1 pixel; all
# OSK_* positions/steps below are in these units.
SCREEN_W = 1920
SCREEN_H = 1080

# Current pointer position is written here as "x,y" after every move.
POSITION_FILE = "/tmp/cec-pointer"

# ---------------------------------------------------------------------------
# On-screen keyboard (Squeekboard) per-key mode
# ---------------------------------------------------------------------------
# Calibrated with slurp in both Squeekboard layouts:
#   normal (browser):            q=(436,767) a=(499,865) s=(612,865) z=(613,957)
#   terminal (Esc/Tab/Ctrl row): q=(442,810) a=(499,892) s=(613,890) z=(615,972)
# The script can't tell which layout is showing, so row heights sit halfway
# between the two: every key is hit within ~22 px of its centre in either.
OSK_KEY_STEP_X = 113  # distance between neighbouring key centres in a row
OSK_KEY_STEP_Y = 88   # distance between rows (normal 95, terminal 81)

# 'a' key: where the pointer jumps when the keyboard appears.
OSK_KEY_A_POS = (499, 878)

# Letter rows: (row centre y, x of any key centre in that row). Squeekboard's
# rows are staggered, so each row needs its own x anchor; hops snap to the
# nearest key centre of the row they land in.
OSK_ROWS = [
    (788, 439),  # q w e r t y u i o p
    (878, 499),  # a s d f g h j k l
    (964, 614),  # z x c v b n m
]

# Hold an arrow longer than this to glide freely instead of hopping one key.
OSK_HOLD_DELAY = 0.35

# How often to check whether the keyboard is showing.
OSK_POLL_INTERVAL = 0.75

# Put the pointer back where it was when the keyboard closes.
OSK_RESTORE_ON_HIDE = True

OSK_QUERY = ["busctl", "--user", "get-property",
             "sm.puri.OSK0", "/sm/puri/OSK0", "sm.puri.OSK0", "Visible"]
OSK_HIDE = ["busctl", "--user", "call",
            "sm.puri.OSK0", "/sm/puri/OSK0", "sm.puri.OSK0",
            "SetVisible", "b", "false"]

# ---------------------------------------------------------------------------
# Normal pointer movement
# ---------------------------------------------------------------------------
# Relative movement deltas (dx, dy) per direction.
DELTAS = {
    "up": (0, -3),
    "down": (0, 3),
    "left": (-3, 0),
    "right": (3, 0),
}

# Per-key hops used while the on-screen keyboard is showing.
OSK_STEPS = {
    "up": (0, -OSK_KEY_STEP_Y),
    "down": (0, OSK_KEY_STEP_Y),
    "left": (-OSK_KEY_STEP_X, 0),
    "right": (OSK_KEY_STEP_X, 0),
}

# Directions that scroll (on a triple-press) and their wheel sign.
SCROLL_DIRECTION = {
    "up": 1,     # scroll up
    "down": -1,  # scroll down
}
SCROLL_PRESS_COUNT = 3

# CEC key name -> keyboard key to tap.
KEY_MAP = {
    "exit": ecodes.KEY_ESC,
    "Fast": ecodes.KEY_RIGHT,   # cec-client says "Fast forward"; \w+ stops at the space
    "rewind": ecodes.KEY_LEFT,
    "pause": ecodes.KEY_K,
}

# Some kernels/evdev builds lack the hi-res wheel codes; fall back gracefully.
REL_WHEEL_HI_RES = getattr(ecodes, "REL_WHEEL_HI_RES", None)

# Separate virtual devices: mixing pointer motion with keyboard keys on one
# device makes libinput treat it as a pointer and drop the keyboard events.
KEYBOARD_CAPS = {
    # KEY_F5 is emitted on a long-hold of "exit", so it must be declared even
    # though it is not in KEY_MAP.
    ecodes.EV_KEY: list(KEY_MAP.values()) + [ecodes.KEY_F5],
}
MOUSE_REL = [ecodes.REL_WHEEL, ecodes.REL_HWHEEL]
if REL_WHEEL_HI_RES is not None:
    MOUSE_REL.append(REL_WHEEL_HI_RES)
MOUSE_CAPS = {
    ecodes.EV_KEY: [ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE],
    ecodes.EV_REL: MOUSE_REL,
    # Absolute axes + mouse buttons = an "absolute mouse" (like a VM tablet),
    # which libinput/labwc treat as a normal pointer that we can place exactly.
    ecodes.EV_ABS: [
        (ecodes.ABS_X, AbsInfo(value=0, min=0, max=SCREEN_W - 1,
                               fuzz=0, flat=0, resolution=0)),
        (ecodes.ABS_Y, AbsInfo(value=0, min=0, max=SCREEN_H - 1,
                               fuzz=0, flat=0, resolution=0)),
    ],
}

# Mouse acceleration tuning.
SPEED_START = 1.0
SPEED_MAX = 18.0
SPEED_STEP = 0.4
FRAME_INTERVAL = 0.05

# Scroll tuning.
SCROLL_INTERVAL = 0.2

# Press/release must land in separate event frames (with a short hold) or
# libinput collapses them and the tap/click is ignored.
KEY_TAP_HOLD = 0.02

# Max gap between a release and the next same-direction press to count
# towards a multi-press (scroll).
DOUBLE_PRESS_WINDOW = 0.4

# Hold "exit" at least this long to trigger F5 (refresh) instead of Esc.
EXIT_HOLD_SECONDS = 2.5


def tap_key(ui, code):
    """Press and release a single key."""
    ui.write(ecodes.EV_KEY, code, 1)
    ui.syn()
    time.sleep(KEY_TAP_HOLD)
    ui.write(ecodes.EV_KEY, code, 0)
    ui.syn()


class Pointer:
    """
    Absolute-positioned virtual mouse that tracks its own position.

    Thread-safe: the movement thread, the OSK watcher and the main loop may
    all touch it.
    """

    def __init__(self, ui):
        self.ui = ui
        self.lock = threading.Lock()
        self.x = SCREEN_W // 2
        self.y = SCREEN_H // 2

    def _emit(self):
        self.ui.write(ecodes.EV_ABS, ecodes.ABS_X, self.x)
        self.ui.write(ecodes.EV_ABS, ecodes.ABS_Y, self.y)
        self.ui.syn()

    def _set(self, x, y):
        self.x = max(0, min(SCREEN_W - 1, int(x)))
        self.y = max(0, min(SCREEN_H - 1, int(y)))
        self._emit()
        # Publish the position so it can be read from a terminal:
        #   watch -n 0.2 cat /tmp/cec-pointer
        try:
            with open(POSITION_FILE, "w") as f:
                f.write(f"{self.x},{self.y}\n")
        except OSError:
            pass

    def move_to(self, x, y):
        with self.lock:
            self._set(x, y)

    def move_by(self, dx, dy):
        with self.lock:
            self._set(self.x + dx, self.y + dy)

    def position(self):
        with self.lock:
            return (self.x, self.y)

    def scroll(self, step):
        with self.lock:
            if REL_WHEEL_HI_RES is not None:
                self.ui.write(ecodes.EV_REL, REL_WHEEL_HI_RES, step * 120)
            self.ui.write(ecodes.EV_REL, ecodes.REL_WHEEL, step)
            self.ui.syn()

    def click(self, button=ecodes.BTN_LEFT):
        with self.lock:
            tap_key(self.ui, button)


# ---------------------------------------------------------------------------
# On-screen keyboard detection
# ---------------------------------------------------------------------------
def desktop_session():
    """
    Return (username, uid) of the logged-in desktop user, or None.

    Squeekboard lives on the desktop user's session bus, which root can't see
    with a plain `busctl --user`, so we find that user via /run/user/<uid>/bus.
    """
    try:
        entries = sorted(os.listdir("/run/user"))
    except OSError:
        return None
    for name in entries:
        if not name.isdigit() or int(name) < 1000:
            continue
        if os.path.exists(f"/run/user/{name}/bus"):
            uid = int(name)
            try:
                return pwd.getpwuid(uid).pw_name, uid
            except KeyError:
                continue
    return None


def _run_busctl(busctl_cmd):
    """
    Run a `busctl --user ...` command on the desktop user's session bus and
    return its stdout ("" on any failure). When running as root, the command
    is run as the logged-in desktop user so it reaches the right bus.
    """
    if os.geteuid() == 0:
        session = desktop_session()
        if session is None:
            return ""  # nobody logged in to the desktop yet
        user, uid = session
        cmd = ["runuser", "-u", user, "--", "env",
               f"XDG_RUNTIME_DIR=/run/user/{uid}",
               f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
               *busctl_cmd]
    else:
        cmd = busctl_cmd
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=1.0).stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""


def osk_visible():
    """True if Squeekboard is currently on screen."""
    return _run_busctl(OSK_QUERY).strip() == "b true"


def osk_hide():
    """Ask Squeekboard to hide itself."""
    _run_busctl(OSK_HIDE)


class OskWatcher(threading.Thread):
    """
    Polls the keyboard's visibility. On show: save the pointer position, jump
    to the 'a' key and enable per-key mode. On hide: leave per-key mode and
    (optionally) restore the saved position.
    """

    def __init__(self, pointer):
        super().__init__(daemon=True)
        self.pointer = pointer
        self.active = threading.Event()   # set while per-key mode is on
        self.stop_event = threading.Event()
        self.saved_pos = None

    def run(self):
        while not self.stop_event.is_set():
            visible = osk_visible()
            if visible and not self.active.is_set():
                self.saved_pos = self.pointer.position()
                self.pointer.move_to(*OSK_KEY_A_POS)
                self.active.set()
                print(f"OSK shown -> per-key mode (saved pointer {self.saved_pos})")
            elif not visible and self.active.is_set():
                self.active.clear()
                if OSK_RESTORE_ON_HIDE and self.saved_pos is not None:
                    self.pointer.move_to(*self.saved_pos)
                print("OSK hidden -> normal mode")
                self.saved_pos = None
            self.stop_event.wait(OSK_POLL_INTERVAL)

    def stop(self):
        self.stop_event.set()


# ---------------------------------------------------------------------------
# CEC release handling and movement
# ---------------------------------------------------------------------------
def _wait_for_release(process):
    """Block until cec-client reports a key/control release."""
    print("Waiting for release...")
    while True:
        line = process.stdout.readline()
        if not line:
            break  # process died
        line = line.strip()
        if "user control release" in line or "key released" in line:
            print(line)
            break


def _start_release_waiter(process):
    """Wait for release in a background thread; returns (event, thread)."""
    released = threading.Event()

    def waiter():
        _wait_for_release(process)
        released.set()

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    return released, t


def run_until_release(process, frame_fn, interval):
    """
    Run `frame_fn(frame_index)` every `interval` seconds in a background thread
    until cec-client reports a release, then stop and join.
    """
    stop_movement = threading.Event()

    def loop():
        i = 0
        while not stop_movement.is_set():
            frame_fn(i)
            i += 1
            stop_movement.wait(interval)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        _wait_for_release(process)
    finally:
        stop_movement.set()
        t.join()


def _accel_frame(pointer, direction):
    dx, dy = DELTAS[direction]

    def frame(i):
        speed = min(SPEED_START + i * SPEED_STEP, SPEED_MAX)
        pointer.move_by(int(dx * speed), int(dy * speed))

    return frame


def move_mouse(pointer, direction, process):
    """Continuously move the pointer (with acceleration) until release."""
    run_until_release(process, _accel_frame(pointer, direction), FRAME_INTERVAL)


def scroll_mouse(pointer, direction, process):
    """Continuously scroll the wheel until release."""
    step = SCROLL_DIRECTION[direction]
    run_until_release(process, lambda i: pointer.scroll(step), SCROLL_INTERVAL)


def osk_hop_target(pos, direction):
    """
    Where a one-key hop from `pos` should land. Inside the letter rows the
    target snaps to the nearest key centre of that row (so the half-key
    stagger and any drift from gliding are corrected). Outside them it is a
    plain step.
    """
    x, y = pos
    dx, dy = OSK_STEPS[direction]
    tx, ty = x + dx, y + dy

    row_y, anchor_x = min(OSK_ROWS, key=lambda r: abs(r[0] - ty))
    if abs(row_y - ty) > OSK_KEY_STEP_Y / 2:
        return tx, ty  # e.g. the bottom row (space etc.): plain hop

    # Moving between staggered rows leaves x roughly between two keys. Lean
    # like a real keyboard: going up leans left (a -> q), going down leans
    # right (q -> a). A quarter key absorbs small calibration errors.
    lean = OSK_KEY_STEP_X / 4
    bias = {"up": -lean, "down": lean}.get(direction, 0)
    k = round((tx + bias - anchor_x) / OSK_KEY_STEP_X)
    return anchor_x + k * OSK_KEY_STEP_X, row_y


def hop_or_glide(pointer, direction, process):
    """
    Per-key mode: jump one key immediately. If the arrow is still held after
    OSK_HOLD_DELAY, glide with normal acceleration until release.
    """
    pointer.move_to(*osk_hop_target(pointer.position(), direction))

    released, t = _start_release_waiter(process)
    if not released.wait(OSK_HOLD_DELAY):
        frame = _accel_frame(pointer, direction)
        i = 0
        while not released.is_set():
            frame(i)
            i += 1
            released.wait(FRAME_INTERVAL)
    t.join()


def handle_exit(ui_kbd, process, osk_active=False):
    """
    Short press of "exit" -> hide the on-screen keyboard if it is showing,
    otherwise Esc. Holding "exit" for EXIT_HOLD_SECONDS -> F5 (refresh). The
    release that follows a long hold is consumed here so it does not leak back
    into the main loop.
    """
    released, t = _start_release_waiter(process)

    if released.wait(timeout=EXIT_HOLD_SECONDS):
        # Released before the hold threshold.
        if osk_active:
            print("Exit -> hide on-screen keyboard")
            osk_hide()
        else:
            tap_key(ui_kbd, ecodes.KEY_ESC)
    else:
        # Held long enough -> refresh.
        print("Exit held -> F5 (refresh)")
        tap_key(ui_kbd, ecodes.KEY_F5)

    t.join()


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def run_cec_parser():
    """
    Runs cec-client, parses the output, and emits the corresponding input events.
    """
    command = ["cec-client", "-s", "-d", "0"]

    print("Starting CEC key monitor... Press Ctrl+C to exit.")

    ui_kbd = None
    ui_mouse = None
    osk = None
    process = None

    # Matches: "key pressed: up (1) ..." -> group(1) = "up"
    pressed_re = re.compile(r"key pressed:\s+(\w+)")
    # Matches: "key released: up (1) ..." -> group(1) = "up"
    released_re = re.compile(r"key released:\s+(\w+)")

    # Multi-press tracking: direction of the last directional press and the
    # time its hold ended.
    last_dir = None
    last_release_time = 0.0
    press_count = 0

    try:
        ui_kbd = UInput(KEYBOARD_CAPS, name="cec-remote-kbd")
        ui_mouse = UInput(MOUSE_CAPS, name="cec-remote-mouse")
        pointer = Pointer(ui_mouse)

        # Give the compositor a moment to pick up the new devices, then put
        # the pointer at our tracked starting position.
        time.sleep(0.5)
        pointer.move_to(pointer.x, pointer.y)

        osk = OskWatcher(pointer)
        osk.start()

        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        while True:
            line = process.stdout.readline()
            if not line and process.poll() is not None:
                break
            if not line:
                continue

            line = line.strip()

            if "key pressed:" in line:
                # cec-client emits two lines per press; the one containing
                # 'current' is the robust one to act on (avoids double events).
                if "current" not in line:
                    continue
                match = pressed_re.search(line)
                if not match:
                    continue
                key_name = match.group(1)
                print(f"Key pressed - {key_name}")

                if key_name in DELTAS:
                    if osk.active.is_set():
                        # On-screen keyboard is up: hop key by key.
                        hop_or_glide(pointer, key_name, process)
                        press_count = 0
                        last_dir = None
                        continue

                    now = time.monotonic()
                    if (key_name == last_dir
                            and (now - last_release_time) < DOUBLE_PRESS_WINDOW):
                        press_count += 1
                    else:
                        press_count = 1

                    if (press_count >= SCROLL_PRESS_COUNT
                            and key_name in SCROLL_DIRECTION):
                        scroll_mouse(pointer, key_name, process)
                        press_count = 0
                        last_dir = None
                    else:
                        move_mouse(pointer, key_name, process)
                        last_dir = key_name
                        last_release_time = time.monotonic()
                elif key_name == "select":
                    pointer.click(ecodes.BTN_LEFT)
                elif key_name == "exit":
                    handle_exit(ui_kbd, process, osk.active.is_set())
                elif key_name in KEY_MAP:
                    tap_key(ui_kbd, KEY_MAP[key_name])

            elif "key released:" in line:
                match = released_re.search(line)
                if match:
                    print(f"Key released - {match.group(1)}")

            elif "user control release" in line:
                print("Key released")

    except FileNotFoundError:
        print("Error: 'cec-client' executable not found.")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nStopping CEC monitor...")
    except Exception:
        print("An unexpected error occurred:")
        traceback.print_exc()
        sys.exit(1)
    finally:
        if osk is not None:
            osk.stop()
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
        if ui_kbd is not None:
            ui_kbd.close()
        if ui_mouse is not None:
            ui_mouse.close()


if __name__ == "__main__":
    run_cec_parser()
