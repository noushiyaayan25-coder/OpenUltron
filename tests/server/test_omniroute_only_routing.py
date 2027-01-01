"""With OmniRoute selected, no chat model may skip the combo."""

from ultron.engine.openai_compat_engines import OmniRouteEngine
from ultron.server.routes import _uses_direct_cloud_router


def test_omniroute_never_uses_the_direct_cloud_router():
    engine = OmniRouteEngine()
    for model in ("ultron-pilot-vision", "nvidia/nemotron-test", "gemini-3.8-flash"):
        assert not _uses_direct_cloud_router(engine, model)


def test_camera_vision_uses_the_combo(monkeypatch):
    import base64

    from ultron.server import vision_mode

    calls = []

    def post(url, **kw):
        calls.append((url, kw["json"]["model"]))
        raise RuntimeError("down")

    monkeypatch.setenv("ULTRON_VISION_COMBO", "ultron-pilot-vision")
    monkeypatch.setenv("OMNIROUTE_LOCAL_FALLBACK", "")
    monkeypatch.setenv("NVIDIA_API_KEY", "unused")
    monkeypatch.delenv("OMNIROUTE_HOST", raising=False)
    monkeypatch.delenv("OMNIROUTE_URL", raising=False)
    monkeypatch.setattr(vision_mode.httpx, "post", post)
    image = base64.b64encode(b"\xff\xd8\xff\xe0").decode()

    # a failed look is retried next time, and never goes to a provider directly
    assert vision_mode.look(image, "what?") == ""
    assert vision_mode.look(image, "what?") == ""
    url = "http://127.0.0.1:20128/v1/chat/completions"
    assert calls == [(url, "ultron-pilot-vision")] * 2
