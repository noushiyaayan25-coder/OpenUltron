"""Linux desktop session detection and capability checks for Pilot Mode.

Targets X11 as the primary Linux desktop automation backend while detecting
Wayland (including XWayland), headless, and unsupported sessions honestly.
Pure stdlib with injectable probes so it can run without optional desktop
packages and is easy to unit test on any platform.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from collections.abc import Callable, Mapping
from typing import Any

SESSION_X11 = "x11"
SESSION_WAYLAND = "wayland"
SESSION_HEADLESS = "headless"
SESSION_UNKNOWN = "unknown"
SESSION_WINDOWS = "windows"
SESSION_MACOS = "macos"

_REQUIRED_X11_CAPS = ("input_control", "window_management")
_OPTIONAL_X11_CAPS = (
    "accessibility_tree",
    "screenshot",
    "ocr",
    "cursor_tracking",
    "clipboard",
    "global_esc_watch",
)


def _default_has_module(name: str) -> bool:
    """Safely check if a Python module (including dotted names) is importable."""
    parts = name.split(".")
    for i in range(1, len(parts) + 1):
        dotted = ".".join(parts[:i])
        try:
            if importlib.util.find_spec(dotted) is not None:
                continue
        except (ImportError, ModuleNotFoundError, ValueError):
            pass
        # Ubuntu apt installs python3-pyatspi / python3-gi under /usr/lib/python3/dist-packages.
        if (
            sys.platform.startswith("linux")
            and name in ("pyatspi", "gi.repository.Atspi")
            and os.path.isdir("/usr/lib/python3/dist-packages")
        ):
            extra = "/usr/lib/python3/dist-packages"
            added = False
            if extra not in sys.path:
                sys.path.append(extra)
                added = True
            try:
                if importlib.util.find_spec(dotted) is not None:
                    continue
            except (ImportError, ModuleNotFoundError, ValueError):
                pass
            finally:
                if added and extra in sys.path:
                    sys.path.remove(extra)
        return False
    return True


def _cap(
    *,
    supported: bool,
    available: bool,
    backend: str = "",
    status: str | None = None,
    reason: str = "",
    hint: str = "",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status is None:
        if not supported:
            status = "unsupported"
        elif available:
            status = "ok"
        else:
            status = "missing"
    entry: dict[str, Any] = {
        "supported": supported,
        "available": available,
        "backend": backend,
        "status": status,
        "reason": reason,
        "hint": hint,
    }
    if details:
        entry["details"] = details
    return entry


def detect_session(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Detect the OS and Linux graphical session type without side effects."""
    plat = sys.platform if platform is None else platform
    environ = os.environ if env is None else env

    if plat == "win32":
        return {
            "platform": plat,
            "session_type": SESSION_WINDOWS,
            "xdg_session_type": "",
            "desktop_env": "",
            "has_display": True,
            "has_wayland_display": False,
            "display": "",
            "wayland_display": "",
            "xwayland": False,
        }

    if plat == "darwin":
        return {
            "platform": plat,
            "session_type": SESSION_MACOS,
            "xdg_session_type": "",
            "desktop_env": "",
            "has_display": True,
            "has_wayland_display": False,
            "display": "",
            "wayland_display": "",
            "xwayland": False,
        }

    xdg_type = environ.get("XDG_SESSION_TYPE", "").strip().lower()
    display = environ.get("DISPLAY", "").strip()
    wayland_display = environ.get("WAYLAND_DISPLAY", "").strip()
    desktop_env = environ.get("XDG_CURRENT_DESKTOP", "").strip()
    has_display = bool(display)
    has_wayland = bool(wayland_display)
    xwayland = False

    if plat.startswith("linux"):
        if has_wayland or xdg_type == SESSION_WAYLAND:
            session_type = SESSION_WAYLAND
            xwayland = has_display
        elif has_display or xdg_type == SESSION_X11:
            session_type = SESSION_X11
        elif xdg_type in ("", "tty", "unspecified"):
            session_type = SESSION_HEADLESS
        else:
            session_type = SESSION_UNKNOWN
    else:
        session_type = SESSION_UNKNOWN

    return {
        "platform": plat,
        "session_type": session_type,
        "xdg_session_type": xdg_type,
        "desktop_env": desktop_env,
        "has_display": has_display,
        "has_wayland_display": has_wayland,
        "display": display,
        "wayland_display": wayland_display,
        "xwayland": xwayland,
    }


