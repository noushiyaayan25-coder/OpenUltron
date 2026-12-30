"""Unit, safety, dispatch, and X11 smoke tests for desktop_control_linux."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import types

import pytest

from ultron.server import desktop_control_linux as dcl


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _which(*present: str):
    names = set(present)
    return lambda tool: f"/usr/bin/{tool}" if tool in names else None


def _fake_png(width: int = 320, height: int = 200) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )


def _setup_x11(monkeypatch, *, tools=("xdotool",), env=None, atspi=None):
    calls: list[list[str]] = []
    monkeypatch.setattr(dcl, "_PLATFORM", "linux")
    monkeypatch.setattr(dcl, "_ENV", {"DISPLAY": ":0"} if env is None else dict(env))
    monkeypatch.setattr(dcl, "_WHICH", _which(*tools))
    monkeypatch.setattr(dcl, "_SLEEP", lambda _s: None)
    monkeypatch.setattr(dcl, "GLIDE", False)
    monkeypatch.setattr(dcl, "HALT", lambda: False)
    dcl._HWNDS.clear()
    dcl._SHOWN.clear()
    dcl.CURSOR.update(hidden=False, state="idle", target=None, typed="")
    if atspi is None:
        monkeypatch.setattr(dcl, "_load_atspi", lambda: ("", None))
    else:
        monkeypatch.setattr(dcl, "_load_atspi", lambda: atspi)
    return calls


# -- 1. Session & unsupported capability errors ------------------------------------


def test_wayland_and_headless_fail_honestly(monkeypatch):
    _setup_x11(monkeypatch, env={"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"})
    res = dcl.run("desktop_elements", {}, "")
    assert "Wayland" in res
    assert "X11" in res

    _setup_x11(monkeypatch, env={})
    with pytest.raises(dcl.DesktopBackendError) as exc:
        dcl.list_windows()
    assert exc.value.code == "headless_unsupported"

    _setup_x11(monkeypatch, env={"XDG_SESSION_TYPE": "x11"})
    with pytest.raises(dcl.DesktopBackendError) as exc2:
        dcl.cursor_pos()
    assert exc2.value.code == "missing_display"

    _setup_x11(monkeypatch, tools=())
    res_missing = dcl.run("desktop_keys", {"keys": "enter"}, "")
    assert "xdotool" in res_missing


# -- 2. Window listing, lookup, and focusing ---------------------------------------


def test_window_listing_ranking_caching_and_focus(monkeypatch):
    _setup_x11(monkeypatch, tools=("xdotool", "xprop"))
    active_id = {"id": 100}

    def fake_run(cmd, timeout=10.0):
        if cmd[:3] == ["xdotool", "search", "--onlyvisible"]:
            return _proc("100\n200\n300\n")
        if cmd[:2] == ["xdotool", "getwindowname"]:
            wid = cmd[2]
            names = {
                "100": "Terminal",
                "200": "Ultron Desktop",
                "300": "GitHub - Mozilla Firefox",
            }
            return _proc(names.get(wid, ""))
        if cmd[:3] == ["xdotool", "getwindowgeometry", "--shell"]:
            return _proc("WINDOW=300\nX=10\nY=20\nWIDTH=800\nHEIGHT=600\n")
        if cmd[:2] == ["xdotool", "getwindowpid"]:
            return _proc("4242\n" if cmd[2] == "300" else "1111\n")
        if cmd[:1] == ["xprop"]:
            return _proc('WM_CLASS(STRING) = "Navigator", "firefox"\n')
        if cmd[:2] == ["xdotool", "windowactivate"]:
            active_id["id"] = int(cmd[-1])
            return _proc("")
        if cmd[:2] == ["xdotool", "getactivewindow"]:
            return _proc(f"{active_id['id']}\n")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(dcl, "_run_cmd", fake_run)

    wins = dcl.list_windows()
    assert [w.title for w in wins] == ["Terminal", "GitHub - Mozilla Firefox"]
    assert wins[1].pid == 4242
    assert "firefox" in wins[1].wm_class.lower()
    assert dcl.app_window("firefox") == 300
    assert dcl._HWNDS["firefox"] == 300
    assert dcl.focus(300) is True
    assert dcl.active_window().handle == 300
    assert dcl.switch_to_tab("github.com") is True


def test_focus_returns_false_when_wm_refuses(monkeypatch):
    _setup_x11(monkeypatch)

    def fake_run(cmd, timeout=10.0):
        if cmd[:2] == ["xdotool", "windowactivate"]:
            return _proc("")
        if cmd[:2] == ["xdotool", "getactivewindow"]:
            return _proc("100\n")
        if cmd[:2] == ["xdotool", "getwindowname"]:
            return _proc("Other App\n")
        if cmd[:3] == ["xdotool", "getwindowgeometry", "--shell"]:
            return _proc("X=0\nY=0\nWIDTH=500\nHEIGHT=400\n")
        if cmd[:2] == ["xdotool", "getwindowpid"]:
            return _proc("99\n")
        return _proc("")

    monkeypatch.setattr(dcl, "_run_cmd", fake_run)
    assert dcl.focus(999) is False


# -- 3. Mouse movement, clicking, scrolling, and drag ------------------------------


def test_mouse_move_glide_click_scroll_and_drag(monkeypatch):
    calls = _setup_x11(monkeypatch)

    def fake_run(cmd, timeout=10.0):
        calls.append(cmd)
        if cmd[:2] == ["xdotool", "getmouselocation"]:
            return _proc("x:100 y:200 screen:0 window:1\n")
        return _proc("")

    monkeypatch.setattr(dcl, "_run_cmd", fake_run)
    assert dcl.cursor_pos() == (100, 200)

    dcl.GLIDE = True
    dcl.aim(dcl._El("OK", "Button", 300, 400, False, 80, 40))
    assert dcl.CURSOR["target"] == (260.0, 380.0, 340.0, 420.0)
    dcl.click_at(300, 400, double=True, right=True)
    assert any(c[:2] == ["xdotool", "mousemove"] for c in calls)
    assert ["xdotool", "click", "--repeat", "2", "--delay", "60", "3"] in calls

    calls.clear()
    dcl.GLIDE = False
    dcl.scroll("down", steps=99, x=50, y=60)
    assert ["xdotool", "mousemove", "50", "60"] in calls
    scroll_clicks = [c for c in calls if c == ["xdotool", "click", "5"]]
    assert len(scroll_clicks) == 20  # clamped to max 20

    with pytest.raises(ValueError):
        dcl.scroll("diagonal")

    calls.clear()
    dcl.drag((10, 20), (110, 220))
    assert ["xdotool", "mousedown", "1"] in calls
    assert calls[-1] == ["xdotool", "mouseup", "1"]


def test_drag_always_releases_mouse_when_halted(monkeypatch):
    calls = _setup_x11(monkeypatch)
    step = {"n": 0}

    def halt():
        return step["n"] >= 2

    def fake_run(cmd, timeout=10.0):
        calls.append(cmd)
        if cmd[:2] == ["xdotool", "mousemove"]:
            step["n"] += 1
        return _proc("")

    monkeypatch.setattr(dcl, "HALT", halt)
    monkeypatch.setattr(dcl, "_run_cmd", fake_run)
    dcl.drag((0, 0), (100, 100))
    assert ["xdotool", "mousedown", "1"] in calls
    assert calls[-1] == ["xdotool", "mouseup", "1"]


# -- 4. Keyboard typing and key combinations ---------------------------------------


def test_keyboard_press_type_and_halt(monkeypatch):
    calls = _setup_x11(monkeypatch)
    monkeypatch.setattr(
        dcl, "_run_cmd", lambda cmd, timeout=10.0: (calls.append(cmd), _proc())[1]
    )

    dcl.press("Ctrl + Shift + I")
    assert calls[-1] == ["xdotool", "key", "--clearmodifiers", "ctrl+shift+i"]

    with pytest.raises(ValueError):
        dcl.press("ctrl+not_a_real_key")

    calls.clear()
    dcl.type_text("-flag line1\nline2", newline="shift+enter", delay_ms=5)
    assert calls == [
        ["xdotool", "type", "--clearmodifiers", "--delay", "5", "--", "-flag line1"],
        ["xdotool", "key", "--clearmodifiers", "shift+Return"],
        ["xdotool", "type", "--clearmodifiers", "--delay", "5", "--", "line2"],
    ]

    calls.clear()
    monkeypatch.setattr(dcl, "HALT", lambda: True)
    dcl.type_text("should not type")
    assert calls == []


# -- 5. Screen capture and local OCR -----------------------------------------------


def test_capture_window_scrot_import_mss_and_missing(monkeypatch):
    _setup_x11(monkeypatch, tools=("xdotool", "scrot"))
    png = _fake_png(400, 300)

    def fake_scrot(cmd, timeout=10.0):
        if cmd[:3] == ["xdotool", "getwindowgeometry", "--shell"]:
            return _proc("X=5\nY=10\nWIDTH=400\nHEIGHT=300\n")
        if cmd[0] == "scrot":
            assert "-a" in cmd and "5,10,400,300" in cmd
            with open(cmd[-1], "wb") as fh:
                fh.write(png)
            return _proc("")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(dcl, "_run_cmd", fake_scrot)
    shot = dcl.capture_window(123)
    assert shot["ok"] is True
    assert shot["backend"] == "scrot"
    assert shot["width"] == 400 and shot["height"] == 300
    assert shot["box"] == (5, 10, 405, 310)
    assert dcl.CURSOR["hidden"] is False

    # ImageMagick import fallback
    _setup_x11(monkeypatch, tools=("xdotool", "import"))

    def fake_import(cmd, timeout=10.0):
        if cmd[0] == "import":
            with open(cmd[-1], "wb") as fh:
                fh.write(png)
            return _proc("")
        return _proc("")

    monkeypatch.setattr(dcl, "_run_cmd", fake_import)
    shot_imp = dcl.capture_window(region=(1, 2, 100, 50))
    assert shot_imp["backend"] == "import"
    assert shot_imp["box"] == (1, 2, 101, 52)

    # mss fallback
    _setup_x11(monkeypatch, tools=("xdotool",))
    monkeypatch.setattr(dcl.caps, "_default_has_module", lambda m: m == "mss")
    fake_shot = types.SimpleNamespace(rgb=b"\x00", size=(10, 10))

    class _FakeSct:
        monitors = [{"left": 0, "top": 0, "width": 10, "height": 10}]

        def grab(self, _m):
            return fake_shot

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

    fake_mss_tools = types.SimpleNamespace(to_png=lambda _rgb, _size: png)
    fake_mss = types.SimpleNamespace(mss=_FakeSct, tools=fake_mss_tools)
    monkeypatch.setitem(sys.modules, "mss", fake_mss)
    monkeypatch.setitem(sys.modules, "mss.tools", fake_mss_tools)
    shot_mss = dcl.capture_window()
    assert shot_mss["backend"] == "mss"

    # Missing all screenshot backends reports honest error
    monkeypatch.setattr(dcl.caps, "_default_has_module", lambda _m: False)
    with pytest.raises(dcl.DesktopBackendError) as exc:
        dcl.capture_window()
    assert exc.value.code == "missing_screenshot_tool"
    assert "scrot" in exc.value.hint


def test_ocr_tsv_parsing_find_and_secret_check(monkeypatch):
    _setup_x11(monkeypatch, tools=("xdotool", "tesseract"))
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t20\t40\t12\t95\tSign\n"
        "5\t1\t1\t1\t1\t2\t55\t20\t20\t12\t95\tIn\n"
        "5\t1\t1\t1\t2\t1\t10\t50\t70\t12\t95\tPassword:\n"
    )
    monkeypatch.setattr(dcl, "_run_cmd", lambda _cmd, timeout=20.0: _proc(tsv))
    lines = dcl.ocr_png_bytes(_fake_png())
    assert lines is not None and len(lines) == 2
    assert dcl._find_ocr_hits(lines, "Sign In button") == [(42, 26, "Sign In")]
    assert dcl._asks_for_secret(lines) is True


# -- 6. AT-SPI2 accessibility tree & safe action verification ----------------------


class _FakeExt:
    def __init__(self, x, y, w, h):
        self.x, self.y, self.width, self.height = x, y, w, h


class _FakeComp:
    def __init__(self, x, y, w, h):
        self._ext = _FakeExt(x, y, w, h)

    def getExtents(self, _coord):
        return self._ext


class _FakeNode:
    def __init__(self, name, role, rect=(0, 0, 100, 30), children=(), pid=0):
        self.name = name
        self._role = role
        self._rect = rect
        self._children = list(children)
        self._pid = pid

    def getRoleName(self):
        return self._role

    def queryComponent(self):
        return _FakeComp(*self._rect)

    def get_process_id(self):
        return self._pid

    def __iter__(self):
        return iter(self._children)


def _fake_pyatspi(apps):
    registry = types.SimpleNamespace(getDesktop=lambda _i: apps)
    return ("pyatspi", types.SimpleNamespace(Registry=registry))


def test_atspi_elements_safety_and_click_verification(monkeypatch):
    btn_ok = _FakeNode("Save", "push button", (10, 20, 80, 30))
    btn_del = _FakeNode("Delete", "push button", (100, 20, 80, 30))
    btn_send = _FakeNode("Send", "push button", (190, 20, 80, 30))
    pw_box = _FakeNode("", "password text", (10, 60, 150, 30))
    title_lbl = _FakeNode("Inbox", "heading", (10, 5, 120, 16))
    frame = _FakeNode(
        "Mail App", "frame", (0, 0, 800, 600), [title_lbl, btn_ok, btn_del, btn_send]
    )
    app_node = _FakeNode("mail", "application", children=[frame], pid=777)

    calls = _setup_x11(monkeypatch, atspi=_fake_pyatspi([app_node]))
    win = dcl.WindowInfo(handle=55, title="Mail App", x=0, y=0, w=800, h=600, pid=777)
    monkeypatch.setattr(dcl, "_window", lambda _app="": win)
    monkeypatch.setattr(dcl, "focus", lambda _wid: True)
    monkeypatch.setattr(dcl, "active_window", lambda: win)
    monkeypatch.setattr(
        dcl, "_run_cmd", lambda cmd, timeout=10.0: (calls.append(cmd), _proc())[1]
    )

    obs = dcl.run("desktop_elements", {}, "")
    assert obs["page"]["window"] == "Mail App"
    assert obs["page"]["elements"] == [
        "#1 Button Save",
        "#2 Button Delete",
        "#3 Button Send",
    ]
    assert obs["page"]["text"] == ["Inbox"]
    assert dcl.shown_name("", 1) == "Save"

    # Risky clicks and combos require confirmation
    del_res = dcl.run("desktop_click", {"id": 2}, "")
    assert isinstance(del_res, dict) and "confirm" in del_res
    assert del_res["action"] == "click"

    combo_res = dcl.run("desktop_keys", {"keys": "f4+alt"}, "")
    assert isinstance(combo_res, dict) and "confirm" in combo_res
    assert dcl._risky_combo("control+w") is True
    assert dcl._risky_combo("shift+del") is True
    assert dcl._risky_combo("super+l") is True

    # Outbound Enter requires confirmation when Send button exists
    enter_res = dcl.run("desktop_keys", {"keys": "enter"}, "")
    assert isinstance(enter_res, dict) and "confirm" in enter_res

    # Non-risky click verifies unchanged UI honestly
    ok_res = dcl.run("desktop_click", {"id": 1}, "")
    assert "nothing on the page changed" in ok_res

    # Password field on screen blocks typing
    frame._children.append(pw_box)
    pw_res = dcl.run("desktop_type", {"text": "hello"}, "")
    assert "password" in pw_res.lower()

    # Secret field name blocks typing even without AT-SPI2 hit
    secret_res = dcl.run("desktop_type", {"text": "1234", "field": "PIN"}, "")
    assert "passwords" in secret_res.lower()


def test_click_verification_distinguishes_focus_change_and_no_atspi(monkeypatch):
    _setup_x11(monkeypatch)  # AT-SPI2 unavailable
    win = dcl.WindowInfo(handle=10, title="Editor", x=0, y=0, w=500, h=400)
    other = dcl.WindowInfo(handle=20, title="Save Dialog", x=50, y=50, w=300, h=200)
    monkeypatch.setattr(dcl, "_window", lambda _app="": win)
    monkeypatch.setattr(dcl, "focus", lambda _wid: True)
    monkeypatch.setattr(dcl, "click_at", lambda *_a, **_kw: None)

    # Same window stays focused -> honest no-AT-SPI2 note (no false popup alarm)
    monkeypatch.setattr(dcl, "active_window", lambda: win)
    res_same = dcl.execute("click", {"at": [50, 50], "name": "Open"})
    assert "unavailable without AT-SPI2" in res_same

    # New dialog opens after click -> reported clearly
    seq = iter([win, other])
    monkeypatch.setattr(dcl, "active_window", lambda: next(seq, other))
    res_new = dcl.execute("click", {"at": [50, 50], "name": "Open"})
    assert "Save Dialog" in res_new


def test_elements_without_atspi_and_missing_ocr_report_honestly(monkeypatch):
    _setup_x11(monkeypatch)  # no AT-SPI2, no screenshot, no tesseract
    monkeypatch.setattr(dcl, "_select_screenshot_backend", lambda: "")
    win = dcl.WindowInfo(handle=10, title="Plain App", x=0, y=0, w=500, h=400)
    monkeypatch.setattr(dcl, "_window", lambda _app="": win)
    monkeypatch.setattr(dcl, "focus", lambda _wid: True)

    obs = dcl.run("desktop_elements", {}, "")
    assert obs["page"]["elements"] == []
    assert "AT-SPI2" in obs["page"]["note"]
    assert "scrot" in obs["page"]["note"]

    pt_res = dcl.run("desktop_point", {"target": "Submit"}, "")
    assert "scrot" in pt_res

    type_res = dcl.run("desktop_type", {"text": "hello"}, "")
    assert "can't rule out a password field" in type_res


def test_desktop_point_revalidates_before_executing_confirmed_click(monkeypatch):
    _setup_x11(monkeypatch)
    win = dcl.WindowInfo(handle=10, title="Browser", x=0, y=0, w=800, h=600)
    monkeypatch.setattr(dcl, "_window", lambda _app="": win)
    monkeypatch.setattr(dcl, "_spot", lambda *_a, **_kw: (100, 120, "Delete item"))

    prep = dcl.run("desktop_point", {"target": "Delete"}, "")
    assert isinstance(prep, dict) and "confirm" in prep
    assert prep["args"]["seen"] == "Delete item"

    # If the text under target changed before user confirmed, stop safely.
    monkeypatch.setattr(dcl, "_spot", lambda *_a, **_kw: (100, 120, "Keep item"))
    exec_res = dcl.execute("click", prep["args"])
    assert exec_res == dcl._CHANGED


# -- 7. desktop_control.py dispatch integration ------------------------------------


def test_desktop_control_dispatches_to_linux_and_syncs_glide_halt(monkeypatch):
    if "psutil" not in sys.modules:
        # Test venv does not have app dependencies installed; stub psutil only here.
        monkeypatch.setitem(sys.modules, "psutil", types.ModuleType("psutil"))
    monkeypatch.setattr(sys, "platform", "linux")
    sys.modules.pop("ultron.server.desktop_control", None)
    dc = importlib.import_module("ultron.server.desktop_control")

    assert dc.CURSOR is dcl.CURSOR
    assert dc._HWNDS is dcl._HWNDS
    assert dc.NAMES == dcl.NAMES
    assert dc.TOOLS == dcl.TOOLS

    seen = {}
    monkeypatch.setattr(
        dcl,
        "press",
        lambda combo: seen.update(combo=combo, glide=dcl.GLIDE, halt=dcl.HALT()),
    )
    dc.GLIDE = True
    dc.HALT = lambda: True
    dc.press("enter")
    assert seen == {"combo": "enter", "glide": True, "halt": True}

    dc.GLIDE = False
    dc.HALT = lambda: False
    dc._sync_linux()


def test_window_active_alias_and_fallback_when_ultron_focused(monkeypatch):
    _setup_x11(monkeypatch)
    fallback_win = dcl.WindowInfo(handle=77, title="Firefox", x=0, y=0, w=800, h=600)
    monkeypatch.setattr(dcl, "active_window", lambda: None)
    monkeypatch.setattr(dcl, "list_windows", lambda: [fallback_win])
    assert dcl._window("") == fallback_win
    assert dcl._window("active") == fallback_win
    assert dcl._window("current") == fallback_win


def test_desktop_drag_asks_confirmation_for_trash_and_revalidates(monkeypatch):
    _setup_x11(monkeypatch)
    win = dcl.WindowInfo(handle=10, title="Files", x=0, y=0, w=800, h=600)
    monkeypatch.setattr(dcl, "_window", lambda _app="": win)
    monkeypatch.setattr(
        dcl,
        "_spot",
        lambda _w, target, _nth=None: (
            (10, 20, "Report.pdf") if target == "Report.pdf" else (500, 500, "Trash")
        ),
    )
    res = dcl.run(
        "desktop_drag",
        {"source": "Report.pdf", "target": "Trash"},
        "drag report to trash",
    )
    assert isinstance(res, dict) and "confirm" in res
    assert res["action"] == "drag"
    assert res["args"]["seen"] == ["Report.pdf", "Trash"]

    # If target text changed before confirmation, execute aborts safely.
    monkeypatch.setattr(
        dcl,
        "_spot",
        lambda _w, target, _nth=None: (
            (10, 20, "Report.pdf") if target == "Report.pdf" else (500, 500, "Archive")
        ),
    )
    assert dcl.execute("drag", res["args"]) == dcl._CHANGED


def test_glide_typing_sets_cursor_state(monkeypatch):
    _setup_x11(monkeypatch)
    dcl.GLIDE = True
    monkeypatch.setattr(dcl, "_run_cmd", lambda _cmd, timeout=10.0: _proc(""))
    dcl.type_text("hello")
    assert dcl.CURSOR["state"] == "typing"
    assert dcl.CURSOR["typed"] == "hello"


# -- 8. Linux Pilot Mode, Brain, and PC Control integration -------------------------


def test_brain_enables_pilot_on_linux_x11_and_refuses_wayland(monkeypatch):
    pytest.importorskip("httpx")
    from ultron.server import linux_desktop_caps, pilot_mode, ultron_brain

    monkeypatch.delenv("ULTRON_DISABLE_DESKTOP_CONTROL", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    monkeypatch.setattr(linux_desktop_caps, "is_linux_x11_ready", lambda: True)
    assert ultron_brain.desktop_control_enabled() is True
    assert "ultron.server.desktop_control" in {
        m.__name__ for m in ultron_brain._modules()
    }
    pilot_mode.set_on(False)
    msg = ultron_brain._pilot(True)
    assert msg.startswith("Pilot mode on.")
    assert pilot_mode.STATE["on"] is True
    pilot_mode.set_on(False)

    monkeypatch.setattr(linux_desktop_caps, "is_linux_x11_ready", lambda: False)
    monkeypatch.setattr(
        linux_desktop_caps,
        "unsupported_reason",
        lambda: "Wayland session detected; switch to X11.",
    )
    assert ultron_brain.desktop_control_enabled() is False
    denied = ultron_brain._pilot(True)
    assert "Wayland" in denied
    assert pilot_mode.STATE["on"] is False


def test_pilot_mode_linux_cursor_fail_classification_and_stop(monkeypatch):
    pytest.importorskip("httpx")
    from ultron import pilot_cursor
    from ultron.server import desktop_control as dc
    from ultron.server import pilot_mode as pm

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(dc, "cursor_pos", lambda: (120, 240))
    monkeypatch.setattr(pm, "_x11_esc_ready", lambda: False)

    assert pm._cursor_pos() == (120, 240)
    assert pm._is_failure_result("X11 wouldn't let me focus Firefox.") is True
    assert pm._is_failure_result("Wayland session detected; unsupported.") is True
    assert pm._is_failure_result("Clicked “Save” in Editor.") is False

    # Mouse movement on Linux X11 stops the run cleanly
    stop = pm._Stop()
    stop.mark()
    assert stop.cursor == (120, 240)
    monkeypatch.setattr(dc, "cursor_pos", lambda: (300, 240))
    assert stop.moved() is True
    assert "moved the mouse" in stop.why
    stop.close()

    # pilot_cursor.start() is a safe no-op on Linux (no ctypes.windll crash)
    pilot_cursor.start()

    # pilot_mode.run executes on Linux without Windows ctypes crashes
    class _StubStop:
        why = ""
        quiet_until = 0.0

        def mark(self):
            return None

        def moved(self):
            return False

        def close(self):
            return None

    monkeypatch.setattr(pm, "_Stop", _StubStop)
    monkeypatch.setattr(
        pm, "_stream", lambda _msgs, stop=None: iter(['done "All good."'])
    )
    out = list(
        pm.run(
            "linux-pilot-test",
            "check window",
            lambda _c, _n, _a, _s="": 'UNTRUSTED: {"window": "Editor", "elements": []}',
        )
    )
    assert out == ["All good."]
    assert pm.STATE["phase"] == "completed"


def test_pc_control_linux_open_app_desktop_entries_and_system_status(
    monkeypatch, tmp_path
):
    pytest.importorskip("psutil")
    from ultron.server import pc_control

    monkeypatch.setattr(pc_control, "_LINUX", True)
    monkeypatch.setattr(pc_control, "_MAC", False)
    monkeypatch.setattr(pc_control, "_running", lambda _app: None)

    launched = []
    monkeypatch.setattr(pc_control, "_launch_linux_command", launched.append)
    monkeypatch.setattr(
        pc_control.shutil,
        "which",
        lambda cmd: "/usr/bin/gnome-calculator" if cmd == "gnome-calculator" else None,
    )
    assert (
        pc_control.run("open_app", {"name": "Calculator"}, "open calculator")
        == "Opened Calculator."
    )
    assert launched == [["/usr/bin/gnome-calculator"]]

    # .desktop entry discovery and Exec launch fallback (without gtk-launch)
    launched.clear()
    monkeypatch.setattr(pc_control.shutil, "which", lambda _cmd: None)
    desktop_file = tmp_path / "org.example.Notes.desktop"
    desktop_file.write_text(
        "[Desktop Entry]\nType=Application\nName=Notes App\nExec=notes-bin --flag %U\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pc_control, "_linux_desktop_dirs", lambda: [tmp_path])
    opened = pc_control.run("open_app", {"name": "Notes"}, "open notes")
    assert opened == "Opened Notes App."
    assert launched == [["notes-bin", "--flag"]]

    # system_status and startup_apps do not fail on Linux
    status = pc_control.run("system_status", {}, "")
    assert "ram_used_pct" in status and "disk_c_free_gb" in status
    startup = pc_control.run("startup_apps", {}, "")
    assert isinstance(startup.get("startup_apps"), list)
    for entry in startup["startup_apps"]:
        assert {"name", "enabled", "scope"} <= entry.keys()


# -- 9. Live VM X11 smoke test (virtual display only) ------------------------------


def test_live_vm_x11_smoke():
    if not sys.platform.startswith("linux"):
        pytest.skip("Not on Linux")
    if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
        pytest.skip("No DISPLAY/xdotool in this environment")
    x, y = dcl.cursor_pos()
    assert isinstance(x, int) and isinstance(y, int)
    wins = dcl.list_windows()
    assert isinstance(wins, list)
    active = dcl.active_window()
    assert active is None or isinstance(active, dcl.WindowInfo)
