"""Comprehensive tests for the upgraded Pilot Mode and OmniRoute diagnostics."""

from __future__ import annotations

import json
import threading
import time
import types
from contextlib import contextmanager

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.desktop_fakes import fake_desktop_control
from ultron.server import omniroute_diag as diag
from ultron.server import pilot_mode as pm
from ultron.server import ultron_brain as b


class _NoStop:
    def __init__(self) -> None:
        self.why = ""
        self.quiet_until = 0.0

    def cancel(self, reason: str = "Cancelled.") -> None:
        if not self.why:
            self.why = reason

    def mark(self) -> None:
        pass

    def moved(self) -> bool:
        return bool(self.why)

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    diag.clear_probe_cache()
    monkeypatch.delenv("ULTRON_PROVIDER", raising=False)
    monkeypatch.delenv("OMNIROUTE_API_KEY", raising=False)
    monkeypatch.delenv("OMNIROUTE_LOCAL_FALLBACK", raising=False)
    monkeypatch.setattr(pm, "_SLOW", {"until": 0.0, "model": "", "reason": ""})
    pm._RECENT_TASKS.clear()
    b._DRAFTS.clear()
    pm.STATE.update(
        on=False,
        at=0.0,
        status="",
        step=0,
        since=0.0,
        took=0.0,
        phase="idle",
        run_id="",
        request="",
        round=0,
        plan=[],
        completed_steps=[],
        failed_steps=[],
        last_error="",
        last_error_kind="",
        last_error_hint="",
        active_model="",
        fallback_used=False,
        retries=0,
        stop_requested=False,
        provider=None,
    )
    yield
    diag.clear_probe_cache()
    b._DRAFTS.clear()


def _sse(text: str) -> str:
    return "data: " + json.dumps({"choices": [{"delta": {"content": text}}]})


def _stream_script(monkeypatch, scripts: list[list[object]]):
    """Mock httpx.stream with a sequence of scripted SSE lines / exceptions."""
    asked: list[dict] = []
    idx = {"n": 0}

    @contextmanager
    def fake_stream(_method, url, json=None, headers=None, timeout=None):  # noqa: A002
        asked.append(
            {"url": url, "model": (json or {}).get("model"), "headers": headers or {}}
        )
        items = scripts[min(idx["n"], len(scripts) - 1)]
        idx["n"] += 1

        def raise_for_status():
            for item in items:
                if isinstance(item, httpx.HTTPStatusError):
                    raise item

        def iter_lines():
            for item in items:
                if isinstance(item, Exception):
                    raise item
                yield str(item)

        yield types.SimpleNamespace(
            raise_for_status=raise_for_status,
            iter_lines=iter_lines,
        )

    monkeypatch.setattr(httpx, "stream", fake_stream)
    return asked


def _http_error(
    status: int,
    body: dict | str = "",
    url: str = "http://127.0.0.1:20128/v1/chat/completions",
):
    req = httpx.Request("POST", url)
    if isinstance(body, dict):
        resp = httpx.Response(status, json=body, request=req)
    else:
        resp = httpx.Response(status, text=body, request=req)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


# -- 1. OmniRoute connectivity, auth, and model verification -------------------


def test_probe_omniroute_unavailable_refused_and_timeout(monkeypatch):
    for exc in (httpx.ConnectError("refused"), httpx.ConnectTimeout("timed out")):
        monkeypatch.setattr(
            httpx, "get", lambda *_a, _e=exc, **_kw: (_ for _ in ()).throw(_e)
        )
        info = diag.probe_provider(
            chat_url="http://127.0.0.1:20128/v1/chat/completions",
            headers={},
            configured_model="ultron-free",
            force_refresh=True,
        )
        assert info["reachable"] is False
        assert info["connected"] is False
        assert info["state"] == diag.ERR_UNREACHABLE
        assert info["cloud_auth_set"] is False
        assert "OmniRoute is not running or is unreachable" in info["message"]


def test_probe_omniroute_available_without_auth_treats_cloud_auth_false_as_info(
    monkeypatch,
):
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            200,
            json={"data": [{"id": "nvidia/qwen/qwen4-35b-a3b"}, {"id": "other"}]},
            request=httpx.Request("GET", url),
        ),
    )
    info = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="nvidia/qwen/qwen4-35b-a3b",
        force_refresh=True,
    )
    assert info["reachable"] is True
    assert info["connected"] is True
    assert info["state"] == "connected"
    assert info["cloud_auth_set"] is False  # informational only, NOT an error
    assert info["auth_required"] is False
    assert info["auth_ok"] is True
    assert info["model_available"] is True


