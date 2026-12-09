"""
Host agent for the browser remote desktop.

Runs on the Windows PC you want to control. Captures the screen with `mss`,
streams it to the browser over a WebRTC video track (aiortc), and injects the
mouse/keyboard events the browser sends back over a data channel.

Flow:
  1. Connect to the signaling server, register as "host".
  2. When a viewer joins, build the peer connection: add the screen video track
     and an "input" data channel, create the offer, send it.
  3. Receive the answer, connection negotiates, video flows host -> browser and
     input flows browser -> host.

Config is via environment variables (see the constants below) or just edit them.

  pip install -r requirements.txt
  set SIGNALING_URL=wss://your-server.example.com
  python host.py

Notes:
  * ICE is non-trickle: aiortc gathers all candidates and embeds them in the
    SDP, and the browser does the same, so only offer/answer are exchanged.
  * STUN (Google) is enough for most home networks. If both peers are behind
    symmetric NAT you must supply a TURN server (set TURN_URL/TURN_USER/TURN_PASS).
"""

import asyncio
import ctypes
import logging
import fractions
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

import mss
import numpy as np
import pyautogui
import websockets
from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
    VideoStreamTrack,
)
from aiortc.sdp import candidate_from_sdp
import av
from av import AudioFrame, VideoFrame
try:
    from av.video.reformatter import Interpolation as _Interp
    _FAST_BILINEAR = _Interp.FAST_BILINEAR
except Exception:                      # older PyAV: name string works too
    _FAST_BILINEAR = "FAST_BILINEAR"

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
SIGNALING_URL = os.environ.get("SIGNALING_URL", "ws://localhost:8080")
ROOM = os.environ.get("ROOM", "default")
MONITOR = int(os.environ.get("MONITOR", "1"))   # mss monitor index (1 = primary)
FPS = int(os.environ.get("FPS", "30"))
# Self-hosted tunnel + directory: spawn cloudflared, grab the trycloudflare URL,
# and publish it to the directory server under ROOM so viewers find it by code.
TUNNEL = os.environ.get("TUNNEL", "").strip().lower() in ("1", "true", "yes", "on")   # "1" to enable
LOCAL_PORT = os.environ.get("LOCAL_PORT", "8080")
DIRECTORY_URL = os.environ.get("DIRECTORY_URL", "wss://remote-desktop-signaling.onrender.com")
CLOUDFLARED = os.environ.get("CLOUDFLARED", r"C:\Program Files (x86)\cloudflared\cloudflared.exe")
# Cap the WebRTC send bitrate. Over a bandwidth-limited relay an uncapped
# encoder overruns the link, frames queue, and latency grows unbounded (mouse
# lags ~1s). ~2.5 Mbps keeps it responsive; lower it if the relay is slow.
MAX_BITRATE_KBPS = int(os.environ.get("MAX_BITRATE_KBPS", "2500"))

TURN_URL = os.environ.get("TURN_URL")           # e.g. turn:turn.example.com:3478
TURN_USER = os.environ.get("TURN_USER")
TURN_PASS = os.environ.get("TURN_PASS")

# Make the process DPI-aware so screen capture, cursor position and pyautogui
# all agree on physical pixels (otherwise the drawn cursor and clicks drift on
# displays with scaling above 100%). Must run before reading the screen size.
try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

# pyautogui: no delay between calls, and don't abort when the cursor hits a corner.
pyautogui.PAUSE = 0
pyautogui.FAILSAFE = False

SCREEN_W, SCREEN_H = pyautogui.size()
VIDEO_CLOCK_RATE = 90000

# ----------------------------------------------------------------------------
# Raw relative mouse movement via Win32 SendInput.
# pyautogui.move() clamps at the screen edges, which breaks FPS look-around in
# pointer lock. SendInput with MOUSEEVENTF_MOVE feeds raw relative deltas that
# games read directly, so the camera keeps turning past the edge.
# ----------------------------------------------------------------------------
MOUSEEVENTF_MOVE = 0x0001
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
PUL = ctypes.POINTER(ctypes.c_ulong)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


def send_mouse_move_rel(dx: int, dy: int) -> None:
    extra = ctypes.c_ulong(0)
    mi = _MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, ctypes.pointer(extra))
    inp = _INPUT(0, _INPUTUNION(mi=mi))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))


# Hardware scancodes (Set 1) keyed by browser KeyboardEvent.code. Games that use
# DirectInput / raw input read scancodes, not the virtual keys pyautogui sends —
# so this "game input" path is what makes movement work in HL2, etc.
# Value is (scancode, is_extended).
SCANCODES = {
    "Escape": (0x01, False), "Digit1": (0x02, False), "Digit2": (0x03, False),
    "Digit3": (0x04, False), "Digit4": (0x05, False), "Digit5": (0x06, False),
    "Digit6": (0x07, False), "Digit7": (0x08, False), "Digit8": (0x09, False),
    "Digit9": (0x0A, False), "Digit0": (0x0B, False), "Minus": (0x0C, False),
    "Equal": (0x0D, False), "Backspace": (0x0E, False), "Tab": (0x0F, False),
    "KeyQ": (0x10, False), "KeyW": (0x11, False), "KeyE": (0x12, False),
    "KeyR": (0x13, False), "KeyT": (0x14, False), "KeyY": (0x15, False),
    "KeyU": (0x16, False), "KeyI": (0x17, False), "KeyO": (0x18, False),
    "KeyP": (0x19, False), "BracketLeft": (0x1A, False), "BracketRight": (0x1B, False),
    "Enter": (0x1C, False), "ControlLeft": (0x1D, False), "KeyA": (0x1E, False),
    "KeyS": (0x1F, False), "KeyD": (0x20, False), "KeyF": (0x21, False),
    "KeyG": (0x22, False), "KeyH": (0x23, False), "KeyJ": (0x24, False),
    "KeyK": (0x25, False), "KeyL": (0x26, False), "Semicolon": (0x27, False),
    "Quote": (0x28, False), "Backquote": (0x29, False), "ShiftLeft": (0x2A, False),
    "Backslash": (0x2B, False), "KeyZ": (0x2C, False), "KeyX": (0x2D, False),
    "KeyC": (0x2E, False), "KeyV": (0x2F, False), "KeyB": (0x30, False),
    "KeyN": (0x31, False), "KeyM": (0x32, False), "Comma": (0x33, False),
    "Period": (0x34, False), "Slash": (0x35, False), "ShiftRight": (0x36, False),
    "AltLeft": (0x38, False), "Space": (0x39, False), "CapsLock": (0x3A, False),
    "F1": (0x3B, False), "F2": (0x3C, False), "F3": (0x3D, False), "F4": (0x3E, False),
    "F5": (0x3F, False), "F6": (0x40, False), "F7": (0x41, False), "F8": (0x42, False),
    "F9": (0x43, False), "F10": (0x44, False), "F11": (0x57, False), "F12": (0x58, False),
    # Extended keys (need the extended flag).
    "ControlRight": (0x1D, True), "AltRight": (0x38, True), "MetaLeft": (0x5B, True),
    "MetaRight": (0x5C, True), "ArrowUp": (0x48, True), "ArrowLeft": (0x4B, True),
    "ArrowRight": (0x4D, True), "ArrowDown": (0x50, True), "Home": (0x47, True),
    "End": (0x4F, True), "PageUp": (0x49, True), "PageDown": (0x51, True),
    "Insert": (0x52, True), "Delete": (0x53, True), "NumpadEnter": (0x1C, True),
}


def send_key_scancode(scancode: int, down: bool, extended: bool = False) -> None:
    flags = KEYEVENTF_SCANCODE | (0 if down else KEYEVENTF_KEYUP)
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    extra = ctypes.c_ulong(0)
    ki = _KEYBDINPUT(0, scancode, flags, 0, ctypes.pointer(extra))
    inp = _INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=ki))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))


# One wheel "notch" is WHEEL_DELTA (120). The browser reports ~100 px per notch,
# so scaling by ~1.2 makes a notch in the browser equal a real notch on the host.
def send_mouse_wheel(amount: int) -> None:
    ctypes.windll.user32.mouse_event(0x0800, 0, 0, int(amount), 0)   # MOUSEEVENTF_WHEEL


# ----------------------------------------------------------------------------
# Cursor overlay
# mss captures the framebuffer, which does NOT include the mouse cursor (it's a
# hardware overlay). So we query the real OS cursor position and paint a simple
# arrow onto each frame, otherwise the remote viewer sees no pointer at all.
# ----------------------------------------------------------------------------
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("flags", ctypes.c_uint),
                ("hCursor", ctypes.c_void_p), ("ptScreenPos", _POINT)]


CURSOR_SHOWING = 0x1


def get_cursor():
    """Returns (x, y, showing). 'showing' is False when an app has hidden the
    cursor — e.g. a 3D game grabbing the mouse for look — so we don't paint a
    phantom pointer over the game on the client."""
    ci = _CURSORINFO()
    ci.cbSize = ctypes.sizeof(_CURSORINFO)
    if ctypes.windll.user32.GetCursorInfo(ctypes.byref(ci)):
        return ci.ptScreenPos.x, ci.ptScreenPos.y, bool(ci.flags & CURSOR_SHOWING)
    return 0, 0, True


# A classic arrow shape. 'X' = black outline, '.' = white fill, ' ' = transparent.
# The hotspot (the actual click point) is the top-left tip at (0, 0).
_ARROW = [
    "X          ",
    "XX         ",
    "X.X        ",
    "X..X       ",
    "X...X      ",
    "X....X     ",
    "X.....X    ",
    "X......X   ",
    "X.......X  ",
    "X........X ",
    "X.....XXXXX",
    "X..X..X    ",
    "X.X X..X   ",
    "XX  X..X   ",
    "X    X..X  ",
    "     X..X  ",
    "      XX   ",
]
# Pre-split into black and white pixel offsets for a fast blit.
_CURSOR_BLACK = [(y, x) for y, row in enumerate(_ARROW) for x, c in enumerate(row) if c == "X"]
_CURSOR_WHITE = [(y, x) for y, row in enumerate(_ARROW) for x, c in enumerate(row) if c == "."]


