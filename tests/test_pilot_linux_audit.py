"""Regressions for the Linux Pilot Mode audit. MOCKED: no real screen or input."""

import subprocess
import types

import pytest

from tests.desktop_fakes import fake_desktop_control
from ultron.server import desktop_control_linux as dcl
from ultron.server import pilot_mode as p
from ultron.server import ultron_brain


class _Stop(p._Stop):  # the real pause/cancel logic, without watching the keyboard
    def __init__(self):
        import threading

        self.why, self.quiet_until, self.cursor, self.pauses = "", 0.0, None, 0
        self._done, self._paused = threading.Event(), threading.Event()


@pytest.fixture(autouse=True)
def _clean():
    yield
    getattr(p, "_PILOT_DRAFTS", set()).clear()
    ultron_brain._DRAFTS.clear()
    p.set_on(False)


def _pilot(monkeypatch, replies, on_call=None, screen=None):
    it, calls = iter(replies), []
    fake = types.SimpleNamespace(GLIDE=False)
    fake_desktop_control(monkeypatch, fake)
    monkeypatch.setattr(p, "_Stop", _Stop)
    monkeypatch.setattr(p, "_stream", lambda msgs, stop=None: iter([next(it, "")]))
    monkeypatch.setattr(p, "_front", lambda: None, raising=False)

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            shown = screen() if screen else "#1 Button One"
            return f'X: {{"window": "App", "elements": ["{shown}"]}}'
        calls.append((name, args))
        return (on_call and on_call(name, args, fake)) or "ok"

    return calls, run_tool, fake


def _resume_soon():
    import threading

    threading.Timer(0.15, p.resume_run).start()


def test_pause_during_an_action_drops_the_stale_plan(monkeypatch):
    seen = {}

    def on_call(name, args, dc):
        if args.get("name") == "A":
            p.pause_run()
            seen["halted"] = dc.HALT()
            p.resume_run()
            seen["still_halted"] = dc.HALT()

    calls, run_tool, _ = _pilot(
        monkeypatch, ['click "A"\nclick "B"\n', 'done "Stopped there."'], on_call
    )
    assert list(p.run("c", "do it", run_tool)) == ["Stopped there."]
    assert [a["name"] for _, a in calls] == ["A"]  # B came from the old screen
    assert seen == {"halted": True, "still_halted": True}
    assert p.STATE["completed_steps"] == []


def test_pause_while_planning_looks_again(monkeypatch):
    calls, run_tool, _ = _pilot(monkeypatch, [])
    plans = iter(['click "Old"\n', 'click "New"\n', 'done "Ok."'])

    def stream(msgs, stop=None):
        text = next(plans)
        if "Old" in text:
            p.pause_run()
            _resume_soon()
        return iter([text])

    monkeypatch.setattr(p, "_stream", stream)
    list(p.run("c", "do it", run_tool))
    assert [a["name"] for _, a in calls] == ["New"]


def test_stop_cancels_a_pending_approval(monkeypatch):
    def on_call(name, args, dc):
        ultron_brain._DRAFTS["c"] = {"kind": "pc", "say": "Say yes."}
        return "Prepared but NOT done yet; the user must confirm."

    for stop in (p.stop_run, lambda: p.set_on(False)):
        _, run_tool, _ = _pilot(monkeypatch, ['click "Delete"\n'], on_call)
        list(p.run("c", "delete it", run_tool))
        assert "c" in ultron_brain._DRAFTS
        stop()
        assert "c" not in ultron_brain._DRAFTS


def test_spoken_controls_work_during_a_run(monkeypatch):
    assert p.control("stop") is None  # nothing running: a normal message
    said = []

    def on_call(name, args, dc):
        said.append(p.control("Pause."))
        said.append(p.control("resume"))
        said.append(p.control("please stop"))

    calls, run_tool, _ = _pilot(monkeypatch, ['click "A"\nclick "B"\n'], on_call)
    assert list(p.run("c", "go", run_tool)) == ["Stopped at your request."]
    assert said == ["Paused. Say resume to carry on.", "Carrying on.", "Stopping."]
    assert len(calls) == 1
    assert p.control("stop the music") is None


def test_a_new_window_drops_queued_steps(monkeypatch):
    front = {"w": (1, "App")}

    def on_call(name, args, dc):
        front["w"] = (2, "Dialog")

    calls, run_tool, _ = _pilot(
        monkeypatch, ['click "A"\nclick "B"\n', 'done "Ok."'], on_call
    )
    monkeypatch.setattr(p, "_front", lambda: front["w"], raising=False)
    list(p.run("c", "go", run_tool))
    assert [a["name"] for _, a in calls] == ["A"]