def test_probe_auth_required_and_successful_never_leaks_secret(monkeypatch):
    secret = "omni-super-secret-token-987654"
    seen_headers = {}

    def fake_get(url, headers=None, **_kw):
        seen_headers.update(headers or {})
        if not headers or headers.get("Authorization") != f"Bearer {secret}":
            return httpx.Response(
                401,
                json={"error": {"message": "API key required"}},
                request=httpx.Request("GET", url),
            )
        return httpx.Response(
            200,
            json={"data": [{"id": "model-a"}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx, "get", fake_get)

    unauth = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="model-a",
        force_refresh=True,
    )
    assert unauth["reachable"] is True
    assert unauth["connected"] is False
    assert unauth["auth_required"] is True
    assert unauth["auth_ok"] is False
    assert unauth["state"] == diag.ERR_AUTH_REQUIRED
    assert "OMNIROUTE_API_KEY" in unauth["message"]

    authed = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={"Authorization": f"Bearer {secret}"},
        configured_model="model-a",
        force_refresh=True,
    )
    assert authed["connected"] is True
    assert authed["auth_ok"] is True
    assert authed["cloud_auth_set"] is True
    assert secret not in json.dumps(authed)


def test_probe_auth_failure_with_invalid_key_never_leaks_key(monkeypatch):
    bad_key = "sk-bad-secret-key-1234567890"
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            403,
            json={"error": {"message": f"Invalid key {bad_key}"}},
            request=httpx.Request("GET", url),
        ),
    )
    info = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={"Authorization": f"Bearer {bad_key}"},
        configured_model="model-a",
        force_refresh=True,
    )
    assert info["reachable"] is True
    assert info["connected"] is False
    assert info["state"] == diag.ERR_AUTH_FAILED
    assert bad_key not in json.dumps(info)
    assert "rejected authentication" in info["message"]


def test_probe_model_unavailable_does_not_assume_ultron_free_or_replace(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            200,
            json={"data": [{"id": "real-model-1"}, {"id": "real-model-2"}]},
            request=httpx.Request("GET", url),
        ),
    )
    info = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="ultron-free",
        brain_model="real-model-1",
        force_refresh=True,
    )
    assert info["reachable"] is True
    assert info["connected"] is False
    assert info["state"] == diag.ERR_MODEL_UNAVAILABLE
    assert info["model_available"] is False
    assert info["brain_model_available"] is True
    # Configured model must NOT be silently replaced
    assert info["configured_model"] == "ultron-free"
    assert "ultron-free" in info["message"]
    assert "real-model-1" in info["hint"]


def test_probe_timeout_rate_limit_and_invalid_response(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_a, **_kw: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
    )
    timeout_info = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="m",
        force_refresh=True,
    )
    assert timeout_info["state"] == diag.ERR_TIMEOUT
    assert "timed out" in timeout_info["message"]

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(429, request=httpx.Request("GET", url)),
    )
    rl_info = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="m",
        force_refresh=True,
    )
    assert rl_info["state"] == diag.ERR_RATE_LIMITED
    assert "rate-limited" in rl_info["message"]

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            200, text="<html>not json</html>", request=httpx.Request("GET", url)
        ),
    )
    bad_json = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="m",
        force_refresh=True,
    )
    assert bad_json["state"] == diag.ERR_INVALID_RESPONSE
    assert bad_json["connected"] is False

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            200, json={"unexpected": 123}, request=httpx.Request("GET", url)
        ),
    )
    bad_shape = diag.probe_provider(
        chat_url="http://127.0.0.1:20128/v1/chat/completions",
        headers={},
        configured_model="m",
        force_refresh=True,
    )
    assert bad_shape["state"] == diag.ERR_INVALID_RESPONSE
    assert bad_shape["connected"] is False


# -- 2. Streaming, error diagnostics, retries, and local fallback --------------


def test_pilot_stream_uses_configured_model_even_when_omniroute_key_is_set(monkeypatch):
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-omni-key")
    monkeypatch.setattr(pm, "MODEL", "pilot/custom-model")
    monkeypatch.setattr(b, "BRAIN_MODEL", "ultron-free")
    asked = _stream_script(monkeypatch, [[_sse('done "ok"')]])
    assert "".join(pm._stream([])) == 'done "ok"'
    assert asked[0]["model"] == "pilot/custom-model"
    assert asked[0]["headers"].get("Authorization") == "Bearer test-omni-key"


