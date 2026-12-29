"""OmniRoute & AI provider connectivity, model verification, and error diagnostics.

Provides structured, secret-free diagnostics for Pilot Mode, the Ultron brain,
HTTP status routes, and ``ultron doctor``. Never reports a provider as connected
unless an actual check succeeded, never exposes credentials, and never silently
replaces the user's configured model.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from ultron.engine.openai_compat_engines import normalize_openai_base_url
from ultron.server.ultron_safety import redact

# Diagnostic error kinds (stable strings for backend, tests, and HUD UI).
ERR_NONE = ""
ERR_UNREACHABLE = "unreachable"
ERR_AUTH_REQUIRED = "auth_required"
ERR_AUTH_FAILED = "auth_failed"
ERR_MODEL_UNAVAILABLE = "model_unavailable"
ERR_RATE_LIMITED = "rate_limited"
ERR_TIMEOUT = "timeout"
ERR_INVALID_RESPONSE = "invalid_response"
ERR_STREAMING_FAILED = "streaming_failed"
ERR_OVERLOADED = "overloaded"
ERR_BAD_REQUEST = "bad_request"
ERR_UNKNOWN = "unknown"

_MODEL_ERROR_HINTS = (
    "model not found",
    "model_not_found",
    "unknown model",
    "does not exist",
    "no such model",
    "model unavailable",
    "not available",
    "no healthy deployment",
    "no providers available",
    "invalid model",
)

_AUTH_ERROR_HINTS = (
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "authentication",
    "api key required",
    "missing api key",
    "forbidden",
)

_RATE_LIMIT_HINTS = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota exceeded",
)

_DEFAULT_OMNIROUTE = "http://127.0.0.1:20128"
_PROBE_CACHE_TTL_S = 15.0
_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, str, str, bool], tuple[float, dict[str, Any]]] = {}


def is_omniroute_url(url: str, omniroute_base: str | None = None) -> bool:
    """Return True when *url* targets the configured OmniRoute endpoint."""
    if not url:
        return False
    base = normalize_openai_base_url(
        omniroute_base or os.environ.get("OMNIROUTE_URL", _DEFAULT_OMNIROUTE)
    )
    target = url.rstrip("/")
    return target == base or target.startswith(base + "/")


def _extract_error_text(exc: Exception) -> str:
    """Extract a short, redacted error message from an exception/HTTP response."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            body = exc.response.text or ""
        except Exception:
            try:
                body = exc.response.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    err = parsed.get("error")
                    if isinstance(err, dict):
                        body = str(err.get("message") or err.get("code") or body)
                    elif isinstance(err, str):
                        body = err
                    elif parsed.get("detail"):
                        body = str(parsed["detail"])
            except ValueError:
                pass
        return redact(body[:280]).strip()
    return redact(str(exc)[:280]).strip()


def _is_model_error(status: int, detail: str) -> bool:
    lower = detail.lower()
    if status == 404:
        return True
    return status in (400, 422, 503) and any(h in lower for h in _MODEL_ERROR_HINTS)


def _is_auth_missing(headers: dict[str, str]) -> bool:
    auth = headers.get("Authorization", "")
    return auth.strip() == "Bearer"


def _has_auth_header(headers: dict[str, str]) -> bool:
    auth = headers.get("Authorization", "").strip()
    return bool(auth and auth != "Bearer")


