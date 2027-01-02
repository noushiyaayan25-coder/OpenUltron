"""REAL X11 tests: they move the mouse and type. Opt in on a throwaway display:

    ULTRON_X11_TESTS=1 pytest tests/test_pilot_x11_real.py

Needs xdotool, xterm, tesseract, scrot and a window manager.
"""

import os
import shutil
import subprocess
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("ULTRON_X11_TESTS") != "1"
    or not os.environ.get("DISPLAY")
    or not all(shutil.which(t) for t in ("xdotool", "xterm", "tesseract", "scrot")),
    reason="real X11 tests are opt-in",
)

from ultron.server import desktop_control_linux as dcl  # noqa: E402
from ultron.server import pilot_mode as p  # noqa: E402
from ultron.server import ultron_brain  # noqa: E402


def _wait(check, seconds=8.0):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def term(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    proc = subprocess.Popen(
        ["xterm", "-T", "pilot-test", "-fa", "Mono", "-fs", "14", "-e", "sh"],
        cwd=tmp_path,
    )
    assert _wait(lambda: dcl.app_window("pilot-test") or dcl._find_hwnd("pilot-test"))
    wid = dcl._find_hwnd("pilot-test")
    assert dcl.focus(wid)
    time.sleep(0.5)
    yield tmp_path, wid
    proc.kill()
    proc.wait()
    dcl._HWNDS.clear()
    dcl.GLIDE, dcl.HALT = False, lambda: False
    ultron_brain._DRAFTS.clear()


def _script(monkeypatch, *replies):
    it = iter(replies)
    monkeypatch.setattr(p, "_stream", lambda msgs, stop=None: iter([next(it, "")]))


def test_type_then_enter_waits_for_yes_then_runs(term, monkeypatch):
    folder, _ = term
    _script(monkeypatch, 'type "echo hi > out.txt"\npress enter\n')
    p.set_on(True)
    said = "".join(p.run("real", "write hi to a file"))
    assert "yes" in said.lower(), said
    assert not (folder / "out.txt").exists()  # nothing ran before approval
    draft = ultron_brain._DRAFTS.pop("real")
    assert ultron_brain._approved("real", draft, "yes")
    assert _wait(lambda: (folder / "out.txt").exists())


def test_stop_cuts_off_real_typing(term, monkeypatch):
    folder, wid = term
    dcl.type_text("cat > typed.txt")
    dcl.press("enter")
    stopped = threading.Event()
    monkeypatch.setattr(dcl, "HALT", stopped.is_set)
    threading.Timer(0.4, stopped.set).start()
    dcl.type_text("a" * 600, delay_ms=12)
    monkeypatch.setattr(dcl, "HALT", lambda: False)
    dcl.press("enter")
    dcl.press("ctrl+d")
    assert _wait(lambda: (folder / "typed.txt").exists())
    time.sleep(0.5)
    assert 0 < len((folder / "typed.txt").read_text().strip()) < 300


def test_stop_halts_a_real_glide(term, monkeypatch):
    dcl.move_to(20, 20)
    stopped = threading.Event()
    dcl.GLIDE = True
    monkeypatch.setattr(dcl, "HALT", stopped.is_set)
    threading.Timer(0.08, stopped.set).start()
    dcl.move_to(1200, 700)
    assert dcl.cursor_pos() != (1200, 700)


def test_approval_is_refused_after_the_window_closes(term):
    _, wid = term
    got = dcl.run("desktop_keys", {"keys": "enter", "app": "pilot-test"}, "")
    assert got["args"]["window_id"] == wid
    subprocess.run(["xdotool", "windowkill", str(wid)], check=False)
    time.sleep(0.5)
    assert dcl.execute(got["action"], got["args"]) == dcl._CHANGED


def test_moving_the_real_mouse_mid_glide_is_noticed(term, monkeypatch):
    nudged = []
    dcl.move_to(20, 20)
    dcl.GLIDE = True
    monkeypatch.setattr(dcl, "NUDGED", lambda: nudged.append(1))
    other = threading.Timer(
        0.08, lambda: subprocess.run(["xdotool", "mousemove", "100", "750"])
    )
    other.start()
    dcl.move_to(1200, 100)
    other.join()
    assert nudged and dcl.cursor_pos() != (1200, 100)


@pytest.mark.parametrize("target", [(1279, 0), (0, 799), (1279, 799), (640, 400)])
def test_undisturbed_glides_never_look_like_a_nudge(term, monkeypatch, target):
    nudged = []
    dcl.GLIDE = True
    monkeypatch.setattr(dcl, "NUDGED", lambda: nudged.append(1))
    dcl.move_to(*target)
    assert not nudged and dcl.cursor_pos() == target


def test_screen_text_is_read_and_located_under_a_window_manager(term):
    _, wid = term
    dcl.type_text("clear; echo Settings")
    dcl.press("enter")
    time.sleep(0.8)
    info = subprocess.run(
        ["xwininfo", "-id", str(wid)], capture_output=True, text=True
    ).stdout
    real = tuple(
        int(info.split(f"Absolute upper-left {axis}:")[1].split()[0]) for axis in "XY"
    )
    assert dcl.window_geometry(wid)[:2] == real
    page = dcl.observe_window("pilot-test", include_ocr=True)["page"]
    assert any("Settings" in line for line in page.get("ocr_text", [])), page
