"""The dashboard served by `ultron serve` may call Ultron on any port."""

import pytest

pytest.importorskip("fastapi")

from fastapi import HTTPException
from starlette.requests import Request

from ultron.server.ultron_brain import _check


def _request(host: str, origin: str) -> Request:
    headers = [(b"host", host.encode()), (b"origin", origin.encode())]
    return Request({"type": "http", "headers": headers})


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:9123"])
def test_own_page_is_allowed(host):
    _check(_request(host, f"http://{host}"))


@pytest.mark.parametrize(
    "host, origin",
    [
        ("127.0.0.1:8000", "http://evil.example"),
        ("127.0.0.1:8000", "http://127.0.0.1:9999"),  # another local app
        ("evil.example", "http://evil.example"),  # DNS rebinding
    ],
)
def test_other_pages_are_refused(host, origin):
    with pytest.raises(HTTPException) as refused:
        _check(_request(host, origin))
    assert refused.value.status_code == 403
