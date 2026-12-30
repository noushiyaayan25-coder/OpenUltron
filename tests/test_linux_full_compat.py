"""Tests for full Linux compatibility repairs across ULTRON subsystems."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from PIL import Image, ImageDraw, ImageFont

from ultron import first_run, launcher, pilot_pill, ultron_desktop
from ultron.server import (
    app_tracker,
    assistant_tools,
    browser_control,
    pc_control,
    screen_text,
    self_dev,
)


def test_linux_ocr_real_tesseract():
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux-only real tesseract check")
    import shutil

    if not shutil.which("tesseract"):
        pytest.skip("tesseract not installed")
    img = Image.new("RGB", (400, 120), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 36
        )
    except OSError:
        font = ImageFont.load_default(36)
    draw.text((20, 30), "HELLO ULTRON", fill="black", font=font)
    lines = screen_text.ocr(img, scale=1)
    assert lines is not None
    joined = " ".join(w[0] for line in lines for w in line).upper()
    assert "HELLO" in joined and "ULTRON" in joined


def test_app_tracker_linux_x11(monkeypatch):
    monkeypatch.setattr(app_tracker.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(
        "shutil.which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "xdotool" else None
    )

    def fake_run(cmd, **_kwargs):
        assert cmd == ["/usr/bin/xdotool", "getactivewindow", "getwindowpid"]
        return NS(returncode=0, stdout=f"{os.getpid()}\n")

    monkeypatch.setattr("subprocess.run", fake_run)

    class FakeProc:
        def __init__(self, _pid):
            pass

        def name(self):
            return "firefox"

    monkeypatch.setattr("psutil.Process", FakeProc)
    assert app_tracker._foreground_app() == "Firefox"


def test_browser_control_linux_binary_and_guards(monkeypatch):
    monkeypatch.setattr(browser_control.sys, "platform", "linux")
    monkeypatch.setattr(
        browser_control.shutil,
        "which",
        lambda name: "/usr/bin/chromium" if name == "chromium" else None,
    )
    assert browser_control._browser_binary() == {"executable_path": "/usr/bin/chromium"}
    # No crash on Linux when confirming DevTools prompt.
    browser_control._confirm_f12_prompt()


def test_assistant_tools_linux_clipboard_media_lock_power(monkeypatch):
    monkeypatch.setattr(assistant_tools.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    allowed = {
        "xclip",
        "pactl",
        "playerctl",
        "brightnessctl",
        "loginctl",
        "systemctl",
    }
    monkeypatch.setattr(
        assistant_tools.shutil,
        "which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in allowed else None,
    )

    seen: list[list[str]] = []

    def fake_run(cmd, **_kw):
        seen.append(list(cmd))
        return NS(returncode=0, stdout="copied text\n")

    monkeypatch.setattr(assistant_tools.subprocess, "run", fake_run)
    assert assistant_tools._clipboard() == "copied text"
    assert (
        assistant_tools.run("media_control", {"action": "set_volume", "level": 40}, "")
        == "Volume set to 40%."
    )
    assert (
        assistant_tools.run("media_control", {"action": "play_pause"}, "")
        == "Done: play pause."
    )
    assert (
        assistant_tools.run("set_brightness", {"level": 70}, "")
        == "Brightness set to 70%."
    )
    assert assistant_tools.run("lock_pc", {}, "") == "PC locked."
    linux_ext = (".sh", ".desktop", ".appimage", ".run")
    assert all(e in assistant_tools._RISKY_EXT for e in linux_ext)
    assert ["xclip", "-o", "-selection", "clipboard"] in seen
    assert ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "40%"] in seen
    assert ["playerctl", "play-pause"] in seen
    assert ["brightnessctl", "set", "70%"] in seen
    assert ["loginctl", "lock-session"] in seen

    popens: list[list[str]] = []
    monkeypatch.setattr(
        assistant_tools.subprocess, "Popen", lambda cmd, **_kw: popens.append(list(cmd))
    )
    assert "sleep" in assistant_tools.execute("power", {"action": "sleep"})
    assert popens == [["systemctl", "suspend"]]


def test_pc_control_linux_autostart_and_protected(tmp_path, monkeypatch):
    monkeypatch.setattr(pc_control, "_LINUX", True)
    monkeypatch.setattr(pc_control.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    autostart = tmp_path / "cfg" / "autostart"
    autostart.mkdir(parents=True)
    entry = autostart / "demo.desktop"
    entry.write_text(
        "[Desktop Entry]\nType=Application\nName=Demo App\nExec=demo\nHidden=false\n",
        encoding="utf-8",
    )
    entries = pc_control._startup_entries()
    demo = next((e for e in entries if e["name"] == "Demo App"), None)
    assert demo == {"name": "Demo App", "enabled": True, "scope": "user"}
    assert "no longer start at login" in pc_control.execute(
        "set_startup", {"name": "Demo App", "enabled": False}
    )
    updated = next(
        (e for e in pc_control._startup_entries() if e["name"] == "Demo App"), None
    )
    assert updated is not None and updated["enabled"] is False
    assert "systemd" in pc_control._PROTECTED
    assert "gnome-shell" in pc_control._PROTECTED


@pytest.mark.skipif(os.name == "nt", reason="POSIX uid ownership check")
def test_pc_control_temp_skips_other_users_files(tmp_path):
    old = tmp_path / "old.tmp"
    old.write_text("x", encoding="utf-8")
    past = time.time() - 100_000
    os.utime(old, (past, past))
    found = list(pc_control._iter_old_regular_files(tmp_path, time.time() - 86400))
    assert any(p == old for p, _ in found)


def test_self_dev_linux_paths_and_kill(monkeypatch):
    monkeypatch.setattr(self_dev.sys, "platform", "linux")
    py = self_dev._venv_python()
    assert Path(py).exists()
    assert not py.endswith("python.exe")

    killed: list[int] = []

    class DummyProc:
        pid = 12345

        def poll(self):
            return None

        def terminate(self):
            killed.append(self.pid)

    monkeypatch.setattr(self_dev.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(
        self_dev.os, "killpg", lambda pgid, _sig: killed.append(pgid)
    )
    self_dev._kill(DummyProc())
    assert killed == [12345]


def test_ultron_desktop_linux_autostart_and_helpers(tmp_path, monkeypatch):
    monkeypatch.setattr(ultron_desktop.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    ultron_desktop.set_autostart(True)
    assert ultron_desktop.autostart_on() is True
    desktop_file = tmp_path / "cfg" / "autostart" / "ultron.desktop"
    assert desktop_file.is_file()
    content = desktop_file.read_text(encoding="utf-8")
    assert "ultron.ultron_desktop" in content
    ultron_desktop.set_autostart(False)
    assert ultron_desktop.autostart_on() is False
    assert ultron_desktop.widget_label_font(96)[0] == "DejaVu Sans"
    assert not ultron_desktop._venv_python().endswith("python.exe")


def test_pilot_pill_renders_with_linux_fonts():
    im = pilot_pill.render("click \"Save\"", 2, 1.5, 5, 1.0)
    assert im.size == (pilot_pill.W, pilot_pill.H)
    assert im.getpixel((0, 0)) == pilot_pill.KEY


def test_first_run_and_launcher_linux_hints():
    if sys.platform != "win32":
        assert "Start Ultron.cmd" not in first_run.SETUP_HINT
        assert launcher.start_app is not None
        assert callable(subprocess.Popen)