def _find_first(which: Callable[[str], str | None], candidates: tuple[str, ...]) -> str:
    for name in candidates:
        if which(name):
            return name
    return ""


def _probe_x11_capabilities(
    session: dict[str, Any],
    which: Callable[[str], str | None],
    has_module: Callable[[str], bool],
) -> dict[str, dict[str, Any]]:
    has_display = session["has_display"]
    xdotool = which("xdotool")
    wmctrl = which("wmctrl")
    xprop = which("xprop")
    xwininfo = which("xwininfo")

    if not has_display:
        no_display_reason = "DISPLAY is not set, so X11 desktop tools cannot connect."
        no_display_hint = (
            "Run Ultron inside an active X11 graphical session (with DISPLAY set)."
        )
        input_cap = _cap(
            supported=True,
            available=False,
            backend="xdotool" if xdotool else "",
            reason=no_display_reason,
            hint=no_display_hint,
        )
        window_cap = _cap(
            supported=True,
            available=False,
            backend="xdotool" if xdotool else "",
            reason=no_display_reason,
            hint=no_display_hint,
        )
        cursor_cap = _cap(
            supported=True,
            available=False,
            backend="xdotool" if xdotool else "",
            reason=no_display_reason,
            hint=no_display_hint,
        )
    else:
        input_cap = (
            _cap(
                supported=True,
                available=True,
                backend="xdotool",
                reason="xdotool can drive mouse and keyboard events on X11.",
            )
            if xdotool
            else _cap(
                supported=True,
                available=False,
                reason="xdotool is not installed.",
                hint="Install xdotool (e.g. `sudo apt install xdotool`).",
            )
        )
        extras = [
            name
            for name, found in (
                ("wmctrl", wmctrl),
                ("xprop", xprop),
                ("xwininfo", xwininfo),
            )
            if found
        ]
        window_cap = (
            _cap(
                supported=True,
                available=True,
                backend="xdotool",
                reason="X11 window listing and focus are available via xdotool.",
                details={"extras": extras} if extras else None,
            )
            if xdotool
            else _cap(
                supported=True,
                available=False,
                reason="xdotool is required for X11 window listing and focus.",
                hint="Install xdotool (e.g. `sudo apt install xdotool`).",
                details={"extras": extras} if extras else None,
            )
        )
        cursor_cap = (
            _cap(
                supported=True,
                available=True,
                backend="xdotool",
                reason=(
                    "Pointer coordinates are readable via `xdotool getmouselocation`."
                ),
            )
            if xdotool
            else _cap(
                supported=True,
                available=False,
                reason="xdotool is required to read X11 pointer position.",
                hint="Install xdotool (e.g. `sudo apt install xdotool`).",
            )
        )

    atspi_backend = (
        "pyatspi"
        if has_module("pyatspi")
        else ("gi.repository.Atspi" if has_module("gi.repository.Atspi") else "")
    )
    accessibility_cap = (
        _cap(
            supported=True,
            available=True,
            backend=atspi_backend,
            reason=f"AT-SPI2 accessibility tree is available via {atspi_backend}.",
        )
        if atspi_backend
        else _cap(
            supported=True,
            available=False,
            reason="AT-SPI2 Python bindings are not installed.",
            hint=(
                "Install AT-SPI2 bindings for named control inspection "
                "(e.g. `sudo apt install python3-pyatspi gir1.2-atspi-2.0`)."
            ),
        )
    )

    shot_tool = _find_first(which, ("scrot", "import"))
    shot_backend = shot_tool or ("mss" if has_module("mss") else "")
    if not has_display:
        screenshot_cap = _cap(
            supported=True,
            available=False,
            backend=shot_backend,
            reason="DISPLAY is not set, so X11 screenshots cannot be captured.",
            hint="Run Ultron inside an active X11 graphical session.",
        )
    elif shot_backend:
        screenshot_cap = _cap(
            supported=True,
            available=True,
            backend=shot_backend,
            reason=f"X11 window screenshots are available via {shot_backend}.",
        )
    else:
        screenshot_cap = _cap(
            supported=True,
            available=False,
            reason=(
                "No X11 screenshot tool (scrot, ImageMagick import, or mss) was found."
            ),
            hint=(
                "Install `scrot` (e.g. `sudo apt install scrot`) "
                "or Python package `mss`."
            ),
        )

    tesseract = which("tesseract")
    ocr_cap = (
        _cap(
            supported=True,
            available=True,
            backend="tesseract",
            reason="Local OCR is available via tesseract.",
        )
        if tesseract
        else _cap(
            supported=True,
            available=False,
            reason=(
                "tesseract is not installed, so local OCR and visual password "
                "checks are unavailable."
            ),
            hint="Install tesseract (e.g. `sudo apt install tesseract-ocr`).",
        )
    )

    clip_tool = _find_first(which, ("xclip", "xsel"))
    clipboard_cap = (
        _cap(
            supported=True,
            available=True,
            backend=clip_tool,
            reason=f"X11 clipboard helper is available via {clip_tool}.",
        )
        if clip_tool
        else _cap(
            supported=True,
            available=False,
            reason="Neither xclip nor xsel is installed.",
            hint=(
                "Install `xclip` (e.g. `sudo apt install xclip`) for clipboard support."
            ),
        )
    )

    has_xlib = has_module("Xlib")
    esc_cap = (
        _cap(
            supported=True,
            available=True,
            backend="python-xlib",
            reason="python-xlib is installed for X11 keyboard state inspection.",
        )
        if has_xlib
        else _cap(
            supported=True,
            available=False,
            reason=(
                "python-xlib is not installed; global double-Esc kill switch "
                "is unavailable."
            ),
            hint=(
                "Use the HUD Stop button or `pilot_mode.stop_run()` to cancel runs, "
                "or install `python-xlib` once X11 Esc watching is enabled."
            ),
        )
    )

    return {
        "input_control": input_cap,
        "window_management": window_cap,
        "cursor_tracking": cursor_cap,
        "accessibility_tree": accessibility_cap,
        "screenshot": screenshot_cap,
        "ocr": ocr_cap,
        "clipboard": clipboard_cap,
        "global_esc_watch": esc_cap,
    }