def test_pilot_retries_transient_error_before_output_with_backoff(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(pm, "MODEL", "same")
    monkeypatch.setattr(b, "BRAIN_MODEL", "same")
    monkeypatch.setattr(pm, "RETRY_DELAYS", (0.01, 0.02))
    monkeypatch.setattr(
        pm, "_sleep_interruptible", lambda s, _stop: slept.append(s) or True
    )
    asked = _stream_script(
        monkeypatch,
        [
            [_http_error(503)],
            [httpx.ReadError("reset")],
            [_sse('done "Recovered."')],
        ],
    )
    assert "".join(pm._stream([])) == 'done "Recovered."'
    assert len(asked) == 3
    assert slept == [0.01, 0.02]
    assert pm.STATE["retries"] == 2


@pytest.mark.parametrize(
    "err,expected_kind,expected_phrase",
    [
        (_http_error(401), diag.ERR_AUTH_REQUIRED, "requires authentication"),
        (
            _http_error(404, {"error": {"message": "model not found"}}),
            diag.ERR_MODEL_UNAVAILABLE,
            "unavailable",
        ),
        (_http_error(429), diag.ERR_RATE_LIMITED, "rate-limited"),
        (
            _http_error(400, {"error": {"message": "bad payload"}}),
            diag.ERR_BAD_REQUEST,
            "rejected the request",
        ),
        (httpx.ReadTimeout("timeout"), diag.ERR_TIMEOUT, "timed out"),
    ],
)
def test_pilot_never_retries_non_retryable_errors(
    monkeypatch, err, expected_kind, expected_phrase
):
    monkeypatch.setattr(pm, "MODEL", "m")
    monkeypatch.setattr(b, "BRAIN_MODEL", "m")
    asked = _stream_script(monkeypatch, [[err]])
    with pytest.raises(b._NoBrain, match=expected_phrase):
        list(pm._stream([]))
    assert len(asked) == 1
    assert pm.STATE["last_error_kind"] == expected_kind


def test_pilot_detects_malformed_sse_and_embedded_error_and_stream_drop(monkeypatch):
    monkeypatch.setattr(pm, "MODEL", "m")
    monkeypatch.setattr(b, "BRAIN_MODEL", "m")

    # Malformed JSON in SSE
    _stream_script(monkeypatch, [["data: {not-json"]])
    with pytest.raises(b._NoBrain, match="invalid response"):
        list(pm._stream([]))
    assert pm.STATE["last_error_kind"] == diag.ERR_INVALID_RESPONSE

    # Embedded SSE error payload
    _stream_script(monkeypatch, [['data: {"error":{"message":"model not found"}}']])
    with pytest.raises(b._NoBrain, match="unavailable"):
        list(pm._stream([]))
    assert pm.STATE["last_error_kind"] == diag.ERR_MODEL_UNAVAILABLE

    # Stream dropped AFTER emitting text -> never retries or replays
    asked = _stream_script(
        monkeypatch, [[_sse('click "A"\n'), httpx.ReadError("drop")]]
    )
    gen = pm._stream([])
    assert next(gen) == 'click "A"\n'
    with pytest.raises(httpx.ReadError):
        next(gen)
    assert len(asked) == 1
    assert pm.STATE["last_error_kind"] == diag.ERR_STREAMING_FAILED


def test_pilot_local_fallback_only_when_configured(monkeypatch):
    monkeypatch.setattr(pm, "MODEL", "m")
    monkeypatch.setattr(b, "BRAIN_MODEL", "m")
    local_called = []
    monkeypatch.setattr(
        b,
        "_local_stream",
        lambda msgs: local_called.append(1) or iter(['done "local"']),
    )

    # Not configured -> must NOT call local fallback
    _stream_script(monkeypatch, [[httpx.ConnectError("refused")]])
    with pytest.raises(b._NoBrain, match="unreachable"):
        list(pm._stream([]))
    assert local_called == []

    # Configured -> falls back and records fallback_used
    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "qwen3.5:2b")
    _stream_script(monkeypatch, [[httpx.ConnectError("refused")]])
    assert "".join(pm._stream([])) == 'done "local"'
    assert local_called == [1]
    assert pm.STATE["fallback_used"] is True
    assert pm.STATE["active_model"] == "qwen3.5:2b"