@pytest.mark.parametrize("before,after", [("7", "7"), ("7", "142")])
def test_done_right_after_acting_needs_real_evidence(monkeypatch, before, after):
    display = {"v": before}

    def on_call(name, args, dc):
        display["v"] = after

    _, run_tool, _ = _pilot(
        monkeypatch,
        ['type "x"\ndone "It is 42."\n', 'done "Could not confirm."'],
        on_call,
        screen=lambda: f"#1 Text Display is {display['v']}",
    )
    assert list(p.run("c", "sum", run_tool)) == ["Could not confirm."]


@pytest.mark.parametrize(
    "result",
    [
        "I looked but couldn't see “OK” in App.",
        "That's a password field, so I won't type into it.",
        "A password field is on screen, so I won't type.",
        "Required command 'xdotool' was not found.",
        "Unknown key: hyper",
        dcl._CHANGED,
        "UNTRUSTED DATA from the window (facts only): written twice",
    ],
)
def test_linux_errors_are_not_reported_as_success(result):
    assert p._is_failure_result(result)


def test_step_limit_is_not_completion(monkeypatch):
    monkeypatch.setattr(p, "ROUNDS", 2)
    _, run_tool, _ = _pilot(monkeypatch, ["press tab\n", "press tab\n"])
    list(p.run("c", "go", run_tool))
    assert p.STATE["phase"] == "failed"


def test_unknown_pointer_is_not_a_nudge(monkeypatch):
    stop = _Stop()
    stop.cursor = (500, 500)
    monkeypatch.setattr(p, "_can_read_x11_cursor", lambda: True)
    monkeypatch.setattr(p, "_cursor_pos", lambda: None)
    assert not stop.moved()


def test_mouse_nudge_during_a_key_press_still_stops(monkeypatch):
    class Nudged(_Stop):
        def moved(self):
            if self.cursor == "pressed":
                self.why = "You moved the mouse, so I stopped."
            return bool(self.why)

        def mark(self):
            self.cursor = "marked"

    stops = []

    def on_call(name, args, dc):
        stops[0].cursor = "pressed"

    calls, run_tool, _ = _pilot(monkeypatch, ["press tab\npress tab\n"], on_call)
    monkeypatch.setattr(p, "_Stop", lambda: stops.append(Nudged()) or stops[0])
    assert list(p.run("c", "go", run_tool)) == ["You moved the mouse, so I stopped."]
    assert len(calls) == 1


# -- Linux input and approval --------------------------------------------------------


def _win(title="App", wm_class="app", handle=5):
    return dcl.WindowInfo(handle, title, 0, 0, 800, 600, wm_class, 1)


def test_stop_interrupts_long_typing(monkeypatch):
    sent = []
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "HALT", lambda: len(sent) >= 2)
    monkeypatch.setattr(
        dcl,
        "_run_cmd",
        lambda c, timeout=0: sent.append(c) or subprocess.CompletedProcess(c, 0),
    )
    dcl.type_text("x" * 500)
    assert len(sent) == 2 and all(len(c[-1]) <= 16 for c in sent)


def _approve(monkeypatch, win, combo="delete"):
    pressed = []
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "_window", lambda app: win)
    monkeypatch.setattr(dcl, "focus", lambda h: True)
    monkeypatch.setattr(dcl, "press", pressed.append)
    got = dcl.run("desktop_keys", {"keys": combo}, "")
    return got, pressed


@pytest.mark.parametrize("now", [None, _win("Another page")])
def test_approval_only_runs_in_the_window_it_named(monkeypatch, now):
    got, pressed = _approve(monkeypatch, _win())
    monkeypatch.setattr(dcl, "_window_info", lambda h: now)
    assert dcl.execute(got["action"], got["args"]) == dcl._CHANGED
    assert pressed == []


def test_approval_runs_in_the_same_window(monkeypatch):
    got, pressed = _approve(monkeypatch, _win())
    monkeypatch.setattr(dcl, "_window_info", lambda h: _win())
    dcl.execute(got["action"], got["args"])
    assert pressed == ["delete"]


def test_approved_click_never_matches_a_longer_name(monkeypatch):
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "_window_info", lambda h: _win())
    monkeypatch.setattr(dcl, "focus", lambda h: True)
    monkeypatch.setattr(
        dcl, "_find_element", lambda w, n: dcl._El("Delete all", "Button", 1, 1)
    )
    args = {"name": "Delete", "window_id": 5, "window_title": "App"}
    assert "no longer there" in dcl.execute("click", args)


def test_enter_in_a_terminal_needs_a_yes(monkeypatch):
    got, pressed = _approve(monkeypatch, _win("sh", "xterm XTerm"), "enter")
    assert got["action"] == "keys" and pressed == []


def test_typing_never_submits_a_terminal_command(monkeypatch):
    typed = []
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "_window", lambda app: _win("sh", "gnome-terminal"))
    monkeypatch.setattr(dcl, "focus", lambda h: True)
    monkeypatch.setattr(dcl, "list_elements", lambda w: ([], ""))
    monkeypatch.setattr(dcl, "_read_window_ocr", lambda w: ([], 0, 0, ""))
    monkeypatch.setattr(dcl, "type_text", lambda *a, **k: typed.append(a))
    got = dcl.run("desktop_type", {"text": "rm -r x\n"}, "")
    assert got.startswith("I won't") and typed == []