def _probe_wayland_capabilities(
    session: dict[str, Any],
    which: Callable[[str], str | None],
    has_module: Callable[[str], bool],
    path_exists: Callable[[str], bool],
) -> dict[str, dict[str, Any]]:
    xwayland = session["xwayland"]
    base_hint = "Switch to an X11 desktop session for full Pilot Mode support." + (
        " XWayland is present, so only X11 tools could inspect XWayland windows, "
        "not native Wayland apps."
        if xwayland
        else ""
    )
    ydotool = which("ydotool")
    wtype = which("wtype")
    uinput = path_exists("/dev/uinput")
    grim = which("grim")
    wl_copy = which("wl-copy")
    wl_paste = which("wl-paste")
    tesseract = which("tesseract")
    atspi_backend = (
        "pyatspi"
        if has_module("pyatspi")
        else ("gi.repository.Atspi" if has_module("gi.repository.Atspi") else "")
    )
    input_tools = [t for t, ok in (("ydotool", ydotool), ("wtype", wtype)) if ok]

    return {
        "input_control": _cap(
            supported=False,
            available=False,
            backend=input_tools[0] if input_tools else "",
            reason=(
                "Native Wayland input injection is not supported yet in Pilot Mode; "
                "Wayland compositors restrict global synthetic input."
            ),
            hint=base_hint,
            details={
                "detected_tools": input_tools,
                "uinput_present": uinput,
                "xwayland": xwayland,
            },
        ),
        "window_management": _cap(
            supported=False,
            available=False,
            reason=(
                "Global window listing and focus control are not supported on Wayland; "
                "compositors isolate window state from ordinary clients."
            ),
            hint=base_hint,
        ),
        "cursor_tracking": _cap(
            supported=False,
            available=False,
            reason=(
                "Global pointer tracking is not supported on Wayland, so mouse-move "
                "stop detection is unavailable."
            ),
            hint=base_hint,
        ),
        "accessibility_tree": _cap(
            supported=False,
            available=bool(atspi_backend),
            backend=atspi_backend,
            reason=(
                "AT-SPI2 is present, but Wayland Pilot Mode execution "
                "is not yet supported."
                if atspi_backend
                else (
                    "AT-SPI2 bindings are not installed, and Wayland Pilot Mode "
                    "is not yet supported."
                )
            ),
            hint=base_hint,
        ),
        "screenshot": _cap(
            supported=False,
            available=bool(grim),
            backend="grim" if grim else "",
            reason=(
                "grim is installed, but Wayland screenshot capture is "
                "compositor-dependent (not supported for GNOME/KDE without "
                "XDG Desktop Portal)."
                if grim
                else "Wayland screenshot capture is not supported yet in Pilot Mode."
            ),
            hint=base_hint,
        ),
        "ocr": _cap(
            supported=True,
            available=bool(tesseract),
            backend="tesseract" if tesseract else "",
            reason=(
                "tesseract is installed for local OCR."
                if tesseract
                else "tesseract is not installed."
            ),
            hint=""
            if tesseract
            else "Install tesseract (e.g. `sudo apt install tesseract-ocr`).",
        ),
        "clipboard": _cap(
            supported=bool(wl_copy and wl_paste),
            available=bool(wl_copy and wl_paste),
            backend="wl-clipboard" if (wl_copy and wl_paste) else "",
            reason=(
                "Wayland clipboard tools (wl-copy/wl-paste) are available."
                if (wl_copy and wl_paste)
                else "wl-clipboard (wl-copy/wl-paste) is not installed."
            ),
            hint=""
            if (wl_copy and wl_paste)
            else "Install `wl-clipboard` (e.g. `sudo apt install wl-clipboard`).",
        ),
        "global_esc_watch": _cap(
            supported=False,
            available=False,
            reason=(
                "Passive global keyboard watching (double-Esc stop) is blocked by "
                "Wayland security isolation."
            ),
            hint="Use the HUD Stop button or `pilot_mode.stop_run()` to cancel runs.",
        ),
    }


