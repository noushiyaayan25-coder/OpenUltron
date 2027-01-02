"""Ultron Linux desktop control backend (X11 primary, honest Wayland errors).

Implements the same tool and helper interface as Windows ``desktop_control.py``:
window listing/focus, mouse move/click/scroll/drag, keyboard typing/combos,
screen capture, local OCR (when tesseract is installed), and AT-SPI2
accessibility tree inspection (when pyatspi or gi.repository.Atspi is available).

Safety invariants mirror Windows (OWASP LLM06):
- Destructive/outbound clicks and risky key combos return ``{"confirm": ...}``.
- Password fields (by label, AT-SPI2 role, or OCR secret check) are never typed into.
- ``HALT()`` stops real input during glide, drag, scroll, and chunked typing.
- Wayland (including XWayland), headless, and missing-tool states fail honestly.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from ultron.server import linux_desktop_caps as caps

logger = logging.getLogger(__name__)


class DesktopBackendError(RuntimeError):
    """Raised when an X11 desktop operation cannot run on the current session."""

    def __init__(self, message: str, *, code: str = "unsupported", hint: str = ""):
        super().__init__(message)
        self.code = code
        self.hint = hint

    def format(self) -> str:
        if self.hint and self.hint not in str(self):
            return f"{self} {self.hint}".strip()
        return str(self)


class _El(NamedTuple):
    name: str
    type: str
    x: int
    y: int
    password: bool = False
    w: int = 0
    h: int = 0
    role: str = ""


class WindowInfo(NamedTuple):
    handle: int
    title: str
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    wm_class: str = ""
    pid: int = 0


# Tool schemas match Windows desktop_control.py exactly so brain/Pilot stay uniform.
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "desktop_elements",
            "description": (
                "List the buttons, links, menus, fields and section headings visible "
                "in a desktop app window, numbered in page order. Use before "
                "desktop_click."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": (
                            "App name, e.g. Firefox, Chrome, VS Code, Calculator; "
                            "empty = the active window"
                        ),
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_click",
            "description": (
                "Really click (with the mouse) an item in a desktop app window: "
                "its number from desktop_elements (id, preferred: exact) or its "
                "visible name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_point",
            "description": (
                "Last resort, by sight: when what you need isn't in desktop_elements, "
                "describe the visible words and Ultron captures the window, runs local "
                "OCR, and clicks it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "What words are shown and where",
                    },
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                    "nth": {
                        "type": "integer",
                        "description": "Which one, when written more than once",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_scroll",
            "description": (
                "Turn the mouse wheel over a window, or over some text in it "
                "(e.g. a side list)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["up", "down", "left", "right"],
                    },
                    "steps": {
                        "type": "integer",
                        "description": "Wheel notches, 1-20. Default 3.",
                    },
                    "over": {
                        "type": "string",
                        "description": "Words written where to scroll",
                    },
                    "nth": {
                        "type": "integer",
                        "description": "Which one, if written twice",
                    },
                    "app": {"type": "string"},
                },
                "required": ["direction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_drag",
            "description": "Drag with the real mouse from one item to another.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "What to pick up"},
                    "target": {"type": "string", "description": "Where to drop it"},
                    "source_nth": {"type": "integer"},
                    "target_nth": {"type": "integer"},
                    "app": {"type": "string"},
                },
                "required": ["source", "target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_type",
            "description": (
                "Type text with the real keyboard into a field (its number from "
                "desktop_elements as id, or its name) or the focused field of a "
                "desktop app."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "id": {"type": "integer"},
                    "field": {"type": "string"},
                    "app": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_keys",
            "description": (
                "Press a real key or shortcut in a desktop app, e.g. 'f12', 'ctrl+s', "
                "'ctrl+shift+i', 'enter', 'alt+tab'."
            ),
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string"}, "app": {"type": "string"}},
                "required": ["keys"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

_RISKY = re.compile(
    r"\b(delete|remove|erase|format|uninstall|install|send|post|publish|submit|buy|"
    r"pay|purchase|order|transfer|empty trash|empty recycle|reset|sign out|log ?out|"
    r"shut ?down|restart|turn off|allow|grant|accept|agree)\b"
    r"|^close( tab| window)?$",
    re.I,
)
_DROP_RISKY = re.compile(r"\b(recycle bin|trash|bin)\b", re.I)
_TEXT_BOXES = {"Edit", "Document", "ComboBox"}
_RISKY_KEYS = {
    "alt+f4",
    "ctrl+w",
    "ctrl+shift+w",
    "shift+delete",
    "delete",
    "ctrl+shift+delete",
    "ctrl+alt+delete",
    "super+l",
    "win+l",
}
_SUBMIT_KEYS = {"enter", "return", "ctrl+enter", "ctrl+return"}
_OUTBOUND = re.compile(
    r"\b(send|post|publish|submit|reply|tweet|comment|share|buy|pay|purchase|"
    r"place order|checkout|check out|transfer)\b",
    re.I,
)
_SEARCH_BOX = re.compile(r"search|address|find|filter|url|go to", re.I)
_SECRET_FIELD = re.compile(r"pass(word|code)|\bpin\b|otp|cvv|card number", re.I)
_SECRET_TEXT = re.compile(
    r"\b(password|passcode|pass code|pin|cvv|cvc|parola\w*|[sş]ifre\w*|senha)\b|पासवर्ड",
    re.I,
)
_KIND = re.compile(
    r"^(the|a|an) | (button|link|tab|menu|menu item|text|label|option|word|icon)$",
    re.I,
)

_KEY_ALIASES = {
    "control": "ctrl",
    "del": "delete",
    "meta": "super",
    "win": "super",
}
_MODIFIERS = ("ctrl", "shift", "alt", "super")
_XDOTOOL_KEYS = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "win": "super",
    "super": "super",
    "meta": "super",
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "pageup": "Prior",
    "pagedown": "Next",
    "home": "Home",
    "end": "End",
    "insert": "Insert",
    "printscreen": "Print",
    "-": "minus",
    "minus": "minus",
    "=": "equal",
    "plus": "plus",
    "/": "slash",
    ".": "period",
    ",": "comma",
}
_XDOTOOL_KEYS.update({f"f{i}": f"F{i}" for i in range(1, 13)})
_SCROLL_BUTTON = {"up": "4", "down": "5", "left": "6", "right": "7"}

_BROWSERS = ("chrome", "chromium", "firefox", "brave", "edge", "microsoft-edge")
_APPS = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "chromium": "chromium",
    "edge": "edge",
    "microsoft edge": "edge",
    "firefox": "firefox",
    "brave": "brave",
    "calculator": "calculator",
    "calc": "calculator",
    "files": "nautilus",
    "file manager": "nautilus",
    "terminal": "terminal",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "settings": "settings",
}

_ATSPI_ROLE_MAP = {
    "push button": "Button",
    "toggle button": "Button",
    "button": "Button",
    "link": "Link",
    "entry": "Edit",
    "text": "Edit",
    "password text": "Edit",
    "document web": "Document",
    "document frame": "Document",
    "combo box": "ComboBox",
    "menu": "Menu",
    "menu item": "MenuItem",
    "check menu item": "MenuItem",
    "radio menu item": "MenuItem",
    "page tab": "TabItem",
    "check box": "CheckBox",
    "radio button": "RadioButton",
    "list item": "ListItem",
    "heading": "Text",
    "label": "Text",
    "static": "Text",
}
_ACTIONABLE_TYPES = {
    "Button",
    "Link",
    "Edit",
    "Document",
    "ComboBox",
    "Menu",
    "MenuItem",
    "TabItem",
    "CheckBox",
    "RadioButton",
    "ListItem",
}
_TEXT_READ_TYPES = {"Text"}

_CHANGED = (
    "The window changed before I acted, so I stopped to be safe. Look again and retry."
)

# Runtime state shared with pilot_mode.py (mirrors Windows desktop_control.py).
GLIDE = False


def HALT() -> bool:
    """Pilot sets this to its stop switch for a run: once true, no more real input."""
    return False


CURSOR: dict[str, Any] = {
    "x": 0.0,
    "y": 0.0,
    "state": "idle",
    "verb": "",
    "label": "",
    "step": 0,
    "typed": "",
    "target": None,
    "target_t": 0.0,
    "click_t": 0.0,
    "hidden": False,
    "linger": 0.0,
}
_HWNDS: dict[str, int] = {}
_SHOWN: dict[int, list[_El]] = {}

# Injectable hooks for deterministic unit tests.
_ENV: Mapping[str, str] | None = None
_PLATFORM: str | None = None
_WHICH: Callable[[str], str | None] = shutil.which
_SLEEP: Callable[[float], None] = time.sleep


def _run_cmd(
    cmd: list[str], *, timeout: float = 10.0
) -> subprocess.CompletedProcess[str]:
    env = os.environ if _ENV is None else _ENV
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=dict(env),
        )
    except FileNotFoundError as exc:
        raise DesktopBackendError(
            f"Required command '{cmd[0]}' was not found.",
            code="missing_tool",
            hint=f"Install '{cmd[0]}' and try again.",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DesktopBackendError(
            f"Command '{cmd[0]}' timed out after {timeout:.0f}s.",
            code="command_timeout",
        ) from exc


def _check_ok(
    proc: subprocess.CompletedProcess[str], what: str
) -> subprocess.CompletedProcess[str]:
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:200]
        detail = f": {err}" if err else ""
        raise DesktopBackendError(
            f"X11 {what} failed (exit {proc.returncode}){detail}",
            code="command_failed",
        )
    return proc


def _ensure_x11_ready() -> dict[str, Any]:
    report = caps.probe_capabilities(
        platform=_PLATFORM,
        env=_ENV,
        which=_WHICH,
    )
    if report["session_type"] != caps.SESSION_X11:
        raise DesktopBackendError(
            caps.unsupported_reason(report),
            code=f"{report['session_type']}_unsupported",
            hint=report.get("hint", ""),
        )
    if not report["has_display"]:
        raise DesktopBackendError(
            "X11 session detected, but DISPLAY is not set.",
            code="missing_display",
            hint="Run Ultron inside an active X11 graphical session.",
        )
    if not report["capabilities"]["input_control"]["available"]:
        raise DesktopBackendError(
            "xdotool is required for X11 desktop automation.",
            code="missing_tool",
            hint="Install xdotool (e.g. `sudo apt install xdotool`).",
        )
    return report


def _risky_combo(combo: str) -> bool:
    keys = [
        _KEY_ALIASES.get(k.strip().lower(), k.strip().lower())
        for k in combo.split("+")
        if k.strip()
    ]
    mods = sorted((k for k in keys if k in _MODIFIERS), key=_MODIFIERS.index)
    rest = [k for k in keys if k not in _MODIFIERS]
    return "+".join(mods + rest) in _RISKY_KEYS


def _parse_combo(combo: str) -> list[str]:
    keys = [k.strip().lower() for k in combo.split("+") if k.strip()]
    if not keys:
        raise ValueError("Empty key combo")
    mapped: list[str] = []
    for key in keys:
        if key in _XDOTOOL_KEYS:
            mapped.append(_XDOTOOL_KEYS[key])
        elif len(key) == 1 and key.isalnum():
            mapped.append(key)
        else:
            raise ValueError(f"Unknown key: {key}")
    return mapped


# -- windows -----------------------------------------------------------------------


_TERMINAL = re.compile(
    r"terminal|xterm|konsole|kitty|alacritty|tilix|terminator|urxvt|wezterm", re.I
)


def _is_terminal(win: Any) -> bool:
    return bool(win is not None and _TERMINAL.search(getattr(win, "wm_class", "")))


def _bind(win: Any) -> dict[str, Any]:
    """Tie an approval to the window it was asked about."""
    return {"window_id": win.handle, "window_title": win.title} if win else {}


def _ours(title: str) -> bool:
    low = (title or "").strip().lower()
    return low in {"ultron", "ultron desktop", "openultron"}


def _parse_geometry(raw: str) -> tuple[int, int, int, int] | None:
    vals: dict[str, int] = {}
    for line in (raw or "").splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().upper()
        if k in ("X", "Y", "WIDTH", "HEIGHT"):
            try:
                vals[k] = int(v.strip())
            except ValueError:
                return None
    if not all(k in vals for k in ("X", "Y", "WIDTH", "HEIGHT")):
        return None
    return vals["X"], vals["Y"], vals["WIDTH"], vals["HEIGHT"]


def _get_wm_class(wid: int) -> str:
    if not _WHICH("xprop"):
        return ""
    try:
        proc = _run_cmd(["xprop", "-id", str(wid), "WM_CLASS"], timeout=2.0)
    except DesktopBackendError:
        return ""
    if proc.returncode != 0:
        return ""
    m = re.findall(r'"([^"]+)"', proc.stdout or "")
    return " ".join(m)


def _get_window_pid(wid: int) -> int:
    try:
        proc = _run_cmd(["xdotool", "getwindowpid", str(wid)], timeout=2.0)
    except DesktopBackendError:
        return 0
    if proc.returncode != 0:
        return 0
    raw = (proc.stdout or "").strip()
    return int(raw) if raw.isdigit() else 0


def window_geometry(wid: int) -> tuple[int, int, int, int] | None:
    """Return (x, y, width, height) for an X11 window id, or None on failure."""
    _ensure_x11_ready()
    proc = _run_cmd(["xdotool", "getwindowgeometry", "--shell", str(wid)], timeout=3.0)
    if proc.returncode != 0:
        return None
    geom = _parse_geometry(proc.stdout)
    origin = _true_origin(wid)
    return (*origin, geom[2], geom[3]) if geom and origin else geom


def _true_origin(wid: int) -> tuple[int, int] | None:
    """The window's real screen position, asked of the X server itself.

    xdotool counts the window manager's frame twice (title bar and border), which
    cropped screenshots and put clicks below their target.
    """
    try:
        from Xlib import display

        conn = display.Display(_ENV.get("DISPLAY") if _ENV else None)
        try:
            window = conn.create_resource_object("window", wid)
            at = conn.screen().root.translate_coords(window, 0, 0)
            return at.x, at.y
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - no python-xlib or display: keep xdotool's
        return None


def _window_info(wid: int) -> WindowInfo | None:
    name_proc = _run_cmd(["xdotool", "getwindowname", str(wid)], timeout=2.0)
    if name_proc.returncode != 0:
        return None
    title = (name_proc.stdout or "").strip()
    if _ours(title):
        return None
    geom = window_geometry(wid)
    x, y, w, h = geom if geom is not None else (0, 0, 0, 0)
    return WindowInfo(
        handle=wid,
        title=title,
        x=x,
        y=y,
        w=w,
        h=h,
        wm_class=_get_wm_class(wid),
        pid=_get_window_pid(wid),
    )


def list_windows() -> list[WindowInfo]:
    """List visible X11 application windows with titles, bounds, and class/pid."""
    _ensure_x11_ready()
    proc = _run_cmd(["xdotool", "search", "--onlyvisible", "--name", ".*"], timeout=4.0)
    if proc.returncode != 0:
        # xdotool exits 1 when no windows match.
        return []
    out: list[WindowInfo] = []
    seen: set[int] = set()
    for raw in (proc.stdout or "").splitlines():
        raw = raw.strip()
        if not raw.isdigit():
            continue
        wid = int(raw)
        if wid in seen:
            continue
        seen.add(wid)
        info = _window_info(wid)
        if info is not None and info.title:
            out.append(info)
    return out


def active_window() -> WindowInfo | None:
    """Return the currently active X11 window, or None if unavailable."""
    _ensure_x11_ready()
    proc = _run_cmd(["xdotool", "getactivewindow"], timeout=3.0)
    if proc.returncode != 0:
        proc = _run_cmd(["xdotool", "getwindowfocus"], timeout=3.0)
        if proc.returncode != 0:
            return None
    raw = (proc.stdout or "").strip()
    if not raw.isdigit():
        return None
    return _window_info(int(raw))


def _rank_window(win: WindowInfo, want: str, alias: str) -> int:
    title = win.title.lower()
    wclass = win.wm_class.lower()
    class_tokens = set(re.findall(r"[a-z0-9._-]+", wclass))
    best = 0
    for needle in (want, alias):
        n = needle.lower().strip()
        if not n:
            continue
        class_hit = (
            n == wclass
            or n in class_tokens
            or bool(re.search(rf"\b{re.escape(n)}\b", wclass))
            or n in wclass
        )
        title_exact = title == n
        title_word = bool(re.search(rf"\b{re.escape(n)}\b", title))
        title_sub = n in title
        if class_hit and (title_exact or title_word):
            rank = 5
        elif class_hit and title_sub:
            rank = 4
        elif title_exact:
            rank = 3
        elif class_hit:
            rank = 2
        elif title_word or title_sub:
            rank = 1
        else:
            rank = 0
        if rank > best:
            best = rank
    return best


def _find_hwnd(want: str, alias: str = "", min_rank: int = 1) -> int | None:
    target = want.lower().strip()
    if not target:
        return None
    cached = _HWNDS.get(target)
    if cached is not None:
        info = _window_info(cached)
        if info is not None and _rank_window(info, target, alias) >= min_rank:
            return cached
        _HWNDS.pop(target, None)
    best_rank = min_rank - 1
    best_wid: int | None = None
    for win in list_windows():
        rank = _rank_window(win, target, alias)
        if rank > best_rank:
            best_rank = rank
            best_wid = win.handle
    if best_wid is not None:
        _HWNDS[target] = best_wid
    return best_wid


def app_window(app: str) -> int | None:
    want = (app or "").lower().strip()
    if not want:
        return None
    try:
        return _find_hwnd(want, _APPS.get(want, want), min_rank=2)
    except DesktopBackendError:
        return None


def _window(app: str) -> WindowInfo | None:
    want = (app or "").strip()
    if not want or want.lower() in {"active", "current", "this"}:
        win = active_window()
        if win is not None:
            return win
        wins = list_windows()
        return wins[0] if wins else None
    wid = _find_hwnd(want, _APPS.get(want.lower(), want))
    return _window_info(wid) if wid is not None else None


def focus(wid: int) -> bool:
    """Bring an X11 window to the foreground; return True only if confirmed."""
    _ensure_x11_ready()
    proc = _run_cmd(["xdotool", "windowactivate", "--sync", str(wid)], timeout=4.0)
    if proc.returncode != 0:
        proc = _run_cmd(["xdotool", "windowactivate", str(wid)], timeout=4.0)
    if proc.returncode != 0:
        proc = _run_cmd(["xdotool", "windowfocus", "--sync", str(wid)], timeout=4.0)
        if proc.returncode != 0:
            proc = _run_cmd(["xdotool", "windowfocus", str(wid)], timeout=4.0)
            if proc.returncode != 0:
                return False
    _SLEEP(0.05)
    cur = active_window()
    return cur is not None and cur.handle == wid


def switch_to_tab(site: str) -> bool:
    """Focus a browser window whose title already contains *site* (X11 best-effort)."""
    needle = (site or "").lower().split(".")[0].strip()
    if len(needle) < 3:
        return False
    try:
        for win in list_windows():
            hay = f"{win.title} {win.wm_class}".lower()
            is_browser = any(b in hay for b in _BROWSERS)
            if is_browser and needle in win.title.lower():
                return focus(win.handle)
    except DesktopBackendError:
        return False
    return False


# -- real input --------------------------------------------------------------------


def cursor_pos() -> tuple[int, int]:
    """Read current X11 pointer coordinates via xdotool."""
    _ensure_x11_ready()
    proc = _check_ok(
        _run_cmd(["xdotool", "getmouselocation"], timeout=2.0), "cursor lookup"
    )
    m = re.search(r"x:(-?\d+)\s+y:(-?\d+)", proc.stdout or "")
    if not m:
        raise DesktopBackendError(
            "Could not parse pointer coordinates from xdotool.",
            code="command_failed",
        )
    return int(m[1]), int(m[2])


def aim(el: Any) -> None:
    """Pilot: lock the cursor's brackets onto a control before acting on it."""
    if GLIDE and getattr(el, "w", 0) and getattr(el, "h", 0):
        CURSOR.update(
            target=(
                el.x - el.w / 2,
                el.y - el.h / 2,
                el.x + el.w / 2,
                el.y + el.h / 2,
            ),
            target_t=time.time(),
        )


