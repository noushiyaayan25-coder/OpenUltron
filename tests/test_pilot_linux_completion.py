"""Regression and integration tests for Linux Pilot Mode completion."""

from __future__ import annotations

import json
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.desktop_fakes import fake_desktop_control
from ultron import pilot_pill
from ultron.server import cloud_router, pc_control
from ultron.server import desktop_control_linux as dcl
from ultron.server import omniroute_diag as diag
from ultron.server import pilot_mode as pm
from ultron.server import ultron_brain as b


class _ManualStop:
    """Thread-safe test stop/pause controller without X11/Win32 watchers."""

    def __init__(self) -> None:
        self.why = ""
        self.quiet_until = 0.0
        self.cursor = None
        self._paused = threading.Event()
        self.marked = 0

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()
        self.mark()

    def is_paused(self) -> bool:
        return self._paused.is_set()

    def cancel(self, reason: str = "Cancelled.") -> None:
        if not self.why:
            self.why = reason
        self._paused.clear()

    def mark(self) -> None:
        self.marked += 1

    def moved(self) -> bool:
        if self._paused.is_set():
            return False
        return bool(self.why)

    def close(self) -> None:
        self._paused.clear()


def test_linux_prompt_and_guard_do_not_assume_windows(monkeypatch):
    monkeypatch.setattr(pm.sys, "platform", "linux")
    assert "Ubuntu Linux desktop" in pm._prompt_for_platform()
    assert "AT-SPI2 or OCR" in pm._prompt_for_platform()
    assert "never assume Windows apps" in pm._prompt_for_platform()

    monkeypatch.setattr(pm.sys, "platform", "win32")
    assert pm._prompt_for_platform() == pm.PROMPT
    assert "Windows PC" in pm._prompt_for_platform()

    monkeypatch.setattr(b.sys, "platform", "linux")
    monkeypatch.setattr(b, "desktop_control_enabled", lambda: True)
    gp_linux = b._guard_prompt()
    assert "Linux desktop app" in gp_linux
    assert "Firefox/Chrome/Chromium" in gp_linux

    monkeypatch.setattr(b.sys, "platform", "win32")
    gp_win = b._guard_prompt()
    assert "Edge/Chrome" in gp_win


def test_ollama_provider_endpoint_and_pilot_status(monkeypatch):
    monkeypatch.setenv("ULTRON_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.delenv("ULTRON_BRAIN_MODEL", raising=False)
    monkeypatch.delenv("OMNIROUTE_LOCAL_FALLBACK", raising=False)
    monkeypatch.setattr(b, "ollama_host", lambda: "http://127.0.0.1:11434")

    url, headers, model = b._endpoint(b.CLOUD_MODEL)
    assert url == "http://127.0.0.1:11434/v1/chat/completions"
    assert headers == {}
    assert model == "qwen3:0.6b"
    assert pm._is_omniroute_active() is False

    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "tinyllama:1.1b")
    assert b._endpoint(b.CLOUD_MODEL)[2] == "tinyllama:1.1b"

    diag.clear_probe_cache()
    monkeypatch.setattr(
        httpx,
        "get",
        lambda req_url, **_kw: httpx.Response(
            200,
            json={"data": [{"id": "tinyllama:1.1b"}]},
            request=httpx.Request("GET", req_url),
        ),
    )
    info = pm.check_provider(force_refresh=True)
    assert info["provider"] == "ollama"
    assert info["is_omniroute"] is False
    assert info["connected"] is True
    assert info["configured_model"] == "tinyllama:1.1b"