# When True, hide the drawn cursor if the OS reports it hidden (a 3D game
# grabbing the mouse). Default False = always draw, because the "hidden" flag is
# unreliable on some setups. Toggled by the viewer's "Hide cursor in games".
CURSOR_HIDE = False


def draw_cursor(arr, mon_left: int, mon_top: int) -> None:
    cx, cy, showing = get_cursor()
    if CURSOR_HIDE and not showing:       # opt-in: game hid the cursor
        return
    h, w, _ = arr.shape
    # Map the (logical) cursor position onto the captured frame, which may be a
    # different pixel size (dxcam captures physical pixels / DPI scaling).
    rx = int((cx - mon_left) * w / max(1, SCREEN_W))
    ry = int((cy - mon_top) * h / max(1, SCREEN_H))
    if not (0 <= rx < w and 0 <= ry < h):
        return
    for px, val in ((_CURSOR_BLACK, 0), (_CURSOR_WHITE, 255)):
        for dy, dx in px:
            y, x = ry + dy, rx + dx
            if 0 <= y < h and 0 <= x < w:
                arr[y, x, 0] = val
                arr[y, x, 1] = val
                arr[y, x, 2] = val


# ----------------------------------------------------------------------------
# Screen capture
# ----------------------------------------------------------------------------
# CAPTURE = dxcam (DXGI Desktop Duplication — captures fullscreen games /
# hardware-accelerated content that plain BitBlt shows as black) with an mss
# (BitBlt) fallback. Set CAPTURE=mss to force the old method.
CAPTURE = os.environ.get("CAPTURE", "auto").lower()
_thread_local = threading.local()
_dxcam = None
_dxcam_off = (0, 0)
_dxcam_dead = False
_dxcam_last = None          # newest frame; reused while the screen hasn't changed
_dxcam_fails = 0
_cap_lock = threading.Lock()

# Frames are BGRA end to end: that is the GPU's native desktop format, and NVENC
# takes BGRA directly (it converts to YUV on the GPU). The old path converted to
# RGB and then to YUV on the CPU, ~8 ms per 1080p frame.
#
# The array _grab returns is shared and must be treated as READ-ONLY: callers
# copy it (into the encoder's frame, or with .copy()) before drawing the cursor.


def _grab_dxcam(monitor_index: int):
    global _dxcam, _dxcam_off, _dxcam_last
    if _dxcam is None:
        import dxcam
        # Direct grabs (no dxcam background thread): we get the newest desktop
        # frame at the moment we encode instead of one up to a frame old.
        _dxcam = dxcam.create(output_idx=max(0, monitor_index - 1), output_color="BGRA")
        try:
            with mss.mss() as s:                       # one-time: monitor offset for cursor
                m = s.monitors[monitor_index]
                _dxcam_off = (m["left"], m["top"])
        except Exception:
            _dxcam_off = (0, 0)
        print("capture: dxcam (DXGI, BGRA direct) — captures fullscreen games too")
    frame = _dxcam.grab()                 # None = nothing changed since last grab
    if frame is not None:
        _dxcam_last = frame
    elif _dxcam_last is None:
        for _ in range(100):              # very first frame: wait for one (<= 1 s)
            time.sleep(0.01)
            frame = _dxcam.grab()
            if frame is not None:
                _dxcam_last = frame
                break
        else:
            raise RuntimeError("dxcam returned no frame")
    return _dxcam_last, _dxcam_off[0], _dxcam_off[1]


def _grab_mss(monitor_index: int):
    # mss is not thread-safe across threads, so keep one instance per worker thread.
    if not hasattr(_thread_local, "sct"):
        _thread_local.sct = mss.mss()
    try:
        sct = _thread_local.sct
        mon = sct.monitors[monitor_index]
        shot = sct.grab(mon)
    except Exception:
        # A game switching display mode / resolution can invalidate the capture
        # handle. Re-create mss and retry once so one bad grab doesn't kill it.
        _thread_local.sct = mss.mss()
        sct = _thread_local.sct
        mon = sct.monitors[monitor_index]
        shot = sct.grab(mon)
    # shot.raw is already BGRA - no colour conversion.
    arr = np.frombuffer(shot.raw, dtype=np.uint8).reshape(shot.height, shot.width, 4)
    return arr, mon["left"], mon["top"]


_last_said = {}


def say_every(key: str, seconds: float, text: str) -> None:
    """Print a message at most once per `seconds` (instead of 60x a second)."""
    now = time.time()
    if now - _last_said.get(key, 0) >= seconds:
        _last_said[key] = now
        print(text)


EXCLUSIVE_HINT = ("screen capture paused: a fullscreen app has exclusive access to the "
                  "display. Set the game to Borderless / Windowed-fullscreen to stream "
                  "it. (Showing the last frame meanwhile; resumes by itself.)")


class _DxcamLogFilter(logging.Handler):
    """dxcam logs a warning on EVERY frame while a game holds exclusive
    fullscreen (or during a mode switch). Replace that flood with one clear
    line every 15 s."""
    def emit(self, record):
        msg = record.getMessage()
        if "access loss" in msg or "Output change" in msg or "transition" in msg:
            say_every("exclusive", 15, EXCLUSIVE_HINT)
        elif record.levelno >= logging.ERROR:
            say_every("dxcam:" + msg[:40], 15, "capture: " + msg)


_dxlog = logging.getLogger("dxcam")
_dxlog.addHandler(_DxcamLogFilter())
_dxlog.propagate = False
_dxlog.setLevel(logging.WARNING)

_dxcam_ever_ok = False
_dxcam_retry_at = 0.0
_cap_last = None             # last good capture: held while capture is blocked


def _grab(monitor_index: int):
    """Return (bgra_array, mon_left, mon_top). The array is read-only/shared.
    If DXGI capture breaks (exclusive fullscreen game, display mode switch) we
    keep showing the last frame and retry quietly - we don't fall back to mss
    for good, which would stay slow (and black for games) after the game ends."""
    global _dxcam_dead, _dxcam, _dxcam_fails, _dxcam_ever_ok, _dxcam_retry_at, _cap_last
    with _cap_lock:
        if CAPTURE != "mss" and not _dxcam_dead:
            if time.time() >= _dxcam_retry_at:
                try:
                    r = _grab_dxcam(monitor_index)
                    if _dxcam_fails:
                        print("screen capture is back")
                    _dxcam_fails = 0
                    _dxcam_ever_ok = True
                    _cap_last = r
                    return r
                except Exception as e:
                    _dxcam_fails += 1
                    try:
                        _dxcam.release()
                    except Exception:
                        pass
                    _dxcam = None
                    _dxcam_retry_at = time.time() + min(2.0, 0.25 * _dxcam_fails)
                    if not _dxcam_ever_ok and _dxcam_fails >= 3:
                        print(f"DXGI capture doesn't work here ({e}); using mss (slower)")
                        _dxcam_dead = True
                    else:
                        say_every("exclusive", 15, f"{EXCLUSIVE_HINT}  [{e}]")
            if _cap_last is not None and not _dxcam_dead:
                return _cap_last
        return _grab_mss(monitor_index)


def bgra_frame(arr):
    """Copy a BGRA array straight into a new VideoFrame (one memcpy, ~1.8 ms
    at 1080p vs ~4.5 ms for from_ndarray). Returns (frame, writable_view)."""
    h, w = arr.shape[0], arr.shape[1]
    f = VideoFrame(w, h, "bgra")
    pl = f.planes[0]
    view = np.frombuffer(pl, np.uint8).reshape(h, pl.line_size)[:, :w * 4].reshape(h, w, 4)
    np.copyto(view, arr[:, :, :4])
    return f, view


class ScreenTrack(VideoStreamTrack):
    """A WebRTC video track that yields frames grabbed from the screen.

    fps, scale and show_cursor are public and can be changed live (the viewer
    sends a {"type": "config", ...} message over the data channel)."""

    def __init__(self, monitor_index: int = 1, fps: int = 30):
        super().__init__()
        self._monitor = monitor_index
        self.fps = fps
        self.scale = 1.0          # 0.25 .. 1.0 — downscale for less bandwidth
        self.show_cursor = True
        self._start = None
        self._timestamp = 0
        self._last_arr = None     # last good frame, reused if a grab fails
        # One dedicated capture thread so a single mss instance is reused and
        # screen grabs never block the asyncio event loop.
        self._executor = ThreadPoolExecutor(max_workers=1)

    def stop(self):
        # Called by aiortc when the peer connection closes — shut the capture
        # thread down so reconnects don't leak threads/mss instances.
        super().stop()
        if self._executor:
            self._executor.shutdown(wait=False)
            self._executor = None

    async def recv(self) -> VideoFrame:
        loop = asyncio.get_event_loop()
        fps = max(1, min(60, int(self.fps)))

        # Pace frames to the target FPS.
        if self._start is None:
            self._start = time.perf_counter()
            self._timestamp = 0
        else:
            self._timestamp += int(VIDEO_CLOCK_RATE / fps)
        target = self._start + self._timestamp / VIDEO_CLOCK_RATE

        try:
            arr, mon_left, mon_top = await loop.run_in_executor(self._executor, grab_at, target, self._monitor)
            arr = arr.copy()
            if self.show_cursor:
                draw_cursor(arr, mon_left, mon_top)
            self._last_arr = arr
        except Exception as e:
            # Never let a capture error kill the track (which freezes the stream
            # and drops the connection). Reuse the last good frame, or black.
            print("capture error (reusing last frame):", e)
            arr = self._last_arr
            if arr is None:
                arr = np.zeros((SCREEN_H, SCREEN_W, 4), dtype=np.uint8)

        frame = VideoFrame.from_ndarray(arr, format="bgra")
        if self.scale < 0.999:
            h, w, _ = arr.shape
            nw = max(2, int(w * self.scale)) & ~1   # even dims for YUV420
            nh = max(2, int(h * self.scale)) & ~1
            frame = frame.reformat(width=nw, height=nh)

        frame.pts = self._timestamp
        frame.time_base = fractions.Fraction(1, VIDEO_CLOCK_RATE)
        return frame