def NUDGED() -> None:
    """Pilot sets this: the user took the mouse while it was gliding."""


def _pointer() -> tuple[int, int] | None:
    try:
        return cursor_pos()
    except DesktopBackendError:
        return None


def _user_moved(sent: tuple[int, int]) -> bool:
    """Is the pointer somewhere we didn't put it?

    A screen edge can also hold it short of where it was sent, so send it there
    again: only a pointer that *can* be there was moved by somebody else.
    """
    now = _pointer()
    if not now or math.dist(now, sent) <= 12:
        return False
    _run_cmd(["xdotool", "mousemove", str(sent[0]), str(sent[1])], timeout=2.0)
    back = _pointer()
    return bool(back) and math.dist(back, sent) <= 12


def move_to(x: int, y: int) -> None:
    """Move the real X11 pointer to (x, y), gliding gently when GLIDE is enabled."""
    _ensure_x11_ready()
    if HALT():
        return
    if GLIDE:
        try:
            sx, sy = cursor_pos()
        except DesktopBackendError:
            sx, sy = x, y
        from ultron.cursor_render import flight, flight_ms

        sec = flight_ms(math.dist((sx, sy), (x, y))) / 1000
        steps = round(sec * 75)
        CURSOR["state"] = "flying"
        start = time.monotonic()
        sent = None  # where our last step put the pointer
        for i in range(1, steps + 1):
            if HALT():
                return
            if sent and _user_moved(sent):
                NUDGED()
                return
            # xdotool reads a leading "-" as an option: stay on screen mid-curve
            px, py = (max(0, round(v)) for v in flight((sx, sy), (x, y), i / steps))
            _check_ok(
                _run_cmd(["xdotool", "mousemove", str(px), str(py)], timeout=2.0),
                "mouse move",
            )
            CURSOR.update(x=float(px), y=float(py))
            sent = (px, py)
            _SLEEP(max(0.0, start + sec * i / steps - time.monotonic()))
        return
    _check_ok(
        _run_cmd(["xdotool", "mousemove", str(int(x)), str(int(y))], timeout=2.0),
        "mouse move",
    )
    CURSOR.update(x=float(x), y=float(y))