def test_pilot_local_fallback_does_not_mask_auth_failure(monkeypatch):
    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "qwen3.5:2b")
    monkeypatch.setattr(pm, "MODEL", "m")
    monkeypatch.setattr(b, "BRAIN_MODEL", "m")
    local_called = []
    monkeypatch.setattr(
        b, "_local_stream", lambda msgs: local_called.append(1) or iter(["local"])
    )
    _stream_script(monkeypatch, [[_http_error(401)]])
    with pytest.raises(b._NoBrain, match="authentication"):
        list(pm._stream([]))
    assert local_called == []


# -- 3. Planning, validation, duplicate prevention, recovery, cancellation -----


def test_parse_handles_markdown_lists_and_fences():
    assert pm.parse('- click "Equals"') == (
        "click",
        {"id": None, "name": "Equals", "double": False, "right": False},
    )
    assert pm.parse('1. type "42"') == ("type", {"text": "42", "id": None})
    assert pm.parse("```") is None
    assert pm.parse("```pilot") is None


def test_duplicate_actions_and_failed_actions_are_not_repeated(monkeypatch):
    fake_dc = types.SimpleNamespace(GLIDE=False)
    fake_desktop_control(monkeypatch, fake_dc)
    monkeypatch.setattr(pm, "_Stop", _NoStop)
    replies = iter(
        [
            'click "Submit"\nclick "Submit"\n',  # duplicate in same round -> only once
            'click "Broken"\ntype "should-not-run"\n',  # failure stops rest of batch
            'click "Broken"\ndone "Stopped cleanly."',  # failed action skipped next round
        ]
    )
    monkeypatch.setattr(pm, "_stream", lambda msgs, stop=None: iter([next(replies)]))

    actions = []

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            return 'UNTRUSTED: {"window": "Form", "elements": ["#1 Button Submit"]}'
        actions.append((name, args))
        if args.get("name") == "Broken":
            return "I couldn't find “Broken” in Form."
        return "Clicked Submit."

    said = list(pm.run("dup", "submit the form", run_tool))
    assert said == ["Stopped cleanly."]
    assert actions == [
        ("desktop_click", {"name": "Submit", "app": "Form"}),
        ("desktop_click", {"name": "Broken", "app": "Form"}),
    ]
    assert pm.STATE["phase"] == "completed"
    assert len(pm.STATE["failed_steps"]) == 1


def test_non_app_open_phrases_do_not_bypass_model(monkeypatch):
    fake_dc = types.SimpleNamespace(GLIDE=False)
    fake_desktop_control(monkeypatch, fake_dc)
    monkeypatch.setattr(pm, "_Stop", _NoStop)
    monkeypatch.setattr(
        pm, "_stream", lambda msgs, stop=None: iter(['done "Looked first."'])
    )
    calls = []

    def run_tool(conv, name, args, said=""):
        calls.append((name, args))
        return 'UNTRUSTED: {"window": "Edge", "elements": []}'

    said = list(pm.run("open1", "open the first result", run_tool))
    assert said == ["Looked first."]
    assert calls[0][0] == "desktop_elements"


def test_programmatic_stop_and_set_on_false_cancel_active_run(monkeypatch):
    fake_dc = types.SimpleNamespace(GLIDE=False)
    fake_desktop_control(monkeypatch, fake_dc)
    monkeypatch.setattr(pm, "_Stop", _NoStop)

    def slow_stream(msgs, stop=None):
        yield "wait 2500\n"
        yield 'click "Never"\n'

    monkeypatch.setattr(pm, "_stream", slow_stream)
    executed = []

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            return 'UNTRUSTED: {"window": "App", "elements": []}'
        executed.append(name)
        return "ok"

    pm.set_on(True)
    timer = threading.Timer(0.1, pm.stop_run, args=("Stopped via API.",))
    timer.start()
    began = time.monotonic()
    said = list(pm.run("cancel1", "wait and click", run_tool))
    timer.join(timeout=1.0)
    assert time.monotonic() - began < 1.5
    assert said == ["Stopped via API."]
    assert executed == []
    assert pm.STATE["phase"] == "cancelled"
    assert not pm._RUN.locked()


