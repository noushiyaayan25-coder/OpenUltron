"""Tests for Linux session detection and honest Pilot Mode capability checks."""

from __future__ import annotations

from ultron.server import linux_desktop_caps as caps


def _which(*present: str):
    names = set(present)
    return lambda tool: f"/usr/bin/{tool}" if tool in names else None


def _mods(*present: str):
    names = set(present)
    return lambda mod: mod in names


def test_windows_stays_supported():
    report = caps.probe_capabilities(platform="win32", env={})
    assert report["session_type"] == caps.SESSION_WINDOWS
    assert report["desktop_backend"] == "win32"
    assert report["supported"] is True
    assert report["partial"] is False
    assert caps.is_linux_x11_ready(platform="win32", env={}) is False
    assert caps.unsupported_reason(report) == ""


def test_macos_reported_unsupported():
    report = caps.probe_capabilities(platform="darwin", env={})
    assert report["session_type"] == caps.SESSION_MACOS
    assert report["desktop_backend"] == "none"
    assert report["supported"] is False
    assert "macOS" in caps.unsupported_reason(report)


def test_linux_x11_full_capabilities_ready():
    env = {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "XFCE"}
    report = caps.probe_capabilities(
        platform="linux",
        env=env,
        which=_which("xdotool", "wmctrl", "xprop", "scrot", "tesseract", "xclip"),
        has_module=_mods("pyatspi", "Xlib"),
    )
    assert report["session_type"] == caps.SESSION_X11
    assert report["desktop_backend"] == "x11"
    assert report["xwayland"] is False
    assert report["supported"] is True
    assert report["partial"] is False
    assert report["required_missing"] == []
    assert report["optional_missing"] == []
    assert report["capabilities"]["window_management"]["details"]["extras"] == [
        "wmctrl",
        "xprop",
    ]
    assert report["capabilities"]["accessibility_tree"]["backend"] == "pyatspi"
    assert report["capabilities"]["screenshot"]["backend"] == "scrot"
    assert report["capabilities"]["ocr"]["backend"] == "tesseract"
    assert report["capabilities"]["clipboard"]["backend"] == "xclip"
    assert report["capabilities"]["global_esc_watch"]["backend"] == "python-xlib"
    assert caps.is_linux_x11_ready(
        platform="linux",
        env=env,
        which=_which("xdotool"),
        has_module=_mods(),
    )


def test_linux_x11_core_only_is_partial():
    report = caps.probe_capabilities(
        platform="linux",
        env={"DISPLAY": ":1"},
        which=_which("xdotool"),
        has_module=_mods(),
    )
    assert report["session_type"] == caps.SESSION_X11
    assert report["supported"] is True
    assert report["partial"] is True
    assert report["required_missing"] == []
    assert "accessibility_tree" in report["optional_missing"]
    assert "screenshot" in report["optional_missing"]
    assert "ocr" in report["optional_missing"]
    assert "global_esc_watch" in report["optional_missing"]
    assert report["capabilities"]["global_esc_watch"]["status"] == "missing"


def test_linux_x11_alternate_optional_backends():
    report = caps.probe_capabilities(
        platform="linux",
        env={"DISPLAY": ":0"},
        which=_which("xdotool", "import", "xsel"),
        has_module=_mods("gi.repository.Atspi", "mss"),
    )
    assert report["capabilities"]["accessibility_tree"]["backend"] == (
        "gi.repository.Atspi"
    )
    assert report["capabilities"]["screenshot"]["backend"] == "import"
    assert report["capabilities"]["clipboard"]["backend"] == "xsel"


def test_linux_x11_mss_screenshot_fallback():
    report = caps.probe_capabilities(
        platform="linux",
        env={"DISPLAY": ":0"},
        which=_which("xdotool"),
        has_module=_mods("mss"),
    )
    assert report["capabilities"]["screenshot"]["available"] is True
    assert report["capabilities"]["screenshot"]["backend"] == "mss"


def test_linux_x11_missing_xdotool_is_not_ready():
    report = caps.probe_capabilities(
        platform="linux",
        env={"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"},
        which=_which("xclip"),
        has_module=_mods(),
    )
    assert report["session_type"] == caps.SESSION_X11
    assert report["desktop_backend"] == "x11"
    assert report["supported"] is False
    assert report["required_missing"] == ["input_control", "window_management"]
    assert "xdotool" in caps.unsupported_reason(report)
    assert not caps.is_linux_x11_ready(
        platform="linux",
        env={"DISPLAY": ":0"},
        which=_which(),
        has_module=_mods(),
    )