# ----------------------------------------------------------------------------
# Input injection
# ----------------------------------------------------------------------------
BUTTONS = {0: "left", 1: "middle", 2: "right"}

# Map browser KeyboardEvent.code (physical key, layout independent — good for WASD)
# to pyautogui key names.
KEY_MAP = {
    "Space": "space", "Enter": "enter", "Escape": "esc", "Tab": "tab",
    "Backspace": "backspace", "Delete": "delete", "Insert": "insert",
    "Home": "home", "End": "end", "PageUp": "pageup", "PageDown": "pagedown",
    "ArrowLeft": "left", "ArrowRight": "right", "ArrowUp": "up", "ArrowDown": "down",
    "ShiftLeft": "shiftleft", "ShiftRight": "shiftright",
    "ControlLeft": "ctrlleft", "ControlRight": "ctrlright",
    "AltLeft": "altleft", "AltRight": "altright",
    "MetaLeft": "winleft", "MetaRight": "winright",
    "CapsLock": "capslock", "NumLock": "numlock",
    "Minus": "-", "Equal": "=", "BracketLeft": "[", "BracketRight": "]",
    "Semicolon": ";", "Quote": "'", "Backquote": "`", "Comma": ",",
    "Period": ".", "Slash": "/", "Backslash": "\\",
}
for _i in range(1, 13):
    KEY_MAP[f"F{_i}"] = f"f{_i}"


def code_to_key(code: str, key: str):
    if code in KEY_MAP:
        return KEY_MAP[code]
    if code.startswith("Key") and len(code) == 4:        # KeyA -> 'a'
        return code[3].lower()
    if code.startswith("Digit") and len(code) == 6:      # Digit1 -> '1'
        return code[5]
    if code.startswith("Numpad") and code[6:].isdigit(): # Numpad1 -> '1'
        return code[6:]
    # Fallback: a single printable character from event.key.
    if key and len(key) == 1:
        return key.lower()
    return None


# When True, keyboard input is sent as hardware scancodes (works in games that
# ignore pyautogui's virtual keys). Toggled by the viewer's "Game input" setting.
GAME_INPUT = False


def _send_key(code: str, key: str, down: bool, force_scancode: bool = False) -> None:
    if (GAME_INPUT or force_scancode) and code in SCANCODES:
        sc, ext = SCANCODES[code]
        send_key_scancode(sc, down, ext)
        return
    k = code_to_key(code, key)
    if k:
        (pyautogui.keyDown if down else pyautogui.keyUp)(k, _pause=False)


def handle_input(msg: dict) -> None:
    t = msg.get("type")
    try:
        if t == "mousemoverel":
            send_mouse_move_rel(int(msg["dx"]), int(msg["dy"]))
        elif t == "mousemove":
            # Normalised (0..1) absolute position -> logical screen coords.
            x = max(0, min(SCREEN_W - 1, int(msg["x"] * SCREEN_W)))
            y = max(0, min(SCREEN_H - 1, int(msg["y"] * SCREEN_H)))
            pyautogui.moveTo(x, y, _pause=False)
        elif t == "mousedown":
            pyautogui.mouseDown(button=BUTTONS.get(msg.get("button", 0), "left"), _pause=False)
        elif t == "mouseup":
            pyautogui.mouseUp(button=BUTTONS.get(msg.get("button", 0), "left"), _pause=False)
        elif t == "wheel":
            # Browser deltaY is positive when scrolling down; wheel is positive up.
            send_mouse_wheel(-int(round(msg["dy"] * 1.2)))
        elif t == "keydown":
            _send_key(msg.get("code", ""), msg.get("key", ""), True, msg.get("sc", False))
        elif t == "keyup":
            _send_key(msg.get("code", ""), msg.get("key", ""), False, msg.get("sc", False))
    except Exception as e:
        print("input error:", e)


# ----------------------------------------------------------------------------
# WebRTC + signaling
# ----------------------------------------------------------------------------
def build_ice_servers():
    servers = [RTCIceServer(urls=["stun:stun.l.google.com:19302"])]
    if TURN_URL:
        # User-supplied TURN overrides the default.
        servers.append(RTCIceServer(urls=[TURN_URL], username=TURN_USER, credential=TURN_PASS))
    else:
        # Metered TURN relay so the host allocates a relay candidate the viewer
        # can reach. Use plain UDP only — the host is on an unfiltered network, and
        # aioice's TURN channel-binding is most reliable over UDP (the TCP/TLS
        # transports were throwing 401s on channel-bind and breaking the relay).
        servers.append(RTCIceServer(
            urls=["turn:global.relay.metered.ca:80"],
            username="36292581ea281c3ca146486f",
            credential="VOadz1IOJqzHUZRa",
        ))
    return servers


def cap_video_bitrate(sdp: str, kbps: int) -> str:
    """Add a bandwidth line to the video section. aiortc honours the bandwidth in
    the remote description as its encoder cap, which stops the send queue from
    growing (the cause of latency creeping up over a slow relay)."""
    out, in_video = [], False
    for line in sdp.replace("\r\n", "\n").split("\n"):
        if line.startswith("m="):
            in_video = line.startswith("m=video")
        out.append(line)
        if in_video and line.startswith("c="):
            out.append(f"b=AS:{kbps}")
            in_video = False
    return "\r\n".join(out)


def h264_codec_string(annexb: bytes) -> str:
    """Extract the WebCodecs codec string (avc1.PPCCLL) from the SPS in an
    Annex-B H.264 keyframe, so the browser's decoder can be configured."""
    i, n = 0, len(annexb)
    while i < n - 5:
        if annexb[i] == 0 and annexb[i + 1] == 0 and annexb[i + 2] == 1:
            if (annexb[i + 3] & 0x1F) == 7:                 # SPS NAL
                p, c, l = annexb[i + 4], annexb[i + 5], annexb[i + 6]
                return "avc1.%02X%02X%02X" % (p, c, l)
            i += 3
        else:
            i += 1
    return "avc1.42E01F"


def host_upload_mbps():
    """Measure this PC's internet upload speed against Cloudflare's speed-test
    server. Uploads progressively bigger chunks (time-boxed to ~6s) and reports
    the rate of the largest one, so slow and fast connections both finish quickly."""
    import urllib.request
    best, size, start = None, 500_000, time.time()
    while time.time() - start < 6 and size <= 32_000_000:
        data = os.urandom(size)
        req = urllib.request.Request("https://speed.cloudflare.com/__up", data=data, method="POST",
                                     # Cloudflare 403s Python's default "Python-urllib" agent.
                                     headers={"Content-Type": "application/octet-stream",
                                              "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) remote-desktop-speedtest"})
        t = time.time()
        try:
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:
            print("upload test failed:", e)
            break
        dt = time.time() - t
        best = size * 8 / dt / 1e6
        if dt > 1.5:
            break
        size *= 4
    return best


# Max unacknowledged video frames in flight (~100ms at 60fps).
ACK_WINDOW = int(os.environ.get("ACK_WINDOW", "6"))
# Upper limit for the H.264 bitrate (bits/s). Raise it on fast connections for
# sharper fast motion, lower it on slow ones.
MAX_BITRATE = int(float(os.environ.get("MAX_BITRATE_MBPS", "12")) * 1_000_000)
# NVENC constant-quality level: lower = sharper but more data (18-30).
NVENC_CQ = int(os.environ.get("NVENC_CQ", "23"))

# All video work (capture -> cursor -> encode) runs on this one thread, so the
# asyncio loop stays free to handle mouse/keyboard input the instant it arrives,
# and the encoder is only ever touched from a single thread.
_video_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video")


def make_nvenc(w: int, h: int, fps: int, bitrate: int, cq: int = NVENC_CQ,
               pix_fmt: str = "bgra"):
    """Create a low-latency H.264 NVENC encoder for the given size/fps/bitrate.
    pix_fmt "bgra" at full size (the GPU converts), "nv12" when scaled (we
    scale + convert in one fast CPU pass, ~3.6 ms vs ~13 ms for a BGRA scale)."""
    enc = av.codec.CodecContext.create("h264_nvenc", "w")
    enc.width, enc.height = w, h
    enc.pix_fmt = pix_fmt
    enc.framerate = fractions.Fraction(fps, 1)
    enc.time_base = fractions.Fraction(1, fps)
    enc.bit_rate = bitrate
    # WebSocket is reliable (TCP), so we don't need periodic keyframes — they're
    # big and cause recurring latency spikes. Use a huge GOP (only 1 keyframe at
    # start) and request more on-demand if the decoder ever needs to resync.
    enc.gop_size = 100000
    # Constant-quality VBR capped at `bitrate`: a still screen costs ~0.04 Mbps
    # instead of the full bitrate (CBR pads with filler - the old setup sent a
    # constant 12 Mbps even when nothing moved, clogging slow networks).
    # Small VBV buffer (~2 frames): no single huge frame can stall the pipe.
    # no-scenecut: never insert surprise keyframes (they're 20-50x bigger).
    enc.options = {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0",
                   "rc": "vbr", "cq": str(cq), "maxrate": str(bitrate),
                   "bufsize": str(int(bitrate / fps * 2)), "no-scenecut": "1"}
    enc.open()      # open now so a failure shows up here, not mid-encode
    return enc


def make_x264(w: int, h: int, fps: int, bitrate: int):
    """CPU H.264 fallback (libx264) for when NVENC can't start - e.g. a game or
    heavy modpack has filled the GPU's memory, or another app holds all NVENC
    sessions. Same H.264 output, so the viewer doesn't notice. ~10 ms/frame at
    1080p; takes yuv420p (converted on the CPU)."""
    enc = av.codec.CodecContext.create("libx264", "w")
    enc.width, enc.height = w, h
    enc.pix_fmt = "yuv420p"
    enc.framerate = fractions.Fraction(fps, 1)
    enc.time_base = fractions.Fraction(1, fps)
    enc.bit_rate = bitrate
    enc.gop_size = 100000
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "crf": "26",
                   "maxrate": str(bitrate), "bufsize": str(int(bitrate / fps * 2)),
                   "sc_threshold": "0", "threads": "8"}
    enc.open()
    return enc