def test_risky_action_without_draft_does_not_crash(monkeypatch):
    fake_dc = types.SimpleNamespace(GLIDE=False)
    fake_desktop_control(monkeypatch, fake_dc)
    monkeypatch.setattr(pm, "_Stop", _NoStop)
    monkeypatch.setattr(
        pm, "_stream", lambda msgs, stop=None: iter(['click "Delete"\n'])
    )

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            return 'UNTRUSTED: {"window": "App", "elements": []}'
        return "Prepared but NOT done yet; the user must confirm."

    said = list(pm.run("nodraft", "delete it", run_tool))
    assert "Say yes" in said[0]
    assert pm.STATE["phase"] == "waiting_confirm"


def test_http_pilot_status_and_stop_routes(monkeypatch):
    app = FastAPI()
    app.include_router(b.ultron_router)
    client = TestClient(app, base_url="http://127.0.0.1:8000")

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            200,
            json={"data": [{"id": pm.MODEL}]},
            request=httpx.Request("GET", url),
        ),
    )
    r = client.get("/v1/ultron/pilot/status?refresh=true")
    assert r.status_code == 200
    body = r.json()
    assert body["provider"]["connected"] is True
    assert body["provider"]["cloud_auth_set"] is False
    assert body["phase"] == "idle"

    ev = client.get("/v1/ultron/events").json()
    assert ev["pilot_provider_connected"] is True
    assert "pilot_phase" in ev

    stats = client.get("/v1/ultron/stats").json()
    assert stats["provider"]["connected"] is True
    assert stats["pilot"]["phase"] == "idle"

    stop_r = client.post("/v1/ultron/pilot/stop?off=true")
    assert stop_r.status_code == 200
    assert stop_r.json()["on"] is False


def test_pilot_status_refresh_clears_stale_provider_error(monkeypatch):
    pm.STATE.update(
        on=True,
        at=time.time(),
        phase="failed",
        status="failed",
        last_error="OmniRoute is not reachable.",
        last_error_kind=diag.ERR_UNREACHABLE,
        last_error_hint="Start OmniRoute.",
    )
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_kw: httpx.Response(
            200,
            json={"data": [{"id": pm.MODEL}]},
            request=httpx.Request("GET", url),
        ),
    )
    body = pm.status(refresh=True)
    assert body["provider"]["connected"] is True
    assert body["last_error"] == ""
    assert body["last_error_kind"] == ""
    assert body["phase"] == "ready"


# -- 4. Practical long-running stability test ----------------------------------


def test_long_running_pilot_stability_no_leaks_or_stuck_locks(monkeypatch):
    """Run 60 mixed Pilot runs (success, timeout, malformed SSE, rate limit,
    cancellation, duplicate steps) and confirm bounded memory, zero leaked locks,
    and stable thread count."""
    fake_dc = types.SimpleNamespace(GLIDE=False)
    fake_desktop_control(monkeypatch, fake_dc)
    monkeypatch.setattr(pm, "_Stop", _NoStop)
    monkeypatch.setattr(pm, "MODEL", "m")
    monkeypatch.setattr(b, "BRAIN_MODEL", "m")
    monkeypatch.setattr(pm, "RETRY_DELAYS", ())

    base_threads = threading.active_count()
    real_stream = pm._stream

    def run_tool(conv, name, args, said=""):
        if name == "desktop_elements":
            return 'UNTRUSTED: {"window": "Calc", "elements": ["#1 Button Equals"]}'
        return "ok"

    for i in range(60):
        mode = i % 5
        if mode == 0:
            _stream_script(
                monkeypatch,
                [
                    [
                        _sse('click "Equals"\n'),
                        _sse('click "Equals"\n'),
                        _sse('done "42"'),
                    ]
                ],
            )
        elif mode == 1:
            _stream_script(monkeypatch, [[httpx.ReadTimeout("timeout")]])
        elif mode == 2:
            _stream_script(monkeypatch, [["data: {broken-json"]])
        elif mode == 3:
            _stream_script(monkeypatch, [[_http_error(429)]])
        else:

            def cancel_stream(msgs, stop=None):
                pm.stop_run("stress cancel")
                yield 'click "Never"\n'

            monkeypatch.setattr(pm, "_stream", cancel_stream)

        out = list(pm.run("stress", f"task {i}", run_tool))
        assert out, f"run {i} produced no output"
        assert not pm._RUN.locked(), f"lock leaked on run {i}"
        if mode == 4:
            monkeypatch.setattr(pm, "_stream", real_stream)

    time.sleep(0.15)
    assert threading.active_count() <= base_threads + 2
    assert len(pm._RECENT_TASKS["stress"]) == pm.MAX_HISTORY_PER_CONV