def test_cloud_router_loads_all_provider_keys_and_omniroute_key_from_file(
    monkeypatch, tmp_path
):
    env_file = tmp_path / "cloud-keys.env"
    env_file.write_text(
        'OMNIROUTE_API_KEY="omni-secret"\nNVIDIA_API_KEY=nv-secret\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(cloud_router, "_CLOUD_ENV_FILE", env_file)
    monkeypatch.delenv("OMNIROUTE_API_KEY", raising=False)
    monkeypatch.delenv("ULTRON_PROVIDER", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-env")
    monkeypatch.setenv("ZAI_API_KEY", "zai-env")
    monkeypatch.setenv("ULTRON_API_KEY", "custom-env")

    keys = cloud_router._load_keys()
    assert keys["OMNIROUTE_API_KEY"] == "omni-secret"
    assert keys["NVIDIA_API_KEY"] == "nv-secret"
    assert keys["DEEPSEEK_API_KEY"] == "ds-env"
    assert keys["ZAI_API_KEY"] == "zai-env"
    assert keys["ULTRON_API_KEY"] == "custom-env"

    _url, headers, _model = b._endpoint(b.CLOUD_MODEL)
    assert headers == {"Authorization": "Bearer omni-secret"}


def test_pilot_stream_omits_temperature_for_openai_and_claude(monkeypatch):
    seen_bodies = []

    def fake_post(httpx_mod, url, body, headers, first):
        seen_bodies.append(dict(body))
        yield 'done "ok"'

    monkeypatch.setattr(pm, "_post", fake_post)
    for provider, key_env in (
        ("openai", "OPENAI_API_KEY"),
        ("claude", "ANTHROPIC_API_KEY"),
    ):
        monkeypatch.setenv("ULTRON_PROVIDER", provider)
        monkeypatch.setenv(key_env, "sk-test")
        out = list(pm._stream([{"role": "user", "content": "hi"}]))
        assert out == ['done "ok"']
        assert "temperature" not in seen_bodies[-1]


def test_pilot_stream_forwards_explicit_local_fallback_model(monkeypatch):
    monkeypatch.delenv("ULTRON_PROVIDER", raising=False)
    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "qwen3:0.6b")
    monkeypatch.setattr(pm, "RETRY_DELAYS", ())
    monkeypatch.setattr(pm, "MODEL", "primary-m")
    monkeypatch.setattr(b, "BRAIN_MODEL", "primary-m")

    def fail_post(httpx_mod, url, body, headers, first):
        raise httpx.ConnectError("down")
        yield  # pragma: no cover

    called = []

    def fake_local_stream(messages, *, model=None):
        called.append(model)
        yield 'done "local"'

    monkeypatch.setattr(pm, "_post", fail_post)
    monkeypatch.setattr(b, "_local_stream", fake_local_stream)

    out = list(pm._stream([{"role": "user", "content": "hi"}]))
    assert out == ['done "local"']
    assert called == ["qwen3:0.6b"]
    assert pm.STATE["fallback_used"] is True
    assert pm.STATE["active_model"] == "qwen3:0.6b"


def test_pilot_end_to_end_real_http_ai_server_executes_desktop_tools(monkeypatch):
    """Verify Pilot talks to a real local HTTP OpenAI-compatible server (non-SSE JSON
    and SSE) and invokes real desktop tool callbacks through completion."""
    state = {"display": "7", "round": 0, "received_prompts": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            if self.path.endswith("/models"):
                payload = json.dumps({"data": [{"id": "qwen3:0.6b"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length))
            state["received_prompts"].append(req["messages"][0]["content"])
            state["round"] += 1
            if state["round"] == 1:
                # Non-SSE plain JSON response from an OpenAI-compatible server.
                reply = 'type "2+3="\n'
                payload = json.dumps(
                    {"choices": [{"message": {"content": reply}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            # SSE streaming response confirming completion from updated screen.
            chunk = json.dumps(
                {"choices": [{"delta": {"content": 'done "2 plus 3 is 5."'}}]}
            )
            body = f"data: {chunk}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(pm.sys, "platform", "linux")
        monkeypatch.setenv("ULTRON_PROVIDER", "ollama")
        monkeypatch.setenv("ULTRON_API_BASE", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("ULTRON_BRAIN_MODEL", "qwen3:0.6b")
        fake_desktop_control(monkeypatch, types.SimpleNamespace(GLIDE=False))
        monkeypatch.setattr(pm, "_Stop", _ManualStop)
        diag.clear_probe_cache()

        info = pm.check_provider(force_refresh=True)
        assert info["connected"] is True
        assert info["provider"] == "ollama"

        actions = []

        def run_tool(conv, name, args, said=""):
            actions.append((name, args))
            if name == "desktop_elements":
                return (
                    f'UNTRUSTED: {{"window": "Calculator", "elements": '
                    f'["#1 Text Display is {state["display"]}"]}}'
                )
            if name == "desktop_type":
                if args.get("text") == "2+3=":
                    state["display"] = "5"
                return "Typed into Calculator."
            return "ok"

        said = list(pm.run("e2e", "add 2 and 3", run_tool))
        assert said == ["2 plus 3 is 5."]
        assert ("desktop_type", {"text": "2+3=", "app": "Calculator"}) in actions
        assert pm.STATE["phase"] == "completed"
        assert pm.STATE["completed_steps"] == ['type "2+3="']
        assert all("Ubuntu Linux desktop" in p for p in state["received_prompts"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_pilot_pause_resume_and_http_routes(monkeypatch):
    fake_desktop_control(monkeypatch, types.SimpleNamespace(GLIDE=False))
    monkeypatch.setattr(pm, "_Stop", _ManualStop)
    rounds = iter(
        [
            ['type "a"\n', 'type "b"\n', 'done "ab"'],
            ['done "ab"'],
        ]
    )
    monkeypatch.setattr(
        pm,
        "_stream",
        lambda msgs, stop=None: iter(next(rounds)),
    )

    first_done = threading.Event()
    calls = []
    results = []

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            return 'UNTRUSTED: {"window": "Editor", "elements": ["#1 Edit Body"]}'
        calls.append((name, args))
        if len(calls) == 1:
            first_done.set()
            time.sleep(0.05)
        return "Typed into Editor."

    pm.set_on(True)
    app = FastAPI()
    app.include_router(b.ultron_router)
    client = TestClient(app, base_url="http://127.0.0.1:8000")

    worker = threading.Thread(
        target=lambda: results.extend(pm.run("pause-t", "type ab", run_tool)),
        daemon=True,
    )
    worker.start()
    assert first_done.wait(timeout=2)

    p_resp = client.post("/v1/ultron/pilot/pause")
    assert p_resp.status_code == 200
    assert p_resp.json()["paused"] is True
    assert p_resp.json()["phase"] == "paused"
    assert pilot_pill.mood("paused") == "halt"

    ev = client.get("/v1/ultron/events").json()
    assert ev["pilot_paused"] is True
    stats = client.get("/v1/ultron/stats").json()
    assert stats["pilot"]["paused"] is True

    count_while_paused = len(calls)
    time.sleep(0.15)
    assert len(calls) == count_while_paused

    # Mouse move while paused must not cancel the run.
    with pm._STOP_LOCK:
        stop_obj = pm._ACTIVE_STOP["stop"]
    assert stop_obj is not None and stop_obj.moved() is False

    r_resp = client.post("/v1/ultron/pilot/resume")
    assert r_resp.status_code == 200
    assert r_resp.json()["resumed"] is True
    assert r_resp.json()["paused"] is False

    worker.join(timeout=3)
    assert not worker.is_alive()
    assert results == ["ab"]
    assert len(calls) == 2
    assert pm.STATE["paused"] is False
    assert pm._RUN.locked() is False


def test_pilot_stop_while_paused_exits_immediately(monkeypatch):
    fake_desktop_control(monkeypatch, types.SimpleNamespace(GLIDE=False))
    monkeypatch.setattr(pm, "_Stop", _ManualStop)
    monkeypatch.setattr(pm, "_stream", lambda msgs, stop=None: iter(['type "a"\n']))
    entered = threading.Event()
    out = []

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            entered.set()
            return 'UNTRUSTED: {"window": "Editor", "elements": ["#1 Edit Body"]}'
        return "Typed into Editor."

    worker = threading.Thread(
        target=lambda: out.extend(pm.run("pause-stop", "type a", run_tool)),
        daemon=True,
    )
    worker.start()
    assert entered.wait(timeout=2)
    assert pm.pause_run("paused") is True
    assert pm.stop_run("Stopped at your request.") is True
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert out == ["Stopped at your request."]
    assert pm.STATE["paused"] is False
    assert pm._RUN.locked() is False


def test_capture_window_clamps_negative_coordinates(monkeypatch):
    seen_cmd = []
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "_select_screenshot_backend", lambda: "scrot")
    monkeypatch.setattr(dcl, "window_geometry", lambda wid: (-20, -10, 120, 90))

    def fake_run(cmd, timeout=10.0):
        seen_cmd.extend(cmd)
        path = cmd[-1]
        with open(path, "wb") as fh:
            fh.write(
                b"\x89PNG\r\n\x1a\n"
                + (13).to_bytes(4, "big")
                + b"IHDR"
                + (100).to_bytes(4, "big")
                + (80).to_bytes(4, "big")
                + b"\x08\x02\x00\x00\x00"
            )
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dcl, "_run_cmd", fake_run)
    shot = dcl.capture_window(99)
    assert shot["box"] == (0, 0, 100, 80)
    assert "0,0,100,80" in seen_cmd

    monkeypatch.setattr(dcl, "window_geometry", lambda wid: (-200, -100, 100, 80))
    with pytest.raises(dcl.DesktopBackendError, match="completely off-screen"):
        dcl.capture_window(99)


def test_linux_instant_shortcuts_and_open_website_hint(monkeypatch):
    recorded = []
    monkeypatch.setattr(b.sys, "platform", "linux")
    def fake_run_tool(conv, name, args, said=""):
        recorded.append((name, args))
        return "Pressed"

    monkeypatch.setattr(b, "_run_tool", fake_run_tool)
    assert b._instant("c", "scroll down") == "Done."
    assert recorded[-1] == ("desktop_keys", {"keys": "pagedown", "app": ""})

    monkeypatch.setattr(pc_control, "_start_menu_shortcuts", lambda: {})
    assert b._instant("c", "open firefox") == "Pressed"
    assert recorded[-1] == ("open_app", {"name": "firefox"})

    monkeypatch.setattr(pc_control.sys, "platform", "linux")
    monkeypatch.setattr(pc_control, "_switch_to_tab", lambda site: False)
    monkeypatch.setattr(pc_control, "_showing", lambda base: True)
    msg = pc_control.run("open_website", {"url_or_search": "github.com"}, "open github")
    assert "Edge" not in msg
    assert "desktop_elements" in msg


def test_linux_focus_falls_back_to_windowfocus_without_ewmh(monkeypatch):
    cmds = []
    monkeypatch.setattr(dcl, "_ensure_x11_ready", lambda: {})
    monkeypatch.setattr(dcl, "_SLEEP", lambda _s: None)
    monkeypatch.setattr(
        dcl,
        "_window_info",
        lambda wid: dcl.WindowInfo(handle=wid, title="App", x=0, y=0, w=200, h=100),
    )

    def fake_run(cmd, timeout=10.0):
        cmds.append(cmd)
        if cmd[:2] in (["xdotool", "windowactivate"], ["xdotool", "getactivewindow"]):
            return types.SimpleNamespace(returncode=1, stdout="", stderr="no EWMH")
        if cmd[:2] == ["xdotool", "windowfocus"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["xdotool", "getwindowfocus"]:
            return types.SimpleNamespace(returncode=0, stdout="42\n", stderr="")
        return types.SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(dcl, "_run_cmd", fake_run)
    assert dcl.focus(42) is True
    assert ["xdotool", "windowfocus", "--sync", "42"] in cmds
    assert ["xdotool", "getwindowfocus"] in cmds