def click_at(x: int, y: int, *, double: bool = False, right: bool = False) -> None:
    """Move to (x, y) and click with the real X11 mouse."""
    move_to(x, y)
    if HALT():
        return
    button = "3" if right else "1"
    cmd = ["xdotool", "click"]
    if double:
        cmd.extend(["--repeat", "2", "--delay", "60"])
    cmd.append(button)
    CURSOR.update(state="click", click_t=time.time())
    _check_ok(_run_cmd(cmd, timeout=3.0), "mouse click")


def scroll(
    direction: str,
    *,
    steps: int = 3,
    x: int | None = None,
    y: int | None = None,
) -> None:
    """Send X11 wheel events in *direction* ('up', 'down', 'left', 'right')."""
    d = (direction or "").strip().lower()
    if d not in _SCROLL_BUTTON:
        raise ValueError(f"Unsupported scroll direction: {direction}")
    count = max(1, min(int(steps), 20))
    _ensure_x11_ready()
    if x is not None and y is not None:
        move_to(x, y)
    button = _SCROLL_BUTTON[d]
    for _ in range(count):
        if HALT():
            return
        _check_ok(_run_cmd(["xdotool", "click", button], timeout=2.0), "scroll")
        if count > 1:
            _SLEEP(0.02)


def drag(start: tuple[int, int], end: tuple[int, int]) -> None:
    """Drag with the left mouse button from *start* to *end* safely."""
    _ensure_x11_ready()
    if HALT():
        return
    move_to(start[0], start[1])
    if HALT():
        return
    _check_ok(_run_cmd(["xdotool", "mousedown", "1"], timeout=2.0), "mousedown")
    try:
        steps = 10
        for i in range(1, steps + 1):
            if HALT():
                return
            t = i / steps
            px = round(start[0] + (end[0] - start[0]) * t)
            py = round(start[1] + (end[1] - start[1]) * t)
            _check_ok(
                _run_cmd(["xdotool", "mousemove", str(px), str(py)], timeout=2.0),
                "drag move",
            )
            CURSOR.update(x=float(px), y=float(py))
            _SLEEP(0.02)
    finally:
        # Always release mouse button 1 so a failed/cancelled drag won't stick.
        try:
            _run_cmd(["xdotool", "mouseup", "1"], timeout=2.0)
        except DesktopBackendError:
            logger.warning("Failed to release mouse button after drag")


