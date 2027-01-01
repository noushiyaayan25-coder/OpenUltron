"""Streamed chunks without choices must not break the reply."""

import asyncio

import httpx
import pytest

from ultron.core.types import Message, Role
from ultron.engine.openai_compat_engines import OmniRouteEngine


def _engine(body: str) -> OmniRouteEngine:
    engine = OmniRouteEngine()
    engine._async_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=body)
    )
    return engine


def _read(engine: OmniRouteEngine, method: str) -> str:
    async def run() -> str:
        out = ""
        stream = getattr(engine, method)(
            [Message(role=Role.USER, content="hi")], model="combo"
        )
        async for item in stream:
            out += item if isinstance(item, str) else item.content or ""
        return out

    return asyncio.run(run())


@pytest.mark.parametrize("method", ["stream", "stream_full"])
def test_empty_choices_are_skipped(monkeypatch, method):
    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "")
    body = (
        'data: {"choices": []}\n\n'
        'data: {"choices": [{"delta": {"content": "hello"}}]}\n\n'
        'data: {"choices": [], "usage": {"total_tokens": 3}}\n\n'
        "data: [DONE]\n\n"
    )
    assert _read(_engine(body), method) == "hello"


@pytest.mark.parametrize("method", ["stream", "stream_full"])
def test_error_inside_the_stream_is_reported(monkeypatch, method):
    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "")
    body = 'data: {"error": {"message": "provider said no"}}\n\n'
    with pytest.raises(RuntimeError, match="provider said no"):
        _read(_engine(body), method)