def classify_error(
    exc: Exception,
    headers: dict[str, str] | None = None,
    *,
    is_omniroute: bool = False,
    model: str = "",
    streaming: bool = False,
    detail: str = "",
) -> dict[str, str]:
    """Classify a provider exception into ``{kind, message, hint}`` (secret-free)."""
    hdrs = headers or {}
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
    err_text = (detail or _extract_error_text(exc)).strip()
    low = err_text.lower()
    has_key = _has_auth_header(hdrs)
    empty_bearer = _is_auth_missing(hdrs)
    provider = "OmniRoute" if is_omniroute else "my AI provider"
    model_label = f"'{model}'" if model else "the configured model"

    if empty_bearer:
        return {
            "kind": ERR_AUTH_REQUIRED,
            "message": (
                "My AI key is missing. Add your provider's key to cloud-keys.env "
                "and restart me."
            ),
            "hint": "Set the API key in cloud-keys.env or environment variables.",
        }

    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        if is_omniroute:
            return {
                "kind": ERR_UNREACHABLE,
                "message": (
                    "OmniRoute is not running or is unreachable. "
                    "Start OmniRoute (default http://127.0.0.1:20128) or verify OMNIROUTE_URL."
                ),
                "hint": "Check that OmniRoute is running and listening on the configured port.",
            }
        return {
            "kind": ERR_UNREACHABLE,
            "message": (
                "I couldn't connect to my AI provider. "
                "Check your network connection and provider URL."
            ),
            "hint": "Verify internet access and ULTRON_API_BASE / provider settings.",
        }

    if status in (401, 403):
        if is_omniroute and not has_key:
            return {
                "kind": ERR_AUTH_REQUIRED,
                "message": (
                    "OmniRoute requires authentication, but no OMNIROUTE_API_KEY is set. "
                    "Set OMNIROUTE_API_KEY or disable REQUIRE_API_KEY in OmniRoute."
                ),
                "hint": "Configure OMNIROUTE_API_KEY in cloud-keys.env or environment variables.",
            }
        if is_omniroute:
            return {
                "kind": ERR_AUTH_FAILED,
                "message": (
                    "My AI provider didn't accept the key. "
                    "OmniRoute rejected authentication — check OMNIROUTE_API_KEY and restart me."
                ),
                "hint": "Verify OMNIROUTE_API_KEY matches a valid client key in OmniRoute.",
            }
        return {
            "kind": ERR_AUTH_FAILED,
            "message": (
                "My AI provider didn't accept the key. "
                "Check it in cloud-keys.env and restart me."
            ),
            "hint": "Verify the configured provider API key is active and has permission.",
        }

    if status == 429 or any(h in low for h in _RATE_LIMIT_HINTS):
        return {
            "kind": ERR_RATE_LIMITED,
            "message": (
                "I've reached my AI provider's usage limit (rate-limited). "
                "Wait a moment and try again, or switch models."
            ),
            "hint": "Pause briefly before retrying or choose another model/provider.",
        }

    if _is_model_error(status, err_text) or (
        isinstance(exc, ValueError)
        and not isinstance(exc, json.JSONDecodeError)
        and any(h in low for h in _MODEL_ERROR_HINTS)
    ):
        extra = (
            f" Check the models exposed by {provider} (/v1/models)."
            if is_omniroute
            else " Check ULTRON_BRAIN_MODEL / ULTRON_PILOT_MODEL."
        )
        return {
            "kind": ERR_MODEL_UNAVAILABLE,
            "message": f"The configured model {model_label} is unavailable on {provider}.{extra}",
            "hint": f"Verify {model_label} exists on {provider} and update your model setting if needed.",
        }

    if (
        isinstance(exc, ValueError)
        and not isinstance(exc, json.JSONDecodeError)
        and any(h in low for h in _AUTH_ERROR_HINTS)
    ):
        return {
            "kind": ERR_AUTH_FAILED,
            "message": (
                f"{provider} rejected authentication. Check your credentials and restart me."
            ),
            "hint": "Verify your configured API key.",
        }

    if isinstance(
        exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, TimeoutError)
    ):
        return {
            "kind": ERR_TIMEOUT,
            "message": (
                f"The request to {provider} timed out before a response arrived. "
                "Try again, or pick a faster model."
            ),
            "hint": "Check provider latency/load and verify the selected model responds promptly.",
        }

    if isinstance(exc, (json.JSONDecodeError, ValueError)) and "invalid" not in low:
        return {
            "kind": ERR_INVALID_RESPONSE,
            "message": (
                f"{provider} returned an invalid response that I couldn't parse. "
                "Check that the endpoint is OpenAI-compatible."
            ),
            "hint": "Confirm the configured URL serves valid OpenAI-compatible JSON/SSE.",
        }

    if isinstance(
        exc, (httpx.ReadError, httpx.RemoteProtocolError, httpx.LocalProtocolError)
    ):
        return {
            "kind": ERR_STREAMING_FAILED,
            "message": (
                f"Streaming failed while reading from {provider}. "
                "The connection was interrupted — try again in a moment."
            ),
            "hint": "Check provider stability or retry the request once the service settles.",
        }

    if status >= 500:
        return {
            "kind": ERR_OVERLOADED,
            "message": (
                f"My AI provider is overloaded right now (HTTP {status}). "
                "Try again in a moment."
            ),
            "hint": "Temporary server issue; retry shortly or switch to a backup provider.",
        }

    if streaming and "stream" in low:
        return {
            "kind": ERR_STREAMING_FAILED,
            "message": (f"Streaming failed from {provider}. Try again in a moment."),
            "hint": "Verify the provider supports streaming chat completions.",
        }

    if any(h in low for h in _AUTH_ERROR_HINTS):
        return {
            "kind": ERR_AUTH_FAILED,
            "message": (
                f"{provider} rejected authentication. Check your credentials and restart me."
            ),
            "hint": "Verify your configured API key.",
        }

    if status == 400 or status == 422:
        suffix = f" ({err_text})" if err_text else ""
        label = provider[:1].upper() + provider[1:]
        return {
            "kind": ERR_BAD_REQUEST,
            "message": (
                f"{label} rejected the request as invalid (HTTP {status}){suffix}."
            ),
            "hint": "Verify the model name and provider compatibility.",
        }

    if status:
        return {
            "kind": ERR_UNKNOWN,
            "message": f"An unexpected error occurred talking to {provider} (HTTP {status}).",
            "hint": "Check provider status and retry.",
        }

    if isinstance(exc, ValueError):
        return {
            "kind": ERR_INVALID_RESPONSE,
            "message": f"{provider} returned an invalid response. Check the endpoint URL.",
            "hint": "Verify the endpoint returns valid OpenAI-compatible data.",
        }

    return {
        "kind": ERR_UNKNOWN,
        "message": (
            f"An unknown provider error occurred talking to {provider}. "
            "Check that it is running and reachable."
        ),
        "hint": "Re-check provider connectivity and configured model.",
    }