def press(combo: str) -> None:
    """Press a key or key combo such as 'f12' or 'ctrl+shift+i' on X11."""
    _ensure_x11_ready()
    keys = _parse_combo(combo)
    if HALT():
        return
    _check_ok(
        _run_cmd(
            ["xdotool", "key", "--clearmodifiers", "+".join(keys)],
            timeout=3.0,
        ),
        f"key press '{combo}'",
    )


def type_text(text: str, *, newline: str = "enter", delay_ms: int = 6) -> None:
    """Type text safely via xdotool, stopping promptly if HALT() turns true."""
    _ensure_x11_ready()
    lines = str(text).split("\n")
    delay = str(max(0, min(int(delay_ms), 200)))
    for idx, chunk in enumerate(lines):
        if HALT():
            return
        if chunk:
            if GLIDE:
                CURSOR["state"] = "typing"
        for i in range(0, len(chunk), 16):  # small pieces, so Stop can cut in
            if HALT():
                return
            part = chunk[i : i + 16]
            _check_ok(
                _run_cmd(
                    [
                        "xdotool",
                        "type",
                        "--clearmodifiers",
                        "--delay",
                        delay,
                        "--",
                        part,
                    ],
                    timeout=max(5.0, len(part) * 0.3),
                ),
                "typing",
            )
            CURSOR["typed"] = (CURSOR.get("typed", "") + part)[-40:]
        if idx < len(lines) - 1:
            press(newline)


# -- screen capture & local OCR ----------------------------------------------------


def _select_screenshot_backend() -> str:
    if _WHICH("scrot"):
        return "scrot"
    if _WHICH("import"):
        return "import"
    if caps._default_has_module("mss"):
        return "mss"
    return ""