def _unsupported_caps(reason: str, hint: str) -> dict[str, dict[str, Any]]:
    names = (*_REQUIRED_X11_CAPS, *_OPTIONAL_X11_CAPS)
    return {
        name: _cap(supported=False, available=False, reason=reason, hint=hint)
        for name in names
    }


def probe_capabilities(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    has_module: Callable[[str], bool] | None = None,
    path_exists: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Inspect OS, display session, and Pilot Mode desktop capabilities."""
    session = detect_session(platform=platform, env=env)
    which_fn = shutil.which if which is None else which
    mod_fn = _default_has_module if has_module is None else has_module
    exists_fn = os.path.exists if path_exists is None else path_exists

    session_type = session["session_type"]

    if session_type == SESSION_WINDOWS:
        return {
            **session,
            "desktop_backend": "win32",
            "supported": True,
            "partial": False,
            "required_missing": [],
            "optional_missing": [],
            "capabilities": {},
            "summary": "Windows UI Automation desktop backend is supported.",
            "hint": "",
        }

    if session_type == SESSION_X11:
        caps = _probe_x11_capabilities(session, which_fn, mod_fn)
        required_missing = [
            name for name in _REQUIRED_X11_CAPS if not caps[name]["available"]
        ]
        if not session["has_display"]:
            required_missing.insert(0, "display")
        optional_missing = [
            name for name in _OPTIONAL_X11_CAPS if not caps[name]["available"]
        ]
        supported = not required_missing
        partial = supported and bool(optional_missing)
        if not session["has_display"]:
            summary = "X11 session detected, but DISPLAY is not set."
            hint = (
                "Start Ultron inside an active X11 graphical session "
                "(with DISPLAY set)."
            )
        elif required_missing:
            summary = (
                "X11 desktop control is missing required tools: "
                + ", ".join(required_missing)
                + "."
            )
            hint = "Install xdotool (e.g. `sudo apt install xdotool`)."
        elif partial:
            summary = (
                "X11 Pilot Mode core is ready; optional capabilities missing: "
                + ", ".join(optional_missing)
                + "."
            )
            hint = (
                "For named controls and visual OCR, install "
                "python3-pyatspi, scrot, and tesseract-ocr."
            )
        else:
            summary = "X11 Pilot Mode desktop capabilities are ready."
            hint = ""
        return {
            **session,
            "desktop_backend": "x11",
            "supported": supported,
            "partial": partial,
            "required_missing": required_missing,
            "optional_missing": optional_missing,
            "capabilities": caps,
            "summary": summary,
            "hint": hint,
        }

    if session_type == SESSION_WAYLAND:
        caps = _probe_wayland_capabilities(session, which_fn, mod_fn, exists_fn)
        xwayland_note = " (XWayland detected)" if session["xwayland"] else ""
        summary = (
            f"Wayland session detected{xwayland_note}; "
            "native Wayland Pilot Mode desktop control is not supported yet."
        )
        hint = "Log into an X11 session for Pilot Mode desktop automation."
        return {
            **session,
            "desktop_backend": "none",
            "supported": False,
            "partial": False,
            "required_missing": list(_REQUIRED_X11_CAPS),
            "optional_missing": [
                name for name in _OPTIONAL_X11_CAPS if not caps[name]["available"]
            ],
            "capabilities": caps,
            "summary": summary,
            "hint": hint,
        }

    if session_type == SESSION_MACOS:
        reason = "Desktop automation backend is not implemented for macOS yet."
        hint = "Pilot Mode desktop control currently supports Windows and Linux X11."
    elif session_type == SESSION_HEADLESS:
        reason = "No graphical desktop session detected (headless Linux)."
        hint = "Start Ultron inside an active X11 desktop session for Pilot Mode."
    else:
        reason = (
            f"Unsupported desktop session '{session_type}' on platform "
            f"'{session['platform']}'."
        )
        hint = "Pilot Mode desktop control currently supports Windows and Linux X11."

    return {
        **session,
        "desktop_backend": "none",
        "supported": False,
        "partial": False,
        "required_missing": list(_REQUIRED_X11_CAPS),
        "optional_missing": [],
        "capabilities": _unsupported_caps(reason, hint),
        "summary": reason,
        "hint": hint,
    }


def is_linux_x11_ready(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    has_module: Callable[[str], bool] | None = None,
    path_exists: Callable[[str], bool] | None = None,
) -> bool:
    """Return True only when running on Linux X11 with required tools and DISPLAY."""
    report = probe_capabilities(
        platform=platform,
        env=env,
        which=which,
        has_module=has_module,
        path_exists=path_exists,
    )
    return (
        report["platform"].startswith("linux")
        and report["session_type"] == SESSION_X11
        and bool(report["supported"])
    )


def unsupported_reason(
    report: dict[str, Any] | None = None,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    has_module: Callable[[str], bool] | None = None,
    path_exists: Callable[[str], bool] | None = None,
) -> str:
    """Return an honest, user-facing explanation when desktop control is unavailable."""
    info = (
        probe_capabilities(
            platform=platform,
            env=env,
            which=which,
            has_module=has_module,
            path_exists=path_exists,
        )
        if report is None
        else report
    )
    if info.get("supported"):
        return ""
    summary = str(
        info.get("summary") or "Desktop control is unavailable on this session."
    )
    hint = str(info.get("hint") or "")
    return f"{summary} {hint}".strip()