def is_retryable_error(exc: Exception, *, detail: str = "") -> bool:
    """True only for transient network/server errors safe to retry before output."""
    if isinstance(
        exc, (httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError)
    ):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (400, 401, 403, 404, 422, 429):
            return False
        if status in (500, 502, 503, 504):
            err_text = detail or _extract_error_text(exc)
            return not _is_model_error(status, err_text)
    return False


def _parse_models_payload(payload: Any) -> list[str] | None:
    """Extract model IDs from an OpenAI ``/v1/models`` JSON payload, or None if invalid."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, list):
        ids: list[str] = []
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                mid = item["id"].strip()
                if mid:
                    ids.append(mid)
            elif isinstance(item, str) and item.strip():
                ids.append(item.strip())
        return ids
    models = payload.get("models")
    if isinstance(models, list):
        ids = []
        for item in models:
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if mid:
                    ids.append(mid)
            elif isinstance(item, str) and item.strip():
                ids.append(item.strip())
        return ids
    return None


def _base_from_chat_url(url: str) -> str:
    """Convert ``.../v1/chat/completions`` or ``.../chat/completions`` to API base."""
    stripped = url.rstrip("/")
    if stripped.endswith("/chat/completions"):
        stripped = stripped[: -len("/chat/completions")]
    return stripped.rstrip("/")


def _models_url_from_chat_url(url: str) -> str:
    return f"{_base_from_chat_url(url)}/models"


def _root_url(base: str) -> str:
    parsed = urlparse(base)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/"
    return base.rstrip("/") + "/"


def clear_probe_cache() -> None:
    with _CACHE_LOCK:
        _PROBE_CACHE.clear()


def probe_provider(
    *,
    chat_url: str,
    headers: dict[str, str],
    configured_model: str,
    brain_model: str = "",
    is_omniroute: bool = True,
    provider_name: str = "omniroute",
    timeout: float = 3.0,
    force_refresh: bool = False,
    local_fallback: str = "",
) -> dict[str, Any]:
    """Actively probe provider reachability, auth status, and model availability.

    Never claims ``connected: True`` unless an actual HTTP check verified the
    provider. Never returns or logs API keys.
    """
    auth_configured = _has_auth_header(headers)
    cache_key = (chat_url, configured_model, brain_model, auth_configured)
    now = time.time()
    if not force_refresh:
        with _CACHE_LOCK:
            cached = _PROBE_CACHE.get(cache_key)
            if cached and now - cached[0] < _PROBE_CACHE_TTL_S:
                return dict(cached[1])

    models_url = _models_url_from_chat_url(chat_url)
    base_url = _base_from_chat_url(chat_url)
    result: dict[str, Any] = {
        "provider": provider_name,
        "base_url": base_url,
        "models_url": models_url,
        "is_omniroute": is_omniroute,
        "checked_at": now,
        "reachable": False,
        "connected": False,
        "state": ERR_UNREACHABLE,
        "auth_configured": auth_configured,
        # Diagnostic metadata only: false is NOT automatically an error.
        "cloud_auth_set": auth_configured,
        "auth_required": None,
        "auth_ok": None,
        "configured_model": configured_model,
        "brain_model": brain_model or configured_model,
        "model_available": None,
        "brain_model_available": None,
        "available_models": [],
        "available_model_count": 0,
        "local_fallback_configured": bool(local_fallback.strip()),
        "local_fallback_model": local_fallback.strip(),
        "latency_ms": 0,
        "message": "",
        "hint": "",
    }

    if _is_auth_missing(headers):
        info = classify_error(
            httpx.HTTPStatusError(
                "missing key",
                request=httpx.Request("GET", models_url),
                response=httpx.Response(401),
            ),
            headers,
            is_omniroute=is_omniroute,
            model=configured_model,
        )
        result.update(
            state=info["kind"],
            auth_required=True,
            auth_ok=False,
            message=info["message"],
            hint=info["hint"],
        )
        _store_cache(cache_key, now, result)
        return result

    started = time.monotonic()
    http_timeout = httpx.Timeout(timeout, connect=min(timeout, 2.5))
    try:
        r = httpx.get(models_url, headers=headers, timeout=http_timeout)
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        info = classify_error(
            exc, headers, is_omniroute=is_omniroute, model=configured_model
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result
    except (
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.PoolTimeout,
        TimeoutError,
    ) as exc:
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        info = classify_error(
            exc, headers, is_omniroute=is_omniroute, model=configured_model
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result
    except httpx.HTTPError as exc:
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        info = classify_error(
            exc, headers, is_omniroute=is_omniroute, model=configured_model
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result

    # We received an HTTP response: the host itself is reachable.
    result["reachable"] = True
    result["http_status"] = r.status_code

    if r.status_code in (401, 403):
        info = classify_error(
            httpx.HTTPStatusError(
                f"HTTP {r.status_code}",
                request=r.request,
                response=r,
            ),
            headers,
            is_omniroute=is_omniroute,
            model=configured_model,
        )
        result.update(
            state=info["kind"],
            auth_required=True,
            auth_ok=False,
            message=info["message"],
            hint=info["hint"],
        )
        _store_cache(cache_key, now, result)
        return result

    if r.status_code == 429:
        info = classify_error(
            httpx.HTTPStatusError("rate limited", request=r.request, response=r),
            headers,
            is_omniroute=is_omniroute,
            model=configured_model,
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result

    if r.status_code >= 500:
        info = classify_error(
            httpx.HTTPStatusError(
                f"HTTP {r.status_code}", request=r.request, response=r
            ),
            headers,
            is_omniroute=is_omniroute,
            model=configured_model,
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result

    if r.status_code >= 400:
        info = classify_error(
            httpx.HTTPStatusError(
                f"HTTP {r.status_code}", request=r.request, response=r
            ),
            headers,
            is_omniroute=is_omniroute,
            model=configured_model,
        )
        # /v1/models missing on some custom servers does not mean chat is down,
        # but we still do not report connected=True without verification.
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result

    try:
        payload = r.json()
    except ValueError as exc:
        info = classify_error(
            exc, headers, is_omniroute=is_omniroute, model=configured_model
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result

    models = _parse_models_payload(payload)
    if models is None:
        info = classify_error(
            ValueError("missing models data list"),
            headers,
            is_omniroute=is_omniroute,
            model=configured_model,
        )
        result.update(state=info["kind"], message=info["message"], hint=info["hint"])
        _store_cache(cache_key, now, result)
        return result

    result["auth_ok"] = True
    result["auth_required"] = False if not auth_configured else None
    result["available_models"] = models[:50]
    result["available_model_count"] = len(models)

    model_ok = bool(configured_model and configured_model in models)
    brain_target = brain_model or configured_model
    brain_ok = bool(brain_target and brain_target in models)
    result["model_available"] = model_ok
    result["brain_model_available"] = brain_ok

    if model_ok:
        result.update(
            connected=True,
            state="connected",
            message=(
                f"Connected to {provider_name} ({result['latency_ms']} ms). "
                f"Model '{configured_model}' is available."
            ),
            hint="",
        )
    else:
        provider_label = "OmniRoute" if is_omniroute else provider_name
        sample = ", ".join(models[:5])
        hint = (
            f"Available models ({len(models)}): {sample}."
            if sample
            else f"{provider_label} returned an empty model list (/v1/models)."
        )
        if brain_model and brain_model != configured_model and brain_ok:
            message = (
                f"Connected to {provider_label}, but configured Pilot model "
                f"'{configured_model}' is unavailable (brain model '{brain_model}' is available)."
            )
        else:
            message = (
                f"{provider_label} is reachable, but configured model "
                f"'{configured_model}' is unavailable."
            )
        result.update(
            connected=False,
            state=ERR_MODEL_UNAVAILABLE,
            message=message,
            hint=hint,
        )

    _store_cache(cache_key, now, result)
    return result


def _store_cache(
    key: tuple[str, str, str, bool], ts: float, value: dict[str, Any]
) -> None:
    with _CACHE_LOCK:
        if len(_PROBE_CACHE) > 32:
            _PROBE_CACHE.clear()
        _PROBE_CACHE[key] = (ts, dict(value))