def _png_dimensions(data: bytes) -> tuple[int, int]:
    """Read (width, height) from a PNG header without requiring Pillow."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    return 0, 0


def capture_window(
    wid: int | None = None,
    *,
    region: tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    """Capture an X11 window or screen region as PNG bytes."""
    _ensure_x11_ready()
    backend = _select_screenshot_backend()
    if not backend:
        raise DesktopBackendError(
            "No X11 screenshot backend (scrot, ImageMagick import, or mss) "
            "is installed.",
            code="missing_screenshot_tool",
            hint=(
                "Install `scrot` (e.g. `sudo apt install scrot`) "
                "or Python package `mss`."
            ),
        )

    box: tuple[int, int, int, int] | None = None
    if region is not None:
        x, y, w, h = region
        if w <= 0 or h <= 0:
            raise DesktopBackendError(
                "Invalid screenshot region dimensions.", code="invalid_region"
            )
        box = (x, y, x + w, y + h)
    elif wid is not None:
        geom = window_geometry(wid)
        if geom is None or geom[2] <= 0 or geom[3] <= 0:
            raise DesktopBackendError(
                f"Could not read bounds for window {wid}.", code="window_not_found"
            )
        x, y, w, h = geom
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = x + w
        y1 = y + h
        if x1 <= x0 or y1 <= y0:
            raise DesktopBackendError(
                f"Window {wid} is completely off-screen.", code="invalid_region"
            )
        box = (x0, y0, x1, y1)

    CURSOR["hidden"] = True
    if GLIDE:
        _SLEEP(0.07)  # let the floating cursor leave the screen first
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "capture.png")
            if backend == "scrot":
                cmd = ["scrot", "-o"]
                if box is not None:
                    x0, y0, x1, y1 = box
                    cmd.extend(["-a", f"{x0},{y0},{x1 - x0},{y1 - y0}"])
                cmd.append(path)
                _check_ok(_run_cmd(cmd, timeout=10.0), "screenshot capture")
                with open(path, "rb") as fh:
                    data = fh.read()
            elif backend == "import":
                cmd = ["import", "-window", "root"]
                if box is not None:
                    x0, y0, x1, y1 = box
                    cmd.extend(["-crop", f"{x1 - x0}x{y1 - y0}+{x0}+{y0}", "+repage"])
                cmd.append(path)
                _check_ok(_run_cmd(cmd, timeout=10.0), "screenshot capture")
                with open(path, "rb") as fh:
                    data = fh.read()
            else:
                import mss  # type: ignore[import-not-found]
                import mss.tools  # type: ignore[import-not-found]

                with mss.mss() as sct:
                    if box is not None:
                        x0, y0, x1, y1 = box
                        mon = {
                            "left": x0,
                            "top": y0,
                            "width": x1 - x0,
                            "height": y1 - y0,
                        }
                    else:
                        mon = sct.monitors[0]
                    shot = sct.grab(mon)
                    data = mss.tools.to_png(shot.rgb, shot.size)
            width, height = _png_dimensions(data)
            return {
                "ok": True,
                "backend": backend,
                "bytes": data,
                "box": box,
                "width": width,
                "height": height,
            }
    finally:
        CURSOR["hidden"] = False


def ocr_png_bytes(png_bytes: bytes) -> list[list[list[Any]]] | None:
    """Run local tesseract OCR on PNG bytes, returning line/word bounding boxes."""
    if not _WHICH("tesseract"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "screen.png")
        with open(path, "wb") as fh:
            fh.write(png_bytes)
        proc = _run_cmd(
            ["tesseract", path, "stdout", "--psm", "11", "tsv"], timeout=20.0
        )
    if proc.returncode != 0:
        return None
    grouped: dict[tuple[int, int, int], list[list[Any]]] = {}
    lines = (proc.stdout or "").splitlines()
    for row in lines[1:]:
        parts = row.split("\t")
        if len(parts) < 12 or parts[0] != "5":
            continue
        text = parts[11].strip()
        if not text:
            continue
        try:
            key = (int(parts[2]), int(parts[3]), int(parts[4]))
            x, y, w, h = int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9])
        except ValueError:
            continue
        grouped.setdefault(key, []).append([text, x, y, w, h])
    return list(grouped.values())


def _plain(text: str) -> str:
    return re.sub(r"[^\w]+", " ", text).strip().casefold()


def _find_ocr_hits(
    lines: list[list[list[Any]]], target: str
) -> list[tuple[int, int, str]]:
    want = target.strip().strip("\"'“”")
    while (cut := _KIND.sub("", want)) != want:
        want = cut
    want = _plain(want)
    hits: list[tuple[int, int, str]] = []
    for words in lines if want else []:
        for i in range(len(words)):
            for j in range(i + 1, len(words) + 1):
                if _plain(" ".join(w[0] for w in words[i:j])) != want:
                    continue
                left, right = words[i][1], words[j - 1][1] + words[j - 1][3]
                top = min(w[2] for w in words[i:j])
                bottom = max(w[2] + w[4] for w in words[i:j])
                line = " ".join(w[0] for w in words)
                hits.append(
                    (round((left + right) / 2), round((top + bottom) / 2), line)
                )
    return hits


def _asks_for_secret(lines: list[list[list[Any]]]) -> bool:
    return any(_SECRET_TEXT.search(" ".join(w[0] for w in words)) for words in lines)


# -- AT-SPI2 accessibility tree ----------------------------------------------------


_SYSTEM_DIST_PACKAGES = "/usr/lib/python3/dist-packages"


def _try_import_atspi() -> tuple[str, Any]:
    try:
        import pyatspi  # type: ignore[import-not-found]

        return "pyatspi", pyatspi
    except Exception:  # noqa: BLE001
        pass
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # type: ignore[import-not-found]

        return "gi.repository.Atspi", Atspi
    except Exception:  # noqa: BLE001
        return "", None


def _load_atspi() -> tuple[str, Any]:
    """Load pyatspi or gi.repository.Atspi if available; never raises."""
    import sys

    kind, mod = _try_import_atspi()
    if kind:
        return kind, mod
    # Ubuntu installs python3-pyatspi / python3-gi under /usr/lib/python3/dist-packages,
    # which isolated uv/venv environments do not include by default.
    if (
        sys.platform.startswith("linux")
        and os.path.isdir(_SYSTEM_DIST_PACKAGES)
        and _SYSTEM_DIST_PACKAGES not in sys.path
    ):
        sys.path.append(_SYSTEM_DIST_PACKAGES)
        kind, mod = _try_import_atspi()
        if kind:
            return kind, mod
        sys.path.remove(_SYSTEM_DIST_PACKAGES)
    return "", None


def atspi_available() -> bool:
    kind, _mod = _load_atspi()
    return bool(kind)


def _atspi_role_name(node: Any) -> str:
    try:
        if hasattr(node, "getRoleName"):
            return str(node.getRoleName() or "").strip().lower()
        if hasattr(node, "get_role_name"):
            return str(node.get_role_name() or "").strip().lower()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _atspi_name(node: Any) -> str:
    try:
        if hasattr(node, "name"):
            return str(node.name or "").strip()
        if hasattr(node, "get_name"):
            return str(node.get_name() or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _atspi_children(node: Any) -> list[Any]:
    try:
        if hasattr(node, "get_child_count") and hasattr(node, "get_child_at_index"):
            count = min(int(node.get_child_count()), 120)
            return [node.get_child_at_index(i) for i in range(count)]
        return list(node)
    except Exception:  # noqa: BLE001
        return []


def _atspi_rect(node: Any) -> tuple[int, int, int, int] | None:
    try:
        comp = (
            node.queryComponent()
            if hasattr(node, "queryComponent")
            else (
                node.get_component_iface()
                if hasattr(node, "get_component_iface")
                else None
            )
        )
        if comp is None:
            return None
        if hasattr(comp, "getExtents"):
            ext = comp.getExtents(0)
            return int(ext.x), int(ext.y), int(ext.width), int(ext.height)
        if hasattr(comp, "get_extents"):
            ext = comp.get_extents(0)
            return int(ext.x), int(ext.y), int(ext.width), int(ext.height)
    except Exception:  # noqa: BLE001
        return None
    return None


def _atspi_pid(app_node: Any) -> int:
    try:
        if hasattr(app_node, "get_process_id"):
            return int(app_node.get_process_id() or 0)
    except Exception:  # noqa: BLE001
        return 0
    return 0


def _atspi_desktop_apps(kind: str, mod: Any) -> list[Any]:
    try:
        if kind == "pyatspi":
            return _atspi_children(mod.Registry.getDesktop(0))
        if kind == "gi.repository.Atspi":
            return _atspi_children(mod.get_desktop(0))
    except Exception:  # noqa: BLE001
        logger.debug("AT-SPI2 desktop enumeration failed", exc_info=True)
    return []


def _find_atspi_window(win: WindowInfo, kind: str, mod: Any) -> Any | None:
    apps = _atspi_desktop_apps(kind, mod)
    want_title = win.title.lower().strip()
    fallback = None
    for app in apps:
        if app is None:
            continue
        pid_match = win.pid > 0 and _atspi_pid(app) == win.pid
        for frame in _atspi_children(app):
            if frame is None:
                continue
            fname = _atspi_name(frame).lower().strip()
            if pid_match and (not want_title or fname == want_title):
                return frame
            if want_title and fname == want_title:
                return frame
            if want_title and (want_title in fname or (fname and fname in want_title)):
                fallback = fallback or frame
        if pid_match and fallback is None:
            fallback = app
    return fallback


def _walk_atspi_elements(root: Any, *, max_nodes: int = 250) -> list[_El]:
    found: list[_El] = []
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while stack and visited < max_nodes:
        node, depth = stack.pop()
        if node is None or depth > 12:
            continue
        visited += 1
        role = _atspi_role_name(node)
        mapped = _ATSPI_ROLE_MAP.get(role)
        label = _atspi_name(node)
        if (
            mapped
            and mapped in _ACTIONABLE_TYPES
            and (label or role == "password text")
        ):
            rect = _atspi_rect(node)
            if rect is not None:
                rx, ry, rw, rh = rect
                if rw > 0 and rh > 0:
                    found.append(
                        _El(
                            name=label[:80] or mapped,
                            type=mapped,
                            x=rx + rw // 2,
                            y=ry + rh // 2,
                            password=(role == "password text"),
                            w=rw,
                            h=rh,
                            role=role,
                        )
                    )
        children = _atspi_children(node)
        for child in reversed(children):
            stack.append((child, depth + 1))
    return found


def list_elements(win: WindowInfo) -> tuple[list[_El], str]:
    """Return (elements, note) via AT-SPI2 when available, else ([], reason)."""
    kind, mod = _load_atspi()
    if not kind:
        return [], (
            "AT-SPI2 accessibility bindings are not installed "
            "(install python3-pyatspi and gir1.2-atspi-2.0 for named controls)."
        )
    root = _find_atspi_window(win, kind, mod)
    if root is None:
        return [], f"AT-SPI2 did not expose window '{win.title}'."
    elements = _walk_atspi_elements(root)
    if not elements:
        return [], f"AT-SPI2 found no actionable controls in '{win.title}'."
    return elements, ""


def _list_texts(win: WindowInfo, limit: int = 20) -> list[str]:
    kind, mod = _load_atspi()
    if not kind:
        return []
    root = _find_atspi_window(win, kind, mod)
    if root is None:
        return []
    texts: list[str] = []
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while stack and visited < 200 and len(texts) < limit:
        node, depth = stack.pop()
        if node is None or depth > 12:
            continue
        visited += 1
        role = _atspi_role_name(node)
        if _ATSPI_ROLE_MAP.get(role) in _TEXT_READ_TYPES:
            label = _atspi_name(node)
            if label and label not in texts:
                texts.append(label[:100])
        for child in reversed(_atspi_children(node)):
            stack.append((child, depth + 1))
    return texts


def _numbered(win: WindowInfo, n: Any) -> tuple[_El | None, str]:
    shown = _SHOWN.get(win.handle, [])
    if not isinstance(n, int) or not (1 <= n <= len(shown)):
        return None, (
            f"There is no item #{n}. Call desktop_elements to see the numbered list."
        )
    return shown[n - 1], ""


def _find_element(win: WindowInfo, name: str) -> _El | None:
    want = name.lower().strip()
    if not want:
        return None
    elements, _note = list_elements(win)
    pool = elements or _SHOWN.get(win.handle, [])
    exact = partial = None
    for el in pool:
        label = el.name.lower().strip()
        if label == want:
            exact = el
            break
        if want in label and (partial is None or len(label) < len(partial.name)):
            partial = el
    return exact or partial


def _ocr_elements(
    lines: list[list[list[Any]]], left: int, top: int, *, limit: int = 60
) -> list[_El]:
    """Convert OCR bounding boxes into clickable fallback elements."""
    out: list[_El] = []
    for words in lines:
        if not words:
            continue
        label = " ".join(str(w[0]) for w in words).strip()
        if not label:
            continue
        x0 = min(int(w[1]) for w in words)
        y0 = min(int(w[2]) for w in words)
        x1 = max(int(w[1]) + int(w[3]) for w in words)
        y1 = max(int(w[2]) + int(w[4]) for w in words)
        bw = max(1, x1 - x0)
        bh = max(1, y1 - y0)
        out.append(
            _El(
                name=label[:60],
                type="Text",
                x=left + x0 + bw // 2,
                y=top + y0 + bh // 2,
                password=bool(_SECRET_FIELD.search(label)),
                w=bw,
                h=bh,
                role="ocr",
            )
        )
        if len(out) >= limit:
            break
    return out


def _read_window_ocr(
    win: WindowInfo,
) -> tuple[list[list[list[Any]]] | None, int, int, str]:
    """Capture *win* and run OCR; returns (lines_or_none, left, top, note)."""
    try:
        shot = capture_window(win.handle)
    except DesktopBackendError as exc:
        return None, 0, 0, exc.format()
    lines = ocr_png_bytes(shot["bytes"])
    if lines is None:
        return (
            None,
            0,
            0,
            "Local OCR is unavailable because `tesseract` is not installed. "
            "Install `tesseract-ocr` for visual targeting and secret checks.",
        )
    box = shot.get("box") or (0, 0, 0, 0)
    return lines, box[0], box[1], ""


def observe_window(app: str = "", *, include_ocr: bool = False) -> dict[str, Any]:
    """Observe a window using AT-SPI2 controls and optional screenshot OCR."""
    win = _window(app)
    if win is None:
        raise DesktopBackendError(
            f"I can't see a window for {app or 'the active app'}. Is it open?",
            code="window_not_found",
        )
    elements, note = list_elements(win)
    _SHOWN[win.handle] = elements
    page: dict[str, Any] = {
        "window": win.title,
        "elements": [f"#{i} {e.type} {e.name[:60]}" for i, e in enumerate(elements, 1)],
    }
    texts = _list_texts(win)
    if texts:
        page["text"] = texts
    notes = [note] if note else []
    if include_ocr or not elements:
        ocr_lines, lx, ly, ocr_note = _read_window_ocr(win)
        if ocr_lines:
            ocr_text = [" ".join(w[0] for w in row)[:100] for row in ocr_lines[:60]]
            page["ocr_text"] = ocr_text
            if not elements:
                ocr_els = _ocr_elements(ocr_lines, lx, ly)
                if ocr_els:
                    _SHOWN[win.handle] = ocr_els
                    page["elements"] = [
                        f"#{i} {e.type} {e.name[:60]}"
                        for i, e in enumerate(ocr_els, 1)
                    ]
                    notes.append("Using OCR visual elements.")
        elif ocr_note and not elements:
            notes.append(ocr_note)
    if notes:
        page["note"] = " ".join(notes)
    return {"page": page}


def _spot(
    win: WindowInfo, target: str, nth: Any = None
) -> tuple[int, int, str] | str | dict[str, Any]:
    """Locate *target* via AT-SPI2 exact match first, then local screenshot OCR."""
    el = _find_element(win, target)
    if el is not None:
        return el.x, el.y, el.name
    lines, left, top, note = _read_window_ocr(win)
    if lines is None:
        return note or f"I couldn't inspect “{target}” in {win.title}."
    if _asks_for_secret(lines):
        return (
            "A password or secret label is on screen, so I won't act by sight. "
            "Click it yourself."
        )
    hits = _find_ocr_hits(lines, target)
    if not hits:
        return f"I looked but couldn't see “{target}” in {win.title}."
    if isinstance(nth, int) and 1 <= nth <= len(hits):
        hits = [hits[nth - 1]]
    if len(hits) > 1:
        return {
            "untrusted": "the window",
            "data": {
                "problem": (
                    f"“{target}” is written {len(hits)} times. Call again with nth."
                ),
                "lines, top to bottom": [h[2][:60] for h in hits],
            },
        }
    x, y, line = hits[0]
    return left + x, top + y, line


def _enter_sends(win: WindowInfo) -> str:
    elements, _note = list_elements(win)
    send = next(
        (
            e.name
            for e in elements
            if e.type not in _TEXT_BOXES and _OUTBOUND.search(e.name)
        ),
        "",
    )
    return f"the “{send[:40]}” button" if send else ""


def shown_name(app: str, n: Any) -> str:
    """The name of item #n as last listed for *app* (for logs and tests)."""
    try:
        win = _window(app)
    except DesktopBackendError:
        return ""
    shown = _SHOWN.get(win.handle, []) if win else []
    return shown[n - 1].name if isinstance(n, int) and 1 <= n <= len(shown) else ""