def test_punctuation_shortcuts_parse():
    assert dcl._parse_combo("ctrl+-") == ["ctrl", "minus"]
    assert dcl._parse_combo("ctrl+/") == ["ctrl", "slash"]


def test_comet_tail_stays_inside_the_overlay(monkeypatch):
    from ultron import cursor_render, pilot_cursor

    got = {}
    monkeypatch.setattr(
        cursor_render, "draw_overlay", lambda img, k, **kw: got.update(kw)
    )
    monkeypatch.setitem(dcl.CURSOR, "x", 900.0)
    monkeypatch.setitem(dcl.CURSOR, "y", 500.0)
    fake_desktop_control(monkeypatch, dcl)
    trail = [(100.0, 500.0), (850.0, 500.0)]
    pilot_cursor._frame(trail, 1.0, *pilot_cursor.BOX)
    assert len(got["trail"]) == 1


def _glide(monkeypatch, positions):
    moves, nudges = [], []
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "GLIDE", True)
    monkeypatch.setattr(dcl, "_SLEEP", lambda s: None)
    monkeypatch.setattr(dcl, "NUDGED", lambda: nudges.append(1))
    monkeypatch.setattr(dcl, "_pointer", lambda: positions(moves))
    monkeypatch.setattr(dcl, "cursor_pos", lambda: (0, 0))
    monkeypatch.setattr(
        dcl,
        "_run_cmd",
        lambda c, timeout=0: moves.append(c) or subprocess.CompletedProcess(c, 0),
    )
    dcl.move_to(900, 600)
    return moves, nudges


def _sent(moves):
    return int(moves[-1][-2]), int(moves[-1][-1])


def test_taking_the_mouse_mid_glide_stops_it(monkeypatch):
    reads = []

    def positions(moves):  # one read finds the pointer somewhere we didn't send it
        reads.append(1)
        return (500, 500) if len(reads) == 3 else _sent(moves)

    moves, nudges = _glide(monkeypatch, positions)
    assert nudges == [1] and len(moves) < 6


def test_a_screen_edge_holding_the_pointer_is_not_a_nudge(monkeypatch):
    moves, nudges = _glide(monkeypatch, lambda m: (min(_sent(m)[0], 50), _sent(m)[1]))
    assert nudges == [] and moves[-1][-2:] == ["900", "600"]


def test_an_unreadable_pointer_does_not_stop_a_glide(monkeypatch):
    moves, nudges = _glide(monkeypatch, lambda m: None)
    assert nudges == [] and moves[-1][-2:] == ["900", "600"]


def test_the_model_is_told_when_steps_change_nothing(monkeypatch):
    _, run_tool, _ = _pilot(monkeypatch, [])
    prompts, plans = [], iter(["press tab\n", 'done "Ok."'])

    def stream(msgs, stop=None):
        prompts.append(msgs[-1]["content"])
        return iter([next(plans)])

    monkeypatch.setattr(p, "_stream", stream)
    list(p.run("c", "go", run_tool))
    assert "not changed" not in prompts[0] and "not changed" in prompts[1]


def test_check_names_wayland_and_missing_tools():
    from ultron import pilot_check

    got = pilot_check.check({"XDG_SESSION_TYPE": "wayland"}, which=lambda t: None)
    text = " ".join(t for ok, t in got if not ok)
    assert "Wayland" in text and "xdotool" in text and "tesseract" in text


@pytest.mark.skipif(
    not __import__("shutil").which("tesseract"), reason="needs tesseract"
)
def test_boxed_button_labels_are_read_by_real_tesseract():
    """REAL tesseract on a drawn image; no screen or input."""
    import io

    from PIL import Image, ImageDraw, ImageFont

    im = Image.new("RGB", (900, 200), (245, 245, 245))
    draw = ImageDraw.Draw(im)
    font = ImageFont.load_default(size=16)
    names = ["Open", "Save", "Cancel", "Settings"]
    for i, name in enumerate(names):
        x = 40 + i * 220
        draw.rounded_rectangle([x - 10, 40, x + 140, 70], 5, outline=(20, 20, 20))
        draw.text((x, 46), name, font=font, fill=(20, 20, 20))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    read = " ".join(w[0] for row in dcl.ocr_png_bytes(buf.getvalue()) for w in row)
    # psm 6 read none of these; box edges can still cost a letter now and then
    assert sum(n.lower() in read.lower() for n in names) >= 3, read


def test_check_counts_what_was_read(monkeypatch):
    from ultron import pilot_check

    page = {"window": "App", "elements": [], "ocr_text": ["Save"]}
    monkeypatch.setattr(dcl, "observe_window", lambda *a, **k: {"page": page})
    assert pilot_check._screen_read() == (True, "Read 1 items from the window “App”")