def test_linux_x11_without_display_reports_missing_display():
    report = caps.probe_capabilities(
        platform="linux",
        env={"XDG_SESSION_TYPE": "x11"},
        which=_which("xdotool", "scrot"),
        has_module=_mods(),
    )
    assert report["session_type"] == caps.SESSION_X11
    assert report["has_display"] is False
    assert report["supported"] is False
    assert "display" in report["required_missing"]
    assert report["capabilities"]["input_control"]["available"] is False
    assert report["capabilities"]["screenshot"]["available"] is False
    assert "DISPLAY" in caps.unsupported_reason(report)


def test_linux_wayland_without_xwayland_is_honestly_unsupported():
    report = caps.probe_capabilities(
        platform="linux",
        env={
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_SESSION_TYPE": "wayland",
            "XDG_CURRENT_DESKTOP": "GNOME",
        },
        which=_which("ydotool", "wtype", "grim", "tesseract", "wl-copy", "wl-paste"),
        has_module=_mods("pyatspi"),
        path_exists=lambda p: p == "/dev/uinput",
    )
    assert report["session_type"] == caps.SESSION_WAYLAND
    assert report["xwayland"] is False
    assert report["desktop_backend"] == "none"
    assert report["supported"] is False
    assert report["capabilities"]["input_control"]["status"] == "unsupported"
    assert report["capabilities"]["input_control"]["available"] is False
    assert report["capabilities"]["input_control"]["details"]["detected_tools"] == [
        "ydotool",
        "wtype",
    ]
    assert report["capabilities"]["input_control"]["details"]["uinput_present"] is True
    assert report["capabilities"]["window_management"]["status"] == "unsupported"
    assert report["capabilities"]["cursor_tracking"]["status"] == "unsupported"
    assert report["capabilities"]["global_esc_watch"]["status"] == "unsupported"
    assert report["capabilities"]["screenshot"]["available"] is True
    assert report["capabilities"]["screenshot"]["status"] == "unsupported"
    assert report["capabilities"]["accessibility_tree"]["available"] is True
    assert report["capabilities"]["accessibility_tree"]["status"] == "unsupported"
    assert report["capabilities"]["ocr"]["available"] is True
    assert report["capabilities"]["ocr"]["status"] == "ok"
    assert report["capabilities"]["clipboard"]["status"] == "ok"
    reason = caps.unsupported_reason(report)
    assert "Wayland" in reason
    assert "X11" in reason


def test_linux_wayland_with_xwayland_not_mistaken_for_x11():
    env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    report = caps.probe_capabilities(
        platform="linux",
        env=env,
        which=_which("xdotool", "xclip"),
        has_module=_mods(),
    )
    assert report["session_type"] == caps.SESSION_WAYLAND
    assert report["xwayland"] is True
    assert report["supported"] is False
    assert "XWayland" in report["summary"]
    assert not caps.is_linux_x11_ready(
        platform="linux",
        env=env,
        which=_which("xdotool"),
        has_module=_mods(),
    )


def test_linux_wayland_detected_from_xdg_session_type():
    session = caps.detect_session(
        platform="linux",
        env={"XDG_SESSION_TYPE": "wayland"},
    )
    assert session["session_type"] == caps.SESSION_WAYLAND
    assert session["xwayland"] is False


def test_linux_headless_and_unknown_sessions():
    headless = caps.probe_capabilities(
        platform="linux", env={"XDG_SESSION_TYPE": "tty"}
    )
    assert headless["session_type"] == caps.SESSION_HEADLESS
    assert headless["supported"] is False
    assert "headless" in headless["summary"].lower()

    unknown = caps.probe_capabilities(platform="linux", env={"XDG_SESSION_TYPE": "mir"})
    assert unknown["session_type"] == caps.SESSION_UNKNOWN
    assert unknown["supported"] is False


def test_default_module_probe_handles_missing_parent_safely():
    assert caps._default_has_module("nonexistent_parent_xyz.child") is False
    assert caps._default_has_module("json") is True


def test_live_host_probe_returns_valid_schema():
    report = caps.probe_capabilities()
    for key in (
        "platform",
        "session_type",
        "desktop_backend",
        "supported",
        "partial",
        "required_missing",
        "optional_missing",
        "capabilities",
        "summary",
        "hint",
    ):
        assert key in report