# -- tool entry points -------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    """Execute or prepare a desktop_* tool call on Linux X11."""
    try:
        _ensure_x11_ready()
    except DesktopBackendError as exc:
        return exc.format()

    app = str(args.get("app", "") or "")
    try:
        if name == "desktop_keys":
            combo = str(args.get("keys", "")).strip().lower().replace(" ", "")
            if _risky_combo(combo):
                win = _window(app)
                return {
                    "confirm": (
                        f"I'm about to press {combo} in "
                        f"{app or 'the active window'}. That can close or delete "
                        "things. Say yes to press it, or cancel."
                    ),
                    "action": "keys",
                    "args": {"keys": combo, "app": app, **_bind(win)},
                }
            if combo in _SUBMIT_KEYS:
                win = _window(app)
                if _is_terminal(win):
                    return {
                        "confirm": (
                            f"I'm about to press {combo} in {win.title}. That runs "
                            "the command typed there. Say yes to run it, or cancel."
                        ),
                        "action": "keys",
                        "args": {"keys": combo, "app": app, **_bind(win)},
                    }
                why = _enter_sends(win) if win is not None else ""
                if why:
                    return {
                        "confirm": (
                            f"I'm about to press {combo} in {win.title}. With {why} "
                            "there, that may send, post or submit what's typed. "
                            "Say yes to press it, or cancel."
                        ),
                        "action": "keys",
                        "args": {"keys": combo, "app": app, **_bind(win)},
                    }
            return execute("keys", {"keys": combo, "app": app})

        win = _window(app)
        if win is None:
            return f"I can't see a window for {app or 'the active app'}. Is it open?"

        if name == "desktop_elements":
            return observe_window(app, include_ocr=False)

        if name == "desktop_click":
            if args.get("id") is not None:
                ctrl, why = _numbered(win, args["id"])
                if ctrl is None:
                    return why
                target = ctrl.name
            else:
                target = str(args.get("name", "")).strip()[:100]
                ctrl = _find_element(win, target) if target else None
            if ctrl is None:
                return (
                    f"I couldn't find “{target}” in {win.title}. Try desktop_elements "
                    "to see what's there, or desktop_point to find it by sight."
                )
            payload = {
                "name": ctrl.name,
                "app": app,
                "double": bool(args.get("double")),
                "right": bool(args.get("right")),
            }
            if ctrl.type not in _TEXT_BOXES and _RISKY.search(ctrl.name or target):
                return {
                    "confirm": (
                        f"I'm about to click “{ctrl.name}” in {win.title}. "
                        "That may delete, send, buy, install or change something. "
                        "Say yes to click it, or cancel."
                    ),
                    "action": "click",
                    "args": {**payload, **_bind(win)},
                }
            aim(ctrl)
            return execute("click", {**payload, "at": [ctrl.x, ctrl.y]})

        if name == "desktop_point":
            target = str(args.get("target", "")).strip()[:200]
            if not target:
                return "Say what to click."
            spot = _spot(win, target, args.get("nth"))
            if not isinstance(spot, tuple):
                return spot
            x, y, written = spot
            payload = {
                "name": target,
                "app": app,
                "double": bool(args.get("double")),
                "right": bool(args.get("right")),
            }
            if _RISKY.search(written or target):
                return {
                    "confirm": (
                        f"I'm about to click “{written}” in {win.title}. "
                        "That may delete, send, buy, install or change something. "
                        "Say yes to click it, or cancel."
                    ),
                    "action": "click",
                    "args": {**payload, "find": target, "seen": written, **_bind(win)},
                }
            return execute("click", {**payload, "at": [x, y]})

        if name == "desktop_scroll":
            direction = str(args.get("direction", "down")).strip().lower()
            steps = int(args.get("steps", 3) or 3)
            over = str(args.get("over", "") or "").strip()
            sx = sy = None
            if over:
                spot = _spot(win, over, args.get("nth"))
                if not isinstance(spot, tuple):
                    return spot
                sx, sy = spot[0], spot[1]
            elif win.w > 0 and win.h > 0:
                sx, sy = win.x + win.w // 2, win.y + win.h // 2
            focus(win.handle)
            scroll(direction, steps=steps, x=sx, y=sy)
            return f"Scrolled {direction} in {win.title}."

        if name == "desktop_drag":
            src = str(args.get("source", "")).strip()[:120]
            dst = str(args.get("target", "")).strip()[:120]
            if not src or not dst:
                return "Say what to drag and where to drop it."
            s_spot = _spot(win, src, args.get("source_nth"))
            if not isinstance(s_spot, tuple):
                return s_spot
            t_spot = _spot(win, dst, args.get("target_nth"))
            if not isinstance(t_spot, tuple):
                return t_spot
            seen = [s_spot[2], t_spot[2]]
            if any(
                _RISKY.search(t) or _DROP_RISKY.search(t)
                for t in (src, dst, seen[0], seen[1])
            ):
                return {
                    "confirm": (
                        f"I'm about to drag “{src}” onto “{dst}” in {win.title}. "
                        "That may delete, send or move something. "
                        "Say yes to drag it, or cancel."
                    ),
                    "action": "drag",
                    "args": {
                        "app": app,
                        "source": src,
                        "target": dst,
                        "source_nth": args.get("source_nth"),
                        "target_nth": args.get("target_nth"),
                        "seen": seen,
                        **_bind(win),
                    },
                }
            return execute(
                "drag",
                {
                    "app": app,
                    "source": src,
                    "target": dst,
                    "source_at": [s_spot[0], s_spot[1]],
                    "target_at": [t_spot[0], t_spot[1]],
                    "seen": seen,
                },
            )

        if name == "desktop_type":
            text = str(args.get("text", ""))[:2000]
            field = str(args.get("field", "") or "").strip()
            if _SECRET_FIELD.search(field):
                return (
                    "I don't type passwords, PINs, codes or card numbers. "
                    "Please type that yourself."
                )
            ctrl: _El | None = None
            if args.get("id") is not None:
                ctrl, why = _numbered(win, args["id"])
                if ctrl is None:
                    return why
                field = ctrl.name
            elif field:
                ctrl = _find_element(win, field)
            if field:
                if ctrl is None:
                    return f"I couldn't find a field called {field} in {win.title}."
                if ctrl.password:
                    return (
                        "That's a password field, so I won't type into it. "
                        "Please type it yourself."
                    )
                focus(win.handle)
                aim(ctrl)
                click_at(ctrl.x, ctrl.y)
            elif not focus(win.handle):
                return f"X11 wouldn't let me focus {win.title}."
            items, _note = list_elements(win)
            if any(e.password for e in items):
                return (
                    "A password field is on screen, so I won't type. "
                    "Please type it yourself."
                )
            if not any(e.type in _TEXT_BOXES for e in items):
                lines, _lx, _ly, ocr_note = _read_window_ocr(win)
                if lines is None:
                    return (
                        "I can't rule out a password field in this window, so I won't "
                        f"type. {ocr_note}".strip()
                    )
                if _asks_for_secret(lines):
                    return (
                        "A password or secret label is on screen, so I won't type. "
                        "Please type it yourself."
                    )
            if "\n" in text and _is_terminal(win):
                return (
                    "I won't run commands by typing a line break into a terminal. "
                    "Type one line, then press enter."
                )
            newline = "shift+enter" if "\n" in text and _enter_sends(win) else "enter"
            type_text(text, newline=newline)
            return f"Typed into {field or win.title}."
    except (DesktopBackendError, ValueError) as exc:
        return exc.format() if isinstance(exc, DesktopBackendError) else str(exc)

    return f"Unknown desktop tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    """Run a prepared or already-validated desktop action on Linux X11."""
    try:
        _ensure_x11_ready()
        if "window_id" in args:  # approved: only for the window that was shown
            win = _window_info(int(args["window_id"]))
            if win is None or win.title != args.get("window_title"):
                return _CHANGED
            if not focus(win.handle):
                return f"X11 wouldn't let me focus {win.title}."
        else:
            win = _window(str(args.get("app", "") or ""))
        if action == "keys":
            if win is not None and not focus(win.handle):
                return f"X11 wouldn't let me focus {win.title}."
            press(args["keys"])
            return f"Pressed {args['keys']}" + (
                f" in {win.title}." if win is not None else "."
            )
        if action == "drag":
            if win is None:
                return "That window is gone."
            s_at = args.get("source_at")
            t_at = args.get("target_at")
            if not s_at or not t_at:
                s_spot = _spot(win, args["source"], args.get("source_nth"))
                t_spot = _spot(win, args["target"], args.get("target_nth"))
                if (
                    not isinstance(s_spot, tuple)
                    or not isinstance(t_spot, tuple)
                    or [s_spot[2], t_spot[2]] != args.get("seen")
                ):
                    return _CHANGED
                s_at, t_at = s_spot[:2], t_spot[:2]
            focus(win.handle)
            drag((int(s_at[0]), int(s_at[1])), (int(t_at[0]), int(t_at[1])))
            return f"Dragged “{args['source']}” onto “{args['target']}” in {win.title}."
        if action == "click":
            if win is None:
                return "That window is gone."
            if args.get("find"):
                spot = _spot(win, args["find"], args.get("nth"))
                if not isinstance(spot, tuple) or spot[2] != args.get("seen"):
                    return _CHANGED
                args = {**args, "at": [spot[0], spot[1]]}
            if args.get("at"):
                cx, cy = int(args["at"][0]), int(args["at"][1])
                label = str(args.get("name", ""))
            else:
                ctrl = _find_element(win, str(args.get("name", "")))
                approved = str(args.get("name", "")).strip().lower()
                if "window_id" in args and ctrl and ctrl.name.lower() != approved:
                    ctrl = None  # "Delete" must never become "Delete all"
                if ctrl is None:
                    return f"“{args['name']}” is no longer there."
                cx, cy, label = ctrl.x, ctrl.y, ctrl.name
            has_atspi = atspi_available()
            before_names = (
                [e.name for e in list_elements(win)[0]]
                if (not GLIDE and has_atspi)
                else []
            )
            focus(win.handle)
            before_active = active_window() if not GLIDE else None
            baseline_wid = (
                before_active.handle if before_active is not None else win.handle
            )
            click_at(
                cx,
                cy,
                double=bool(args.get("double")),
                right=bool(args.get("right")),
            )
            if GLIDE:
                return f"Clicked “{label}” in {win.title}."
            new_win: WindowInfo | None = None
            changed = False
            for _ in range(3):
                _SLEEP(0.25)
                cur = active_window()
                if cur is not None and cur.handle != baseline_wid:
                    new_win = cur
                    break
                if has_atspi:
                    changed = [e.name for e in list_elements(win)[0]] != before_names
                    if changed:
                        break
            if new_win is not None:
                return (
                    f"Clicked “{label}”; window “{new_win.title}” opened or focused. "
                    "If you didn't ask for that, close it with desktop_keys esc."
                )
            if not has_atspi:
                return (
                    f"Clicked “{label}” in {win.title} "
                    "(UI change verification unavailable without AT-SPI2)."
                )
            return f"Clicked “{label}” in {win.title}" + (
                "; the page changed. If that was all the user asked, stop and say so."
                if changed
                else ", but nothing on the page changed."
            )
    except (DesktopBackendError, ValueError) as exc:
        return exc.format() if isinstance(exc, DesktopBackendError) else str(exc)
    return f"Unknown desktop action {action}"