# While on the CPU fallback, try the GPU encoder again this often (seconds).
NVENC_RETRY_S = 15
_nvenc_selfcheck_done = False


def nvenc_stuck_in_this_process() -> bool:
    """NVENC can break inside a long-running process (e.g. after a game filled
    the GPU's memory) and never recover, even though the GPU is fine again.
    Check by opening NVENC in a brand-new Python process: if THAT works while
    ours keeps failing, this process is the problem."""
    import subprocess, sys
    code = ("import av,fractions;e=av.codec.CodecContext.create('h264_nvenc','w');"
            "e.width,e.height,e.pix_fmt=1280,720,'bgra';e.time_base=fractions.Fraction(1,30);"
            "e.framerate=fractions.Fraction(30,1);e.open()")
    try:
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
        return r.returncode == 0
    except Exception:
        return False


def restart_host() -> None:
    """Relaunch everything via restart.bat (new tunnel, republished room code)."""
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    subprocess.Popen(["cmd", "/c", "start", "", "restart.bat"], cwd=here,
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def _cap_bits(mbps) -> int:
    """Viewer's max-bitrate setting (Mbps, 0 = no cap) -> bits/s; env default."""
    if mbps is None:
        return MAX_BITRATE
    return max(0, int(float(mbps) * 1_000_000))


def sleep_until(deadline: float) -> None:
    """Precise wait for worker threads. (On Windows, an asyncio.sleep right after
    a thread hand-off snaps to the 15.6 ms system tick - frames went out at
    uneven 16/31 ms gaps. time.sleep uses a high-resolution timer instead.)"""
    d = deadline - time.perf_counter()
    if d > 0:
        time.sleep(d)


def grab_at(deadline: float, monitor_index: int):
    sleep_until(deadline)
    return _grab(monitor_index)


def nvenc_step(vs: dict, fps: int, scale: float, cursor: bool, deadline: float = 0.0,
               cap: int = MAX_BITRATE, cq: int = NVENC_CQ):
    """Wait for the frame's deadline, then capture + encode one frame (capturing
    at the last moment = freshest picture). Runs on _video_thread only.
    Returns (codec_info_or_None, [tagged packet bytes])."""
    sleep_until(deadline)
    arr, ml, mt = _grab(MONITOR)
    cap_h, cap_w = arr.shape[0], arr.shape[1]
    vs["cap_wh"] = (cap_w, cap_h)
    # Size the encoder from the ACTUAL captured frame (handles DPI scaling and
    # games that switch resolution - the client canvas then matches).
    w = max(2, int(cap_w * scale)) & ~1
    h = max(2, int(cap_h * scale)) & ~1
    if vs.get("sw") and time.time() >= vs.get("sw_retry", 0):
        vs["cur"] = None                     # time to try NVENC again
    if (w, h, fps, cap, cq) != vs["cur"]:
        if vs["enc"] is not None:
            try:
                for _p in vs["enc"].encode(None):
                    pass
            except Exception:
                pass
        # ~0.1 bit/pixel/frame is a reasonable H.264 target.
        # cap == 0 means "no cap": quality decides alone (bursts can be huge).
        bitrate = 300_000_000 if cap <= 0 else max(800_000, cap)
        vs["enc"] = None
        try:
            vs["enc"] = make_nvenc(w, h, fps, bitrate, cq,
                                   "bgra" if (w, h) == (cap_w, cap_h) else "nv12")
            if vs.get("sw"):
                print("NVENC is available again - back on the GPU encoder")
            vs["sw"] = False
            vs["nv_fails"] = 0
            print(f"NVENC: {w}x{h}@{fps} {bitrate // 1000}kbps cq{cq}")
        except Exception as e:
            global _nvenc_selfcheck_done
            vs["nv_fails"] = vs.get("nv_fails", 0) + 1
            if vs["nv_fails"] >= 3 and not _nvenc_selfcheck_done:
                _nvenc_selfcheck_done = True
                if nvenc_stuck_in_this_process():
                    print("NVENC works in a fresh process but not in this one - "
                          "restarting the host to recover GPU encoding ...")
                    restart_host()
            if not vs.get("sw"):
                print(f"NVENC unavailable ({e}) - the GPU is probably out of "
                      f"memory or encoder sessions (big game/modpack, OBS, "
                      f"ShadowPlay). Using CPU encoding; retrying GPU every {NVENC_RETRY_S}s.")
            sw_rate = min(bitrate, 20_000_000)
            vs["enc"] = make_x264(w, h, fps, sw_rate)
            vs["sw"] = True
            vs["sw_retry"] = time.time() + NVENC_RETRY_S
            say_every("x264", 60, f"x264 (CPU): {w}x{h}@{fps} {sw_rate // 1000}kbps")
        vs["cur"] = (w, h, fps, cap, cq)
        vs["need_info"] = True
    frame, view = bgra_frame(arr)
    if cursor:
        draw_cursor(view, ml, mt)
    if vs.get("sw"):
        frame = frame.reformat(width=w, height=h, format="yuv420p")
    elif (w, h) != (cap_w, cap_h):
        frame = frame.reformat(width=w, height=h, format="nv12",
                               interpolation=_FAST_BILINEAR)
    frame.pts = vs["pts"]
    frame.time_base = fractions.Fraction(1, fps)
    vs["pts"] += 1
    info, out = None, []
    for pkt in vs["enc"].encode(frame):
        data = bytes(pkt)
        if vs["need_info"] and pkt.is_keyframe:
            info = {"type": "codec-info", "w": w, "h": h, "codec": h264_codec_string(data)}
            vs["need_info"] = False
        out.append((b"\x01" if pkt.is_keyframe else b"\x00") + data)
    return info, out


# ----------------------------------------------------------------------------
# Auto-tuning for GPU mode
# ----------------------------------------------------------------------------
# The viewer acks every video frame, so the host knows, per frame, how long it
# took to arrive (round trip). The lowest recent round trip is the bare network
# delay; anything above it is queueing = the connection is full. From that and
# the measured delivered rate we keep an estimate of the link speed (est) and
# pick bitrate cap / frame rate / resolution for the chosen profile.
#
# Changing bitrate, fps or resolution needs a new encoder, which starts with a
# keyframe (5-10x a normal frame = a small hitch). So those changes are made
# rarely and only after a trend holds. Instant, hitch-free relief comes from the
# in-flight window instead: when the link backs up we skip capturing frames
# until it drains, which caps latency without any keyframe.

# (cq = constant-quality level, lower = sharper; ladder = (scale, fps) from best
# to most reduced; headroom = share of the estimated link speed we use)
PROFILES = {
    # Always 100% resolution at the sharpest setting. The encoder stays the
    # same; the frame rate is paced to what the link carries (24..max), which
    # changes smoothly and never needs a new encoder / keyframe.
    "quality":     {"cq": 19, "headroom": 0.90, "ladder": [(1.0, 60)], "min_fps": 24,
                    "budget_fps": 40},
    # Middle ground.
    "balanced":    {"cq": 22, "headroom": 0.85,
                    "ladder": [(1.0, 60), (0.83, 60), (0.83, 45), (0.67, 45), (0.67, 30), (0.5, 30)]},
    # Holds 60 fps; gives up sharpness and resolution first.
    "performance": {"cq": 25, "headroom": 0.80,
                    "ladder": [(1.0, 60), (0.83, 60), (0.67, 60), (0.5, 60), (0.5, 45), (0.5, 30)]},
}
REF_BPS = 12_000_000          # ~what 1080p60 fast motion needs to look good at cq 22
LEVEL_SLACK = 0.5             # a level is fine at half its full need (VBR degrades gently)
AUTO_MIN_BPS = 1_000_000
NO_CAP_BPS = 100_000_000      # ceiling when the viewer chose "No cap"


def level_need(scale: float, fps: int, cq: int, area: float) -> float:
    """Rough bits/s a (scale, fps, cq) level wants for fast motion."""
    return REF_BPS * area * scale * scale * (fps / 60) ** 0.75 * 1.12 ** (22 - cq)


class AutoTuner:
    def __init__(self):
        self.profile = "balanced"
        self.maxfps = 60
        self.ceiling = NO_CAP_BPS
        self.est = 10_000_000             # estimated usable link speed (bits/s)
        self.sent = {}                    # frame n -> (send time, bytes)
        self.last_acked = 0
        self.top_sent = 0
        self.rtts = []                    # (time, rtt, frame bits)
        self.acked_log = []               # (time, bytes)
        self.sent_log = []                # (time, bytes)
        self.min_rtt = None
        self.qd = 0.0                     # queueing delay (s)
        self.delivered = 0.0              # bits/s acked over the last second
        self.sent_rate = 0.0
        self.blocked = 0.0
        self.cong_t = 0.0
        self.clear_t = 0.0
        self.last_tick = None
        self.last_decrease = -1e9
        self.last_probe = -1e9
        self.last_change = -1e9
        self.knee = None                  # link speed seen the last time it backed up
        self.knee_t = -1e9
        self.can_pad = False              # viewer understands padding (tag 6)
        self.probe_until = None           # probing with padding until this time
        self.probe_rate = 0.0
        self.probe_bad = False
        self.grace_until = -1e9           # ignore the queue a probe left behind
        self.q_fps = 60.0                 # Quality profile: paced frame rate
        self.level = 0
        self.applied = None               # (scale, fps, cap, cq)

    # -- settings from the viewer -------------------------------------------
    def configure(self, profile, maxfps, ceiling, hint_mbps=None):
        profile = profile if profile in PROFILES or profile == "manual" else "balanced"
        if profile != self.profile:
            self.profile = profile
            self.level = 0
            self.applied = None           # re-decide right away
        self.maxfps = max(10, min(60, int(maxfps or 60)))
        self.ceiling = NO_CAP_BPS if ceiling <= 0 else max(AUTO_MIN_BPS, ceiling)
        if hint_mbps:
            try:
                self.est = float(hint_mbps) * 1_000_000
            except (TypeError, ValueError):
                pass
        self.est = max(AUTO_MIN_BPS, min(self.est, self.ceiling))

    # -- measurements ---------------------------------------------------------
    def on_send(self, n, size, t):
        self.sent[n] = (t, size)
        self.top_sent = n
        self.sent_log.append((t, size))

    def on_ack(self, n, t):
        n = min(int(n), self.top_sent)
        if n <= self.last_acked:
            return
        for k in range(self.last_acked + 1, n + 1):
            st = self.sent.pop(k, None)
            if st is None:
                continue
            self.acked_log.append((t, st[1]))
            if k == n:
                self.rtts.append((t, t - st[0], st[1] * 8))
        self.last_acked = n

    def on_blocked(self, dt):
        self.blocked += dt

    def _grow(self, t, factor):
        """Try a higher link estimate. With padding: send est*factor worth of
        data for ~1 s (video + throwaway bytes) and only accept it if nothing
        queues up - the real video bitrate doesn't change while testing, so
        probing never costs a keyframe. Without padding: just raise est."""
        target = min(self.ceiling, self.est * factor)
        if self.can_pad:
            if t < self.grace_until:
                return                    # don't probe while a keyframe drains
            self.probe_until, self.probe_rate, self.probe_bad = t + 1.0, target, False
        else:
            self.est = target
        self.last_probe = t

    def _wants_more(self, cap_now):
        """Would more bandwidth be used? Quality: when fps is held below max.
        Others: when the video is pressing against its bitrate cap."""
        if self.profile == "quality":
            return self.q_fps < self.maxfps - 0.5
        return bool(cap_now) and self.sent_rate >= 0.7 * cap_now

    def bits_per_frame(self):
        n = len(self.sent_log)
        return self.sent_rate / n if n else 0.0

    def _after_change(self, t):
        """A new encoder starts with a keyframe (5-10x a normal frame). On a
        slow link it briefly queues up - that's expected, not congestion, so
        don't react to it (otherwise each change would trigger another cut)."""
        cap = self.applied[2] if self.applied else self.est
        burst_s = 200_000 * 8 / max(AUTO_MIN_BPS, min(cap, self.est))   # ~200 KB keyframe
        self.grace_until = max(self.grace_until, t + min(3.0, 0.6 + burst_s))
        self.cong_t = 0.0

    def pad_bytes(self, t, video_bytes, fps):
        """Padding to send after a frame while a probe is running."""
        if self.probe_until is None or t > self.probe_until:
            return 0
        extra = self.probe_rate / max(1, fps) / 8 - video_bytes
        return int(max(0, min(extra, 512_000)))

    def window(self, fps):
        """Max frames in flight: the bare network delay plus ~60 ms of queue."""
        rtt = self.min_rtt if self.min_rtt is not None else 0.05
        return max(3, min(40, int((rtt + 0.06) * fps) + 2))

    # -- every ~250 ms ----------------------------------------------------------
    def tick(self, t, cap_now):
        dt = 0.25 if self.last_tick is None else max(0.001, t - self.last_tick)
        self.last_tick = t
        # 30 s of history: the lowest round trip in it = bare network delay
        # (a queue that lasted 10 s would otherwise start to look "normal").
        self.rtts = [x for x in self.rtts if x[0] > t - 30]
        self.acked_log = [x for x in self.acked_log if x[0] > t - 1]
        self.sent_log = [x for x in self.sent_log if x[0] > t - 1]
        # A big frame takes longer to transmit than a small one - that's not
        # queueing. Subtract each frame's own transmit time (at the estimated
        # link speed) so only real backlog counts. (If est is too low this
        # over-corrects, reads "clear", and est rises: it self-corrects.)
        # The baseline comes from the raw round trips (small frames make it).
        rate = max(AUTO_MIN_BPS, self.est)
        if self.rtts:
            self.min_rtt = min(r for _, r, _ in self.rtts)
        base = self.min_rtt or 0.0
        recent = sorted(max(base, r - bits / rate) for ts, r, bits in self.rtts if ts > t - 0.5)
        qd_peak = 0.0
        if recent:
            self.qd = max(0.0, recent[len(recent) // 2] - base)
            qd_peak = max(0.0, recent[-1] - base)
        elif self.sent:
            oldest = min(v[0] for v in self.sent.values())
            self.qd = max(0.0, (t - oldest) - base) if t - oldest > 0.2 else 0.0
        else:
            self.qd = 0.0
        self.delivered = sum(b for _, b in self.acked_log) * 8
        self.sent_rate = sum(b for _, b in self.sent_log) * 8
        blocked_frac = self.blocked / dt
        self.blocked = 0.0
        congested = self.qd > 0.04 or blocked_frac > 0.3
        if self.probe_until is not None:
            if congested or qd_peak > 0.03:
                # Our own padding filled the link: that speed is too much.
                # Stop at once; not a reason to cut the video bitrate.
                self.probe_until = None
                self.knee = max(AUTO_MIN_BPS, self.est)
                self.knee_t = t
                self.cong_t = 0.0
                self.clear_t = 0.0
                self.grace_until = t + 1.0
                return
            if t >= self.probe_until:
                self.probe_until = None
                if not self.probe_bad:
                    self.est = max(self.est, self.probe_rate)
            else:
                return                        # still probing
        if congested and t < self.grace_until:
            self.clear_t = 0.0                # probe leftovers draining
        elif congested:
            self.cong_t += dt
            self.clear_t = 0.0
        else:
            self.clear_t += dt
            self.cong_t = max(0.0, self.cong_t - dt)
        if self.cong_t >= 0.5 and t - self.last_decrease >= 0.5:
            # Full link: what got through is about what it can carry. Remember
            # it (the "knee") so we don't keep pushing past it.
            # Cuts follow the measured delivery rate and don't compound while
            # the queue from before the last cut is still draining. If the link
            # is backed up although we got plenty through, something else is
            # using it (a game, a download): step back 15%, at most every 2 s.
            severe = self.qd > 0.15
            measured = 0.9 * self.delivered
            if measured < self.est:
                target = measured
            elif t - self.last_decrease >= 2.0:
                target = 0.85 * self.est
            else:
                target = self.est
            floor = (0.3 if severe else 0.5) * self.est
            self.est = max(AUTO_MIN_BPS, floor, target)
            self.knee = max(AUTO_MIN_BPS, self.delivered)
            self.knee_t = t
            self.last_decrease = t
            self.cong_t = 0.0
        elif (self.clear_t >= 1.5 and t - self.last_decrease >= 4.0
              and self._wants_more(cap_now) and self.est < self.ceiling):
            # Using most of the cap with no queueing: try a bit more.
            if self.knee is None or t - self.knee_t > 20:
                # Never backed up (or long ago): ramp up quickly.
                if t - self.last_probe >= 1.5:
                    self._grow(t, 1.3 if self.knee is None else 1.15)
            elif self.est < 0.95 * self.knee:
                if t - self.last_probe >= 2.0:
                    self._grow(t, min(1.15, 0.95 * self.knee / self.est))
            elif t - self.last_probe >= 8.0:
                # At the known limit: only nudge past it now and then, in case
                # the connection got faster.
                self._grow(t, 1.1)
        self.est = max(AUTO_MIN_BPS, min(self.est, self.ceiling))

    # -- choose settings --------------------------------------------------------
    def decide(self, t, area, manual):
        """manual = (scale, fps, cap, cq) for the Manual profile.
        Returns the (scale, fps, cap, cq) to encode with."""
        if self.profile == "manual":
            self.applied = (*manual, manual[1])
            return self.applied
        p = PROFILES[self.profile]
        cq = p["cq"]
        if self.profile == "quality":
            return self._decide_quality(t, p)
        cap_target = int(max(AUTO_MIN_BPS, min(self.ceiling, self.est * p["headroom"])))
        ladder = []
        for sc, f in p["ladder"]:
            lv = (sc, min(f, self.maxfps))
            if lv not in ladder:
                ladder.append(lv)
        want = len(ladder) - 1
        for i, (sc, f) in enumerate(ladder):
            if level_need(sc, f, cq, area) * LEVEL_SLACK <= cap_target:
                want = i
                break
        if self.applied is None or len(self.applied) < 5 or self.applied[3] != cq:
            self.level = want
            self.applied = (*ladder[want], cap_target, cq, ladder[want][1])
            self.last_change = t
            self._after_change(t)
            return self.applied
        level = min(self.level, len(ladder) - 1)
        cap_cur = self.applied[2]
        if want > level:                                   # need to reduce
            level_new = want
        elif want < level:                                 # could improve: be sure
            sc, f = ladder[level - 1]
            ok = level_need(sc, f, cq, area) * LEVEL_SLACK * 1.2 <= cap_target
            level_new = level - 1 if ok else level
        else:
            level_new = level
        # Each cap change costs a keyframe: lower it as soon as it's 10% too
        # high, raise it only once there's 25% more room.
        cap_new = cap_cur
        if cap_target < cap_cur * 0.9 or cap_target > cap_cur * 1.25:
            cap_new = cap_target
        worse = level_new > level or cap_new < cap_cur
        better = level_new < level or cap_new > cap_cur
        if worse and t - self.last_change >= 1.0:
            pass
        elif better and not worse and t - self.last_change >= 6.0 and self.clear_t >= 3.0:
            pass
        else:
            return self.applied
        self.level = level_new
        self.applied = (*ladder[level_new], cap_new, cq, ladder[level_new][1])
        self.last_change = t
        self._after_change(t)
        return self.applied

    def _decide_quality(self, t, p):
        cq, enc_fps = p["cq"], self.maxfps
        # Encoder cap: each frame may be as big as the link carries at 40 fps.
        # Typical content stays at full sharpness up to 60 fps; only extreme
        # motion trims sharpness a little, so the frame rate stays >= ~40.
        # (24 fps is the floor if the estimate is off.) Rebuilt only on big
        # moves of the estimate.
        cap_target = int(min(self.ceiling, max(2_000_000,
                                               0.9 * self.est * enc_fps / p["budget_fps"])))
        if self.applied is None or len(self.applied) < 5 or self.applied[3] != cq \
                or self.applied[4] != enc_fps:
            cap = cap_target
            self._after_change(t)
            self.last_change = t
        else:
            cap = self.applied[2]
            down = cap_target < cap * 0.8 and t - self.last_change >= 1.0
            up = cap_target > cap * 1.5 and t - self.last_change >= 6.0 and self.clear_t >= 3.0
            if down or up:
                cap = cap_target
                self._after_change(t)
                self.last_change = t
        # Frame rate the link can carry at this quality, from the real size of
        # recent frames. Down quickly, up gently (+4 fps per 250 ms).
        bpf = self.bits_per_frame()
        fit = self.maxfps if bpf <= 0 else 0.9 * self.est / bpf
        fit = max(p["min_fps"], min(self.maxfps, fit))
        if fit < self.q_fps:
            self.q_fps = fit
        elif self.clear_t >= 1.0:
            self.q_fps = min(fit, self.q_fps + 4)
        fps = int(round(self.q_fps))
        self.applied = (1.0, fps, cap, cq, enc_fps)
        return self.applied

    def report(self):
        sc, fps, cap, cq, _ = self.applied or (1.0, 0, 0, 0, 0)
        return {"type": "auto-state", "profile": self.profile,
                "est": round(self.est / 1e6, 1), "cap": round(cap / 1e6, 1),
                "fps": fps, "scale": sc, "cq": cq,
                "qd": round(self.qd * 1000), "rtt": round((self.min_rtt or 0) * 1000),
                "rate": round(self.delivered / 1e6, 1)}


async def wait_ice_gathering_complete(pc: RTCPeerConnection) -> None:
    if pc.iceGatheringState == "complete":
        return
    done = asyncio.get_event_loop().create_future()

    @pc.on("icegatheringstatechange")
    def _on_change():
        if pc.iceGatheringState == "complete" and not done.done():
            done.set_result(None)

    await done


async def connect_once():
    global GAME_INPUT, CURSOR_HIDE
    async with websockets.connect(SIGNALING_URL, max_size=None, open_timeout=90) as ws:
        await ws.send(json.dumps({"type": "register", "role": "host", "room": ROOM.lower()}))
        print(f"Registered as host. Screen {SCREEN_W}x{SCREEN_H}, monitor {MONITOR}, {FPS} fps.")

        pc = None

        # --- WebSocket video streaming (fallback for networks that block WebRTC) ---
        # Instead of WebRTC/DTLS, capture -> JPEG -> send as binary over the same
        # signaling socket the viewer already uses. Slower/heavier than WebRTC but
        # rides the one channel a strict filter reliably allows.
        stream_state = {"run": False, "fps": 12, "scale": 0.5, "quality": 55, "cursor": True, "codec": "jpeg"}
        stream_task = None
        audio_state = {"run": False}
        audio_task = None

        async def audio_stream():
            # Capture the PC's audio output (WASAPI loopback), Opus-encode, and
            # send as tagged binary (0x02) over the same socket as the video.
            try:
                import soundcard as sc
            except Exception as e:
                print("audio unavailable (pip install soundcard):", e)
                return
            import queue as _q
            import threading
            loop = asyncio.get_event_loop()
            q = _q.Queue(maxsize=8)

            def capture():
                try:
                    enc = av.codec.CodecContext.create("libopus", "w")
                    enc.sample_rate = 48000
                    enc.format = "s16"
                    enc.layout = "stereo"
                    enc.bit_rate = 96000
                    spk = sc.default_speaker()
                    mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
                    with mic.recorder(samplerate=48000, channels=2, blocksize=480) as rec:
                        while audio_state["run"]:
                            data = rec.record(numframes=960)          # 20ms stereo float32
                            i16 = (np.clip(data, -1, 1) * 32767).astype(np.int16).reshape(1, -1)
                            frame = AudioFrame.from_ndarray(i16, format="s16", layout="stereo")
                            frame.sample_rate = 48000
                            for p in enc.encode(frame):
                                try:
                                    q.put_nowait(bytes(p))
                                except _q.Full:
                                    pass                              # drop if backed up (keep latency low)
                except Exception as e:
                    print("audio capture error:", e)

            threading.Thread(target=capture, daemon=True).start()
            print("audio: started")
            while audio_state["run"]:
                try:
                    data = await loop.run_in_executor(None, q.get, True, 0.5)
                except Exception:
                    continue
                try:
                    await ws.send(b"\x02" + data)
                except Exception:
                    break
            print("audio: stopped")

        # Microphone: viewer sends Opus (tagged 0x04); we decode and play it to an
        # output device. Set MIC_OUT_DEVICE to a device name (e.g. a VB-Cable) —
        # default is the main speaker, which "Stereo Mix" captures so games can use
        # Stereo Mix as their microphone.
        mic_state = {"run": False, "q": None}

        def mic_player(q):
            try:
                import soundcard as sc
                dec = av.codec.CodecContext.create("libopus", "r")
                dec.sample_rate = 48000
                dec.format = "s16"
                dec.layout = "mono"
                dev = os.environ.get("MIC_OUT_DEVICE")
                spk = sc.get_speaker(dev) if dev else sc.default_speaker()
                print("mic -> playing into:", spk.name)
                with spk.player(samplerate=48000, channels=1, blocksize=480) as player:
                    while mic_state["run"]:
                        try:
                            data = q.get(timeout=0.5)
                        except Exception:
                            continue
                        try:
                            for fr in dec.decode(av.packet.Packet(data)):
                                arr = fr.to_ndarray().reshape(-1).astype(np.float32) / 32768.0
                                player.play(arr.reshape(-1, 1))
                        except Exception as e:
                            print("mic decode error:", e)
            except Exception as e:
                print("mic player error (is 'soundcard' installed?):", e)

        async def nvenc_stream():
            # GPU (NVENC) H.264 over the WebSocket: hardware-encoded, only sends
            # what changed between frames. Each binary message = 1 byte keyframe
            # flag + the H.264 access unit. A "codec-info" JSON precedes the video.
            loop = asyncio.get_event_loop()
            print("NVENC H.264 stream: started")
            vs = {"enc": None, "cur": None, "pts": 0, "need_info": False}
            frames = 0
            stream_state["acked"] = 0
            ack_evt = stream_state["ack_evt"] = asyncio.Event()
            tuner = stream_state["tuner"] = AutoTuner()
            tuner.can_pad = bool(stream_state.get("pad"))
            pad_src = os.urandom(512_000)   # random: can't be compressed away
            tuner.configure(stream_state.get("profile", "balanced"), stream_state["fps"],
                            _cap_bits(stream_state.get("maxbr")), stream_state.get("bwhint"))
            params = None
            last_tick = last_report = 0.0
            block_since = None
            next_t = time.perf_counter()
            while stream_state["run"]:
                now = time.perf_counter()
                if params is None or now - last_tick >= 0.25:
                    last_tick = now
                    tuner.configure(stream_state.get("profile", "balanced"), stream_state["fps"],
                                    _cap_bits(stream_state.get("maxbr")))
                    tuner.tick(now, params[2] if params else 0)
                    cw, ch = vs.get("cap_wh", (SCREEN_W, SCREEN_H))
                    manual = (float(stream_state["scale"]),
                              max(1, min(60, int(stream_state["fps"]))),
                              _cap_bits(stream_state.get("maxbr")), NVENC_CQ)
                    new = tuner.decide(now, cw * ch / (1920 * 1080), manual)
                    # (fps alone changes freely in Quality - not worth a line)
                    if (params and tuner.profile != "manual"
                            and (new[0], new[2], new[3], new[4]) != (params[0], params[2], params[3], params[4])):
                        print(f"auto ({tuner.profile}): {round(new[0] * 100)}% @ {new[1]} fps, "
                              f"cap {new[2] / 1e6:.1f} Mbps (link ~{tuner.est / 1e6:.1f} Mbps)")
                    params = new
                if now - last_report >= 1.0:
                    last_report = now
                    try:
                        await ws.send(json.dumps(tuner.report()))
                    except Exception:
                        break
                scale, fps, cap, cq, enc_fps = params
                interval = 1.0 / fps
                # Flow control: at most window() frames in flight (bare network
                # delay + ~60 ms). When the link backs up we skip frames instead
                # of queueing them: latency stays low, no keyframe needed. We
                # wake the instant an ack arrives. After 1 s without any ack we
                # send anyway, in case acks were lost.
                if stream_state.get("ack") and frames - stream_state["acked"] >= tuner.window(fps):
                    block_since = block_since or now
                    if now - block_since < 1.0:
                        ack_evt.clear()
                        t_wait = time.perf_counter()
                        try:
                            await asyncio.wait_for(ack_evt.wait(), 0.25)
                        except asyncio.TimeoutError:
                            pass
                        tuner.on_blocked(time.perf_counter() - t_wait)
                        continue
                block_since = None
                if stream_state.get("force_key"):
                    vs["cur"] = None            # rebuild encoder -> emits a keyframe
                    stream_state["force_key"] = False
                # Deadline pacing: frames go out on an even 1/fps grid (timing
                # jitter doesn't accumulate). If we fell behind (slow frame or
                # waiting on acks) restart the grid instead of bursting.
                next_t += interval
                now = time.perf_counter()
                if next_t < now - interval:
                    next_t = now
                try:
                    info, pkts = await loop.run_in_executor(
                        _video_thread, nvenc_step, vs, enc_fps, scale,
                        bool(stream_state["cursor"]), next_t, cap, cq)
                    if info:
                        await ws.send(json.dumps(info))
                    vbytes = 0
                    for p in pkts:
                        await ws.send(p)
                        frames += 1
                        vbytes += len(p)
                        tuner.on_send(frames, len(p), time.perf_counter())
                    pad = tuner.pad_bytes(time.perf_counter(), vbytes, fps)
                    if pad:
                        await ws.send(bytes([6]) + pad_src[:pad])   # 0x06 = probe padding
                except Exception as e:
                    say_every("nvenc-err", 10, f"video error (retrying): {e}")
                    await asyncio.sleep(0.3)
                    vs["cur"] = None            # rebuild encoder after an error
            print(f"NVENC H.264 stream: stopped ({frames} packets)")

        # Speed test: send junk (tagged 0x05) down the same path the video uses for
        # ~4s. The viewer acks bytes as they arrive and we keep at most 2 MB
        # unacknowledged, so this measures the real path speed instead of just
        # filling buffers. Then measure this PC's upload to Cloudflare separately.
        st_state = {"acked": 0, "running": False}

        async def speedtest():
            if st_state["running"]:
                return
            st_state.update(acked=0, running=True)
            loop = asyncio.get_event_loop()
            try:
                chunk = bytes([5]) + os.urandom(65536)   # 0x05 = speed-test data
                sent, t0 = 0, time.time()
                while time.time() - t0 < 6.0:   # ~12 half-second samples
                    if sent - st_state["acked"] < 2_000_000:
                        await ws.send(chunk)
                        sent += 65536
                    else:
                        await asyncio.sleep(0.002)
                await ws.send(json.dumps({"type": "speedtest-done", "sent": sent}))
                print(f"speed test: sent {sent // 1_000_000} MB down the path; measuring upload ...")
                up = await loop.run_in_executor(None, host_upload_mbps)
                print(f"speed test: PC upload = {up and round(up, 1)} Mbps")
                await ws.send(json.dumps({"type": "host-up", "mbps": up}))
            except Exception as e:
                print("speed test error:", e)
            finally:
                st_state["running"] = False

        async def ws_stream():
            loop = asyncio.get_event_loop()
            last = None
            print("WS video stream: started")
            frames = 0
            next_t = time.perf_counter()
            while stream_state["run"]:
                interval = 1.0 / max(1, int(stream_state["fps"]))
                next_t += interval
                if next_t < time.perf_counter() - interval:
                    next_t = time.perf_counter()
                try:
                    arr, ml, mt = await loop.run_in_executor(_video_thread, grab_at, next_t, MONITOR)
                    arr = np.ascontiguousarray(arr).copy()
                    if stream_state["cursor"]:
                        draw_cursor(arr, ml, mt)
                    img = Image.frombuffer("RGB", (arr.shape[1], arr.shape[0]),
                                           arr, "raw", "BGRX", 0, 1)
                    scale = float(stream_state["scale"])
                    if scale < 0.999:
                        img = img.resize((max(2, int(img.width * scale)),
                                          max(2, int(img.height * scale))))
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=int(stream_state["quality"]))
                    data = buf.getvalue()
                    if data != last:            # skip unchanged frames to save bandwidth
                        await ws.send(b"\x03" + data)     # 0x03 = JPEG frame
                        last = data
                        frames += 1
                except Exception as e:
                    print("stream error:", e)
                    await asyncio.sleep(0.3)
            print(f"WS video stream: stopped ({frames} frames sent)")

        async def new_peer_connection():
            nonlocal pc
            # Give a WebSocket-mode viewer a moment to send "start-stream" first;
            # if it does, skip WebRTC entirely.
            await asyncio.sleep(0.4)
            if stream_state["run"]:
                return
            if pc is not None:
                await pc.close()
            pc = RTCPeerConnection(RTCConfiguration(iceServers=build_ice_servers()))
            track = ScreenTrack(MONITOR, FPS)
            pc.addTrack(track)

            channel = pc.createDataChannel("input")

            @channel.on("message")
            def on_message(data):
                try:
                    msg = json.loads(data)
                except Exception as e:
                    print("bad message:", e)
                    return
                # Viewer settings (FPS / quality / cursor) arrive as "config";
                # everything else is mouse/keyboard input.
                if msg.get("type") == "config":
                    global GAME_INPUT, CURSOR_HIDE
                    if "fps" in msg:
                        track.fps = int(msg["fps"])
                    if "scale" in msg:
                        track.scale = float(msg["scale"])
                    if "cursor" in msg:
                        track.show_cursor = bool(msg["cursor"])
                    if "gameinput" in msg:
                        GAME_INPUT = bool(msg["gameinput"])
                    if "cursorhide" in msg:
                        CURSOR_HIDE = bool(msg["cursorhide"])
                    print(f"config: fps={track.fps} scale={track.scale} cursor={track.show_cursor} game={GAME_INPUT}")
                else:
                    handle_input(msg)

            @pc.on("connectionstatechange")
            async def on_state():
                print("connection state:", pc.connectionState)

            mypc = pc
            await mypc.setLocalDescription(await mypc.createOffer())
            await wait_ice_gathering_complete(mypc)
            if pc is not mypc or stream_state["run"]:
                return          # viewer switched to GPU/JPEG mode meanwhile

            # Print which candidate types the host gathered. For a relay-only
            # viewer to connect, this MUST include "relay" — otherwise the host
            # can't allocate on the TURN server (and forced-relay will fail).
            cand_types = [
                line.split("typ ", 1)[1].split()[0]
                for line in mypc.localDescription.sdp.splitlines()
                if "candidate:" in line and "typ " in line
            ]
            print("host ICE candidates:", cand_types or ["(none)"])
            if "relay" not in cand_types:
                print("  ⚠ NO relay candidate — TURN allocation failed; forced-relay won't connect.")

            await ws.send(json.dumps({
                "type": "offer",
                "sdp": mypc.localDescription.sdp,
            }))
            print("offer sent")

        async for raw in ws:
            # Binary from the viewer = microphone audio (tagged 0x04).
            if isinstance(raw, (bytes, bytearray)):
                if raw and raw[0] == 4 and mic_state["run"] and mic_state["q"] is not None:
                    try:
                        mic_state["q"].put_nowait(bytes(raw[1:]))
                    except Exception:
                        pass
                continue

            msg = json.loads(raw)
            mtype = msg.get("type")

            if mtype == "viewer-joined":
                print("viewer joined")
                # Run concurrently so a slow WebRTC ICE gather can't block the
                # loop from handling a WebSocket-mode viewer's start-stream.
                asyncio.create_task(new_peer_connection())

            elif mtype == "answer":
                if pc:
                    sdp = cap_video_bitrate(msg["sdp"], MAX_BITRATE_KBPS)
                    await pc.setRemoteDescription(
                        RTCSessionDescription(sdp=sdp, type="answer")
                    )
                    print(f"answer applied (bitrate cap {MAX_BITRATE_KBPS} kbps)")

            elif mtype == "ice":
                # Trickled ICE candidate from the viewer.
                cand_info = msg.get("candidate")
                if pc and cand_info and cand_info.get("candidate"):
                    try:
                        sdp = cand_info["candidate"]
                        if sdp.startswith("candidate:"):
                            sdp = sdp[len("candidate:"):]
                        cand = candidate_from_sdp(sdp)
                        cand.sdpMid = cand_info.get("sdpMid")
                        cand.sdpMLineIndex = cand_info.get("sdpMLineIndex")
                        await pc.addIceCandidate(cand)
                    except Exception as e:
                        print("ice add error:", e)

            elif mtype == "start-stream":
                # Viewer wants WebSocket video (no WebRTC). Drop any WebRTC peer
                # so we don't capture the screen twice.
                if pc:
                    await pc.close()
                    pc = None
                for k in ("fps", "scale", "quality", "cursor", "codec", "ack", "maxbr",
                          "profile", "bwhint", "pad"):
                    if k in msg:
                        stream_state[k] = msg[k]
                if "gameinput" in msg:
                    GAME_INPUT = bool(msg["gameinput"])
                if "cursorhide" in msg:
                    CURSOR_HIDE = bool(msg["cursorhide"])
                stream_state["run"] = True
                codec = stream_state.get("codec", "jpeg")
                print(f"start-stream: codec={codec} fps={stream_state['fps']} scale={stream_state['scale']}")
                if stream_task is None or stream_task.done():
                    stream_task = asyncio.create_task(nvenc_stream() if codec == "h264" else ws_stream())

            elif mtype == "stop-stream":
                stream_state["run"] = False
                audio_state["run"] = False
                mic_state["run"] = False

            elif mtype == "enable-audio":
                if not audio_state["run"]:
                    audio_state["run"] = True
                    audio_task = asyncio.create_task(audio_stream())
                    print("audio enabled")

            elif mtype == "disable-audio":
                audio_state["run"] = False

            elif mtype == "enable-mic":
                if not mic_state["run"]:
                    import queue as _q
                    import threading
                    mic_state["q"] = _q.Queue(maxsize=25)
                    mic_state["run"] = True
                    threading.Thread(target=mic_player, args=(mic_state["q"],), daemon=True).start()
                    print("mic enabled")

            elif mtype == "disable-mic":
                mic_state["run"] = False

            elif mtype == "ping":
                # Latency probe: echo the viewer's timestamp straight back.
                await ws.send(json.dumps({"type": "pong", "t": msg.get("t")}))

            elif mtype == "speedtest":
                asyncio.create_task(speedtest())

            elif mtype == "st-ack":
                st_state["acked"] = int(msg.get("n", 0))

            elif mtype == "upload-test":
                # Quick test: only this PC's upload to Cloudflare (no path test).
                async def _upload_test():
                    up = await asyncio.get_event_loop().run_in_executor(None, host_upload_mbps)
                    print(f"quick test: PC upload = {up and round(up, 1)} Mbps")
                    await ws.send(json.dumps({"type": "host-up", "mbps": up}))
                asyncio.create_task(_upload_test())

            elif mtype == "ack":
                stream_state["acked"] = int(msg.get("n", 0))
                if stream_state.get("tuner"):
                    stream_state["tuner"].on_ack(stream_state["acked"], time.perf_counter())
                if stream_state.get("ack_evt"):
                    stream_state["ack_evt"].set()

            elif mtype == "request-keyframe":
                stream_state["force_key"] = True    # decoder needs to resync

            elif mtype in ("mousemove", "mousemoverel", "mousedown", "mouseup",
                           "wheel", "keydown", "keyup"):
                # Input in WebSocket-streaming mode arrives here (no data channel).
                handle_input(msg)

            elif mtype == "config":
                for k in ("fps", "scale", "quality", "cursor", "maxbr", "profile"):
                    if k in msg:
                        stream_state[k] = msg[k]
                if msg.get("bwhint") and stream_state.get("tuner"):
                    # A fresh speed test result: start from it.
                    tu = stream_state["tuner"]
                    tu.est = float(msg["bwhint"]) * 1_000_000
                    tu.knee, tu.knee_t = tu.est / 0.95, time.perf_counter()
                if "gameinput" in msg:
                    GAME_INPUT = bool(msg["gameinput"])
                if "cursorhide" in msg:
                    CURSOR_HIDE = bool(msg["cursorhide"])

            elif mtype == "leave":
                # Explicit "I'm leaving" from the viewer (button / page close).
                # Always tear down cleanly so the next connection starts fresh.
                print("viewer left (explicit)")
                stream_state["run"] = False
                audio_state["run"] = False
                mic_state["run"] = False
                if pc:
                    await pc.close()
                    pc = None

            elif mtype == "peer-left":
                # WS-video rides this socket, so it can't survive the viewer
                # leaving — stop streaming (it restarts when they reconnect).
                stream_state["run"] = False
                audio_state["run"] = False
                mic_state["run"] = False
                # For WebRTC, the media is independent of signaling, so a dropped
                # socket must NOT tear a connected stream down (flaky/filtered
                # networks would kill a working stream). Only clean up if it
                # never actually connected.
                if pc and pc.connectionState == "connected":
                    print("viewer signaling dropped — media still connected, keeping it alive")
                else:
                    print("viewer left")
                    if pc:
                        await pc.close()
                        pc = None


async def run():
    # Reconnect loop: Render's free tier sleeps when idle and returns 404 until
    # it wakes (~50s), so the first connection often fails. Keep retrying; this
    # also recovers automatically if the signaling server restarts.
    print(f"Connecting to {SIGNALING_URL} (room={ROOM}) ...")
    print("(If the signaling server is asleep, the first attempt can take up to a minute.)")
    while True:
        try:
            await connect_once()
            print("signaling connection closed; reconnecting in 3s...")
        except (OSError, websockets.exceptions.WebSocketException) as e:
            print(f"could not reach signaling server ({e}); retrying in 5s...")
            await asyncio.sleep(5)
            continue
        await asyncio.sleep(3)


def lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


TUNNEL_METRICS_PORT = int(os.environ.get("TUNNEL_METRICS_PORT", "20480"))
_tunnel = {"url": None, "lan": None}       # what the directory should point at
_tunnel_changed = asyncio.Event()


def _tunnel_ready_connections():
    """How many live connections cloudflared has to Cloudflare's edge.
    0 means the tunnel is dead (e.g. after a network change), None = unknown."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{TUNNEL_METRICS_PORT}/ready", timeout=4) as r:
            return int(json.loads(r.read()).get("readyConnections", 0))
    except Exception as e:
        body = getattr(e, "read", None)
        if body:                                  # /ready answers 503 + JSON when unhealthy
            try:
                return int(json.loads(body()).get("readyConnections", 0))
            except Exception:
                pass
        return None


TUNNEL_LOG = os.path.join(os.environ.get("TEMP", "."), "rd-cloudflared.log")


def _metrics_json(path):
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{TUNNEL_METRICS_PORT}{path}", timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        body = getattr(e, "read", None)
        if body:
            try:
                return json.loads(body())
            except Exception:
                pass
        return None


def _running_tunnel_url():
    """A cloudflared already running on our metrics port with a live quick
    tunnel (e.g. left over from before a host restart) -> its wss:// URL."""
    q = _metrics_json("/quicktunnel") or {}
    host = (q.get("hostname") or "").strip()
    if host and (_tunnel_ready_connections() or 0) > 0:
        return "wss://" + host
    return None


def _metrics_port_pid():
    """PID of whatever listens on the metrics port (to stop a stale tunnel)."""
    import subprocess
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:
        return None
    for line in out.splitlines():
        parts = line.split()
        if (len(parts) >= 5 and parts[1].endswith(f":{TUNNEL_METRICS_PORT}")
                and parts[3].upper() == "LISTENING"):
            try:
                return int(parts[4])
            except ValueError:
                return None
    return None


def _stop_tunnel(proc=None):
    import subprocess
    if proc is not None:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    pid = _metrics_port_pid()
    if pid:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)


def _start_cloudflared():
    """Start cloudflared detached, logging to a file (not a pipe), so it keeps
    running if the host restarts - the next host reuses the same tunnel and URL
    instead of asking Cloudflare for a new one each time."""
    import subprocess
    log = open(TUNNEL_LOG, "w", encoding="utf-8", errors="replace")
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(
        [CLOUDFLARED, "tunnel", "--metrics", f"127.0.0.1:{TUNNEL_METRICS_PORT}",
         "--url", f"http://localhost:{LOCAL_PORT}"],
        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)


def _tunnel_log_text():
    try:
        with open(TUNNEL_LOG, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


async def tunnel_supervisor():
    """Keep a working Cloudflare quick tunnel up, asking Cloudflare for new ones
    as rarely as possible: Cloudflare rate-limits quick-tunnel creation
    (429 / error 1015), and hammering it keeps you locked out.
    - On start, reuse a tunnel that's already running (survives host restarts).
    - Replace a tunnel only after it has been disconnected for 60 s.
    - Failed attempts back off: 15 s, 30 s, 60 s ... up to 5 min, and when
      Cloudflare says "too many requests": 2, 4, 8 ... up to 15 min."""
    loop = asyncio.get_event_loop()
    fails = 0
    limited = 0
    proc = None
    while True:
        url = await loop.run_in_executor(None, _running_tunnel_url)
        if url:
            print("reusing the Cloudflare tunnel that is already running")
        else:
            await loop.run_in_executor(None, _stop_tunnel, proc)   # clear a stale one
            print("starting Cloudflare tunnel ...")
            proc = _start_cloudflared()
            rate_limited = False
            for _ in range(60):                                       # up to 60 s
                await asyncio.sleep(1)
                q = await loop.run_in_executor(None, _metrics_json, "/quicktunnel") or {}
                if q.get("hostname"):
                    url = "wss://" + q["hostname"]
                    break
                text = _tunnel_log_text()
                if "429 Too Many Requests" in text or "error code: 1015" in text:
                    rate_limited = True
                    break
                if proc.poll() is not None:
                    break
            if not url:
                await loop.run_in_executor(None, _stop_tunnel, proc)
                proc = None
                lan = f"ws://{lan_ip()}:{LOCAL_PORT}"
                if rate_limited:
                    limited += 1
                    wait = min(900, 120 * 2 ** (limited - 1))
                    print(f"Cloudflare is rate-limiting new tunnels (too many were created "
                          f"recently). Waiting {wait // 60} min before asking again - "
                          f"retrying sooner only makes it last longer.")
                else:
                    fails += 1
                    wait = min(300, 15 * 2 ** (fails - 1))
                    tail = " | ".join(l.strip()[-120:] for l in _tunnel_log_text().splitlines()
                                      if " ERR " in l)[-300:]
                    print(f"Cloudflare tunnel didn't start ({tail or 'no URL - offline?'}); "
                          f"retrying in {wait} s")
                print(f"  (on the same WiFi you can still connect directly: {lan})")
                await asyncio.sleep(wait)
                continue
        fails = limited = 0
        lan = f"ws://{lan_ip()}:{LOCAL_PORT}"
        _tunnel.update(url=url, lan=lan)
        _tunnel_changed.set()
        print()
        print("=" * 56)
        print(f"  TUNNEL READY.  Viewers connect with ROOM CODE:  {ROOM}")
        print(f"  (they type '{ROOM}' in the Signaling box)")
        print(f"  internet URL: {url}")
        print(f"  same-WiFi:    {lan}  (LAN toggle)")
        print("=" * 56)
        print()

        # Health watch: cloudflared reconnects by itself after short drops; only
        # replace the tunnel if it stays disconnected for 60 s or disappears.
        dead_for = 0
        while True:
            await asyncio.sleep(10)
            alive = await loop.run_in_executor(None, _metrics_json, "/quicktunnel")
            if alive is None and (proc is None or proc.poll() is not None):
                print("cloudflared stopped - starting a new tunnel")
                break
            n = await loop.run_in_executor(None, _tunnel_ready_connections)
            dead_for = dead_for + 10 if n == 0 else 0
            if dead_for >= 60:
                print("tunnel lost its connection to Cloudflare for 60 s (network change?) - replacing it")
                await loop.run_in_executor(None, _stop_tunnel, proc)
                proc = None
                break
            new_lan = f"ws://{lan_ip()}:{LOCAL_PORT}"
            if new_lan != _tunnel["lan"]:            # network changed but tunnel survived
                _tunnel["lan"] = new_lan
                _tunnel_changed.set()
        _tunnel.update(url=None)
        await asyncio.sleep(2)


async def directory_publisher():
    """Publish the current tunnel URL under ROOM, immediately when it changes and
    every 20s otherwise, so the directory never points at a dead tunnel for long."""
    while True:
        try:
            async with websockets.connect(DIRECTORY_URL, open_timeout=60) as dws:
                while True:
                    if _tunnel["url"]:
                        await dws.send(json.dumps({"type": "publish-url", "code": ROOM,
                                                   "url": _tunnel["url"], "lan": _tunnel["lan"]}))
                    _tunnel_changed.clear()
                    try:
                        await asyncio.wait_for(_tunnel_changed.wait(), timeout=20)
                    except asyncio.TimeoutError:
                        pass
        except Exception as e:
            print(f"directory publish failed ({e}); retrying in 5s")
            await asyncio.sleep(5)


async def amain():
    tasks = [run()]
    if TUNNEL:
        tasks += [tunnel_supervisor(), directory_publisher()]
    await asyncio.gather(*tasks)


def tune_process() -> None:
    """Windows defaults to a ~15.6 ms timer tick, so asyncio.sleep(3 ms) really
    sleeps ~15 ms - that alone capped us around 30-40 fps with uneven frame
    spacing. 1 ms timer resolution makes pacing precise. Also run above normal
    priority so a busy game can't starve capture/encode/input."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception as e:
        print("timeBeginPeriod failed:", e)
    try:
        k32 = ctypes.windll.kernel32
        k32.SetPriorityClass(k32.GetCurrentProcess(), 0x8000)   # ABOVE_NORMAL
    except Exception as e:
        print("SetPriorityClass failed:", e)


def main():
    tune_process()
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
