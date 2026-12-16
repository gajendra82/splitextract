"""Vertex AI Gemini client initialization and REST-compatible response helpers."""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Any, Dict, Optional

from pathlib import Path

from dotenv import load_dotenv

try:
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types
except ImportError:  # pragma: no cover - optional runtime dependency
    genai = None  # type: ignore[assignment]
    genai_errors = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]

# Root .env first; tests/.env fills local gaps (STOCK_VISION_TABLE, Vertex creds)
# without overriding an already-exported production environment.
load_dotenv()
_tests_env = Path(__file__).resolve().parents[1] / "tests" / ".env"
if _tests_env.is_file():
    load_dotenv(_tests_env, override=False)

logger = logging.getLogger(__name__)

GOOGLE_GENAI_USE_VERTEXAI = os.getenv(
    "GOOGLE_GENAI_USE_VERTEXAI", "true"
).strip().lower() in {"1", "true", "yes", "on"}
GOOGLE_CLOUD_PROJECT = os.getenv(
    "GOOGLE_CLOUD_PROJECT", "invoice-ai-production"
).strip()
GOOGLE_CLOUD_LOCATION = os.getenv(
    "GOOGLE_CLOUD_LOCATION", "global"
).strip()
GOOGLE_APPLICATION_CREDENTIALS = os.getenv(
    "GOOGLE_APPLICATION_CREDENTIALS", ""
).strip().strip('"').strip("'")
if GOOGLE_APPLICATION_CREDENTIALS:
    # Keep ADC path quote-clean for google-auth.
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = GOOGLE_APPLICATION_CREDENTIALS

# Hard cap on a single Vertex HTTP round-trip (seconds). future.result uses the
# caller timeout; HttpOptions enforces the same bound inside httpx.
_VERTEX_HTTP_TIMEOUT_CAP = int(
    os.getenv("VERTEX_GEMINI_HTTP_TIMEOUT_SECONDS", "180") or "180"
)

_vertex_client: Optional[Any] = None
_vertex_client_initialized = False
_api_key_client: Optional[Any] = None


def _env_flag(name: str, default: bool = True) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _bounded_timeout_seconds(timeout: int) -> int:
    try:
        base = int(timeout or 1)
    except (TypeError, ValueError):
        base = 1
    cap = max(1, int(_VERTEX_HTTP_TIMEOUT_CAP or 180))
    return max(1, min(base, cap))


def _api_key_fallback_enabled() -> bool:
    """Flagged local recovery when Vertex credentials are misconfigured."""
    return _env_flag("GEMINI_API_KEY_FALLBACK_ON_VERTEX_CREDENTIAL_ERROR", False)


def _vertex_credentials_missing() -> bool:
    if not GOOGLE_APPLICATION_CREDENTIALS:
        return False
    return not os.path.exists(GOOGLE_APPLICATION_CREDENTIALS)


def _get_api_key_gemini_client() -> Any:
    global _api_key_client
    if _api_key_client is not None:
        return _api_key_client
    if genai is None:
        raise RuntimeError("google.genai is not installed")
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise FileNotFoundError(
            "Vertex credentials are missing and GEMINI_API_KEY is not set"
        )
    _api_key_client = genai.Client(api_key=api_key, vertexai=False)
    logger.warning(
        "GEMINI_API_KEY_FALLBACK provider=ai_studio reason=missing_vertex_credentials"
    )
    return _api_key_client


def _attach_http_timeout(
    config: Optional[types.GenerateContentConfig],
    timeout_seconds: int,
) -> types.GenerateContentConfig:
    """Ensure GenerateContentConfig carries an httpx timeout (milliseconds)."""
    timeout_ms = max(1, int(timeout_seconds)) * 1000
    http_opts = types.HttpOptions(timeout=timeout_ms)
    if config is None:
        return types.GenerateContentConfig(http_options=http_opts)
    try:
        return config.model_copy(update={"http_options": http_opts})
    except Exception:
        # Older/newer SDK shapes — best-effort mutate.
        try:
            config.http_options = http_opts  # type: ignore[attr-defined]
            return config
        except Exception:
            return types.GenerateContentConfig(http_options=http_opts)


def run_callable_with_timeout(fn, timeout: int, *, label: str = "vertex_gemini"):
    """Run ``fn`` with a wall-clock timeout that does not block on shutdown.

    ``ThreadPoolExecutor.__exit__`` defaults to ``shutdown(wait=True)``, which
    re-blocks after ``future.result(timeout=…)`` fires whenever the worker is
    still stuck on a hung HTTP/socket read. That made Gemini "timeouts"
    ineffective in production (observed ~60s timeout + ~70s shutdown wait).
    """
    timeout = _bounded_timeout_seconds(timeout)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=label[:12] or "vtx")
    future = executor.submit(fn)
    try:
        return future.result(timeout=timeout)
    except FuturesTimeoutError as exc:
        logger.error(
            "vertex_gemini_call_timeout label=%s timeout=%ss "
            "(abandoning worker thread; shutdown wait=False)",
            label,
            timeout,
        )
        raise TimeoutError(f"Gemini request timed out after {timeout}s") from exc
    finally:
        # Never wait for a hung httpx/socket read — release the caller immediately.
        executor.shutdown(wait=False, cancel_futures=True)


class GeminiProviderError(Exception):
    """Retryable Gemini provider throttling (429/503)."""

    def __init__(
        self,
        code: int,
        message: str = "",
        retry_after_seconds: Optional[float] = None,
    ):
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message or f"Gemini provider error {code}")


class GeminiModelNotFoundError(Exception):
    """Publisher model 404. Permanent for this process; not a transient retry."""

    def __init__(self, model: str, message: str = ""):
        self.model = str(model or "")
        self.code = 404
        super().__init__(message or f"Gemini model not found: {self.model}")


_model_not_found_lock = threading.Lock()
_model_not_found: set = set()


def gemini_model_is_unavailable(model: str) -> bool:
    """True after this process has seen a publisher model-not-found 404."""
    with _model_not_found_lock:
        return str(model or "") in _model_not_found


def mark_gemini_model_unavailable(model: str) -> None:
    """Remember a definitive model-not-found 404 so later calls skip HTTP."""
    name = str(model or "").strip()
    if not name:
        return
    with _model_not_found_lock:
        if name in _model_not_found:
            return
        _model_not_found.add(name)
    logger.warning(
        "GEMINI_MODEL_NOT_FOUND model=%s action=stop_retry",
        name,
    )


def clear_gemini_model_unavailable() -> None:
    """Test helper. Production does not clear this within a process."""
    with _model_not_found_lock:
        _model_not_found.clear()


def is_gemini_model_not_found_error(exc: BaseException) -> bool:
    """True only for a publisher-model 404, not for other 404s."""
    if isinstance(exc, GeminiModelNotFoundError):
        return True
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(exc, "status_code", None)
    try:
        code_i = int(code) if code is not None else 0
    except (TypeError, ValueError):
        code_i = 0
    if code_i != 404:
        return False
    text = " ".join(
        str(part or "")
        for part in (
            getattr(exc, "message", None),
            getattr(exc, "status", None),
            exc,
        )
    ).lower()
    return "publisher model" in text and "was not found" in text


def _usage_token_fields(usage: Any) -> Dict[str, int]:
    """Token counts only. Omits a field the response did not return."""
    if usage is None:
        return {}

    def one(*names: str) -> Optional[int]:
        for name in names:
            raw = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
            if raw is None:
                continue
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
        return None

    out: Dict[str, int] = {}
    prompt = one("prompt_token_count", "promptTokenCount")
    candidates = one(
        "candidates_token_count",
        "response_token_count",
        "candidatesTokenCount",
    )
    thoughts = one("thoughts_token_count", "thoughtsTokenCount")
    if prompt is not None:
        out["prompt_token_count"] = prompt
    if candidates is not None:
        out["candidates_token_count"] = candidates
    if thoughts is not None:
        out["thoughts_token_count"] = thoughts
    return out


@dataclass
class GeminiRestResponse:
    """Minimal requests.Response-compatible wrapper for existing parsers."""

    status_code: int
    _data: Dict[str, Any]

    def json(self) -> Dict[str, Any]:
        return self._data


def initialize_vertex_gemini_client() -> Any:
    """Create (or return cached) Vertex AI Gemini client."""
    global _vertex_client, _vertex_client_initialized

    if _vertex_client is not None:
        return _vertex_client

    if genai is None:
        raise RuntimeError(
            "google.genai is not installed; cannot initialize Vertex Gemini client"
        )

    if not _env_flag("GOOGLE_GENAI_USE_VERTEXAI", True):
        logger.warning(
            "GOOGLE_GENAI_USE_VERTEXAI is disabled; Vertex AI client will still be used."
        )

    if not GOOGLE_CLOUD_PROJECT:
        logger.warning("GOOGLE_CLOUD_PROJECT is not set; using fallback project id.")

    if not GOOGLE_APPLICATION_CREDENTIALS:
        logger.info(
            "GOOGLE_APPLICATION_CREDENTIALS not set; relying on Application Default Credentials."
        )

    _vertex_client = genai.Client(
        vertexai=True,
        project=GOOGLE_CLOUD_PROJECT or "invoice-ai-production",
        location=GOOGLE_CLOUD_LOCATION or "global",
    )
    _vertex_client_initialized = True

    logger.info("Using Vertex AI Gemini")
    logger.info("Project: %s", GOOGLE_CLOUD_PROJECT or "invoice-ai-production")
    logger.info("Location: %s", GOOGLE_CLOUD_LOCATION or "global")

    return _vertex_client


def get_vertex_gemini_client() -> Any:
    if _vertex_client is None:
        return initialize_vertex_gemini_client()
    return _vertex_client


def _payload_part_to_sdk(part: Dict[str, Any]) -> types.Part:
    if "text" in part and part["text"] is not None:
        return types.Part(text=str(part["text"]))

    inline = part.get("inline_data") or part.get("inlineData")
    if inline:
        mime_type = (
            inline.get("mime_type")
            or inline.get("mimeType")
            or "image/png"
        )
        raw_data = inline.get("data", "")
        if isinstance(raw_data, str):
            decoded = base64.b64decode(raw_data)
        else:
            decoded = raw_data
        media_resolution = (
            inline.get("media_resolution")
            or inline.get("mediaResolution")
        )
        # flash-lite / current google-genai Part.from_bytes rejects media_resolution.
        part_kwargs = {"data": decoded, "mime_type": mime_type}
        if media_resolution is not None:
            try:
                return types.Part.from_bytes(
                    **part_kwargs, media_resolution=media_resolution
                )
            except TypeError:
                pass
        return types.Part.from_bytes(**part_kwargs)

    raise ValueError(f"Unsupported Gemini payload part: {part!r}")


def payload_to_generate_config(payload: Dict[str, Any]) -> Optional[types.GenerateContentConfig]:
    gen_cfg = payload.get("generationConfig") or payload.get("generation_config") or {}
    if not gen_cfg:
        return None

    kwargs: Dict[str, Any] = {}
    if "temperature" in gen_cfg:
        kwargs["temperature"] = gen_cfg["temperature"]
    max_tokens = gen_cfg.get("maxOutputTokens", gen_cfg.get("max_output_tokens"))
    if max_tokens is not None:
        kwargs["max_output_tokens"] = max_tokens

    mime = gen_cfg.get("responseMimeType") or gen_cfg.get("response_mime_type")
    if mime:
        kwargs["response_mime_type"] = mime
    schema = gen_cfg.get("responseSchema") or gen_cfg.get("response_schema")
    if schema is not None:
        kwargs["response_schema"] = schema

    thinking = gen_cfg.get("thinkingConfig") or gen_cfg.get("thinking_config")
    if thinking is not None:
        if isinstance(thinking, dict):
            budget = thinking.get("thinkingBudget", thinking.get("thinking_budget", 0))
            include = thinking.get("includeThoughts", thinking.get("include_thoughts"))
            kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_budget=budget,
                include_thoughts=include,
            )
        else:
            kwargs["thinking_config"] = thinking

    media = gen_cfg.get("mediaResolution") or gen_cfg.get("media_resolution")
    if media is not None:
        kwargs["media_resolution"] = media

    return types.GenerateContentConfig(**kwargs) if kwargs else None


_VERTEX_ERROR_APPROVED_KEYS = {
    "code",
    "status",
    "message",
    "quotametric",
    "quota_metric",
    "quotaid",
    "quota_id",
    "quotalimit",
    "quota_limit",
    "quotalimitvalue",
    "quota_limit_value",
    "retrydelay",
    "retry_delay",
    "retryinfo",
    "retry_info",
    "reason",
    "@type",
}
_VERTEX_ERROR_CONTAINER_KEYS = {
    "error",
    "details",
    "metadata",
    "violations",
}
_VERTEX_ERROR_DENIED_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
    "set_cookie",
    "private_key",
    "privatekey",
    "private_key_id",
    "api_key",
    "apikey",
    "access_token",
    "id_token",
    "refresh_token",
    "client_secret",
    "password",
    "secret",
    "credential",
    "credentials",
    "bearer",
    "token",
}
_VERTEX_SAFE_HEADER_EXACT = {"retry-after", "x-goog-retry-info"}
_VERTEX_ERROR_VALUE_MAX_LEN = 400


def _vertex_error_key_norm(key: Any) -> str:
    return str(key or "").strip().lower().replace("-", "_")


def _vertex_error_value_is_sensitive(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if text.startswith("-----BEGIN"):
        return True
    if text.lower().startswith("bearer "):
        return True
    if text.startswith("AIza"):
        return True
    return False


def _vertex_error_clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _VERTEX_ERROR_VALUE_MAX_LEN:
        return value[:_VERTEX_ERROR_VALUE_MAX_LEN] + "…"
    return value


def _sanitize_vertex_error_details(value: Any) -> Any:
    """Keep only quota/capacity diagnostic fields from a Google APIError body."""
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            norm = _vertex_error_key_norm(key)
            if norm in _VERTEX_ERROR_DENIED_KEYS or "authorization" in norm:
                continue
            if _vertex_error_value_is_sensitive(raw_val):
                continue
            if norm in _VERTEX_ERROR_APPROVED_KEYS or key == "@type":
                cleaned[key] = _sanitize_vertex_error_details(raw_val)
            elif norm in _VERTEX_ERROR_CONTAINER_KEYS:
                nested = _sanitize_vertex_error_details(raw_val)
                if nested not in (None, {}, []):
                    cleaned[key] = nested
        return cleaned
    if isinstance(value, list):
        items = [
            _sanitize_vertex_error_details(item)
            for item in value
        ]
        return [item for item in items if item not in (None, {}, [])]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return _vertex_error_clip(value)
    return None


def _safe_vertex_error_headers(response: Any) -> Dict[str, str]:
    headers = getattr(response, "headers", None) if response is not None else None
    if headers is None:
        return {}
    try:
        items = headers.items()
    except Exception:
        return {}
    safe: Dict[str, str] = {}
    for raw_key, raw_val in items:
        key = str(raw_key)
        low = key.lower()
        norm = _vertex_error_key_norm(key)
        if norm in _VERTEX_ERROR_DENIED_KEYS or "authorization" in low:
            continue
        if low not in _VERTEX_SAFE_HEADER_EXACT and "quota" not in low:
            continue
        if _vertex_error_value_is_sensitive(raw_val):
            continue
        safe[key] = str(_vertex_error_clip(raw_val))
    return safe


def _vertex_provider_error_diag(exc: Any, model: str) -> Dict[str, Any]:
    """Build a journal-safe diagnostic payload from google-genai APIError."""
    details = _sanitize_vertex_error_details(getattr(exc, "details", None))
    headers = _safe_vertex_error_headers(getattr(exc, "response", None))
    payload: Dict[str, Any] = {
        "event": "VERTEX_GEMINI_PROVIDER_ERROR",
        "http_code": getattr(exc, "code", None),
        "status": getattr(exc, "status", None),
        "message": _vertex_error_clip(getattr(exc, "message", None)),
        "model": model,
        "project": GOOGLE_CLOUD_PROJECT or None,
        "location": GOOGLE_CLOUD_LOCATION or None,
    }
    if details not in (None, {}, []):
        payload["details"] = details
    if headers:
        payload["headers"] = headers
    return payload


def _parse_retry_delay_seconds(value: Any) -> Optional[float]:
    """Numeric Retry-After or a Google retryDelay like ``33s``. HTTP dates are ignored."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds if seconds > 0 else None
    text = str(value).strip().lower()
    if text.endswith("s"):
        text = text[:-1].strip()
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _retry_delay_in_details(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        for key, raw in value.items():
            norm = _vertex_error_key_norm(key)
            if norm in {"retry_delay", "retrydelay", "retry_after"}:
                parsed = _parse_retry_delay_seconds(raw)
                if parsed is not None:
                    return parsed
            found = _retry_delay_in_details(raw)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _retry_delay_in_details(item)
            if found is not None:
                return found
    return None


def retry_after_seconds_from_api_error(exc: Any) -> Optional[float]:
    """Provider wait hint. Not applied as a cap; callers bound it by the deadline."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers is not None:
        try:
            pairs = headers.items() if hasattr(headers, "items") else []
        except Exception:
            pairs = []
        for key, raw in pairs:
            if str(key).strip().lower() == "retry-after":
                parsed = _parse_retry_delay_seconds(raw)
                if parsed is not None:
                    return parsed
    return _retry_delay_in_details(getattr(exc, "details", None))


def _log_vertex_provider_error(exc: Any, model: str) -> None:
    diag = _vertex_provider_error_diag(exc, model)
    logger.warning(
        "VERTEX_GEMINI_PROVIDER_ERROR %s",
        json.dumps(diag, default=str, sort_keys=True),
    )


def payload_to_contents(payload: Dict[str, Any]):
    contents = payload.get("contents") or []
    sdk_contents = []
    for item in contents:
        parts = item.get("parts") or []
        sdk_parts = [_payload_part_to_sdk(part) for part in parts]
        role = item.get("role") or "user"
        sdk_contents.append(types.Content(role=role, parts=sdk_parts))
    return sdk_contents


def sdk_response_to_rest_dict(response) -> Dict[str, Any]:
    text = (getattr(response, "text", None) or "").strip()
    finish_reason = None
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        finish_reason = getattr(candidates[0], "finish_reason", None)
        if finish_reason is not None:
            finish_reason = str(finish_reason)
    if not text:
        if candidates:
            content = getattr(candidates[0], "content", None)
            parts = getattr(content, "parts", None) or []
            text = "".join(getattr(part, "text", "") or "" for part in parts).strip()

    usage_metadata: Dict[str, Any] = {}
    counted = _usage_token_fields(getattr(response, "usage_metadata", None))
    if "prompt_token_count" in counted:
        usage_metadata["promptTokenCount"] = counted["prompt_token_count"]
    if "candidates_token_count" in counted:
        usage_metadata["candidatesTokenCount"] = counted["candidates_token_count"]
    if "thoughts_token_count" in counted:
        usage_metadata["thoughtsTokenCount"] = counted["thoughts_token_count"]

    return {
        "candidates": [
            {
                "content": {"parts": [{"text": text}]},
                "finishReason": finish_reason,
            }
        ],
        "usageMetadata": usage_metadata,
    }


_BILLING_REGION_403_NEEDLE = (
    "Access requires an eligible paid billing account in a supported region"
)
_VERTEX_BILLING_REGION_403_MAX_ATTEMPTS = 3


def _is_billing_region_403(exc: Any) -> bool:
    """True only for the intermittent Vertex billing-region 403."""
    if int(getattr(exc, "code", 0) or 0) != 403:
        return False
    message = str(getattr(exc, "message", None) or exc or "")
    return _BILLING_REGION_403_NEEDLE in message


def _payload_diag_stats(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Safe payload metrics only — never returns prompt text or image bytes."""
    prompt_chars = 0
    image_bytes = 0
    mime_type: Optional[str] = None
    for item in payload.get("contents") or []:
        if not isinstance(item, dict):
            continue
        for part in item.get("parts") or []:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if text is not None:
                prompt_chars += len(str(text))
            inline = part.get("inline_data") or part.get("inlineData")
            if not isinstance(inline, dict):
                continue
            mime_type = (
                inline.get("mime_type")
                or inline.get("mimeType")
                or mime_type
            )
            raw = inline.get("data", b"")
            if isinstance(raw, (bytes, bytearray)):
                image_bytes += len(raw)
            elif isinstance(raw, str):
                # Approximate decoded size from base64 without decoding payload.
                image_bytes += max(0, (len(raw) * 3) // 4)
    return {
        "prompt_chars": int(prompt_chars),
        "image_bytes": int(image_bytes),
        "mime_type": mime_type,
    }


def _client_api_version(client: Any) -> str:
    try:
        api = getattr(client, "_api_client", None) or getattr(client, "api_client", None)
        opts = getattr(api, "_http_options", None) if api is not None else None
        version = getattr(opts, "api_version", None) if opts is not None else None
        if version:
            return str(version)
    except Exception:
        pass
    return "v1beta1"


def _vertex_request_id() -> Optional[str]:
    try:
        from services.sales_extraction_runtime import _deadline_local

        rid = getattr(_deadline_local, "request_id", None)
        return str(rid) if rid else None
    except Exception:
        return None


def _vertex_deadline_remaining_seconds() -> Optional[float]:
    try:
        from services.sales_extraction_runtime import sales_deadline_remaining_seconds

        rem = sales_deadline_remaining_seconds()
        return float(rem) if rem is not None else None
    except Exception:
        return None


def _sleep_vertex_retry(seconds: float) -> None:
    """Backoff that yields to the sales deadline when one is active."""
    delay = max(0.0, float(seconds or 0.0))
    if delay <= 0:
        return
    try:
        from services.sales_extraction_runtime import sales_sleep_respecting_deadline

        sales_sleep_respecting_deadline(delay, "vertex_billing_region_403_retry")
        return
    except Exception:
        time.sleep(delay)


def _billing_region_403_backoff_seconds(attempt: int) -> float:
    """Short exponential backoff with jitter. attempt is 1-based failure count."""
    base = min(2.0, (2 ** max(0, attempt - 1)) * 0.25)
    return base + random.uniform(0.0, 0.25)


def _log_vertex_call_diag(
    *,
    label: str,
    model: str,
    attempt: int,
    http_status: Any,
    duration_ms: float,
    payload_stats: Dict[str, Any],
    api_version: str,
    error: Optional[str] = None,
    usage: Optional[Dict[str, int]] = None,
) -> None:
    payload = {
        "event": "VERTEX_CALL_DIAG",
        "request_id": _vertex_request_id(),
        "label": label,
        "model": model,
        "project": GOOGLE_CLOUD_PROJECT or None,
        "location": GOOGLE_CLOUD_LOCATION or None,
        "api_version": api_version,
        "mime_type": payload_stats.get("mime_type"),
        "image_bytes": payload_stats.get("image_bytes"),
        "prompt_chars": payload_stats.get("prompt_chars"),
        "attempt": int(attempt),
        "http_status": http_status,
        "duration_ms": round(float(duration_ms), 1),
    }
    for key in (
        "prompt_token_count",
        "candidates_token_count",
        "thoughts_token_count",
    ):
        if usage and key in usage:
            payload[key] = int(usage[key])
    if error:
        payload["error"] = _vertex_error_clip(str(error))
    logger.info("VERTEX_CALL_DIAG %s", json.dumps(payload, default=str, sort_keys=True))


def generate_content_via_vertex(
    model: str,
    payload: Dict[str, Any],
    timeout: int,
    *,
    label: str = "vertex_gemini",
) -> GeminiRestResponse:
    """Invoke Vertex AI generate_content and return REST-shaped response."""
    use_api_key_fallback = (
        bool(os.getenv("GEMINI_API_KEY", "").strip())
        and (
            not GOOGLE_GENAI_USE_VERTEXAI
            or (_api_key_fallback_enabled() and _vertex_credentials_missing())
        )
    )
    if use_api_key_fallback:
        client = _get_api_key_gemini_client()
    else:
        client = get_vertex_gemini_client()
    contents = payload_to_contents(payload)
    eff_timeout = _bounded_timeout_seconds(timeout)
    config = _attach_http_timeout(
        payload_to_generate_config(payload),
        eff_timeout,
    )
    payload_stats = _payload_diag_stats(payload)
    api_version = _client_api_version(client)
    call_label = str(label or "vertex_gemini")
    timeout_label = "gemini_api_key" if use_api_key_fallback else "vertex_gemini"

    last_exc: Optional[BaseException] = None
    for attempt in range(1, _VERTEX_BILLING_REGION_403_MAX_ATTEMPTS + 1):
        rem = _vertex_deadline_remaining_seconds()
        if rem is not None and rem < 3.0 and attempt > 1:
            if last_exc is not None:
                raise last_exc
            raise TimeoutError("Vertex retry aborted: sales deadline nearly exhausted")

        def _invoke():
            try:
                return client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=config,
                )
            except genai_errors.APIError as exc:
                # Normalize provider HTTP failures so sales retry/exhaustion
                # sees GeminiProviderError (incl. 504) and Direct Gemini does
                # not open a second same-model quota-path call.
                try:
                    code_i = int(exc.code)
                except (TypeError, ValueError):
                    code_i = 0
                if code_i == 429 or code_i >= 500:
                    _log_vertex_provider_error(exc, model)
                    delay = (
                        retry_after_seconds_from_api_error(exc)
                        if code_i == 429
                        else None
                    )
                    raise GeminiProviderError(
                        code_i,
                        str(exc),
                        retry_after_seconds=delay,
                    ) from exc
                raise

        started = time.monotonic()
        try:
            response = run_callable_with_timeout(
                _invoke,
                eff_timeout,
                label=timeout_label,
            )
            _log_vertex_call_diag(
                label=call_label,
                model=model,
                attempt=attempt,
                http_status=200,
                duration_ms=(time.monotonic() - started) * 1000.0,
                payload_stats=payload_stats,
                api_version=api_version,
                usage=_usage_token_fields(
                    getattr(response, "usage_metadata", None)
                ),
            )
            return GeminiRestResponse(
                status_code=200,
                _data=sdk_response_to_rest_dict(response),
            )
        except GeminiProviderError as exc:
            _log_vertex_call_diag(
                label=call_label,
                model=model,
                attempt=attempt,
                http_status=getattr(exc, "code", None),
                duration_ms=(time.monotonic() - started) * 1000.0,
                payload_stats=payload_stats,
                api_version=api_version,
                error=str(exc),
            )
            raise
        except genai_errors.APIError as exc:
            duration_ms = (time.monotonic() - started) * 1000.0
            _log_vertex_call_diag(
                label=call_label,
                model=model,
                attempt=attempt,
                http_status=getattr(exc, "code", None),
                duration_ms=duration_ms,
                payload_stats=payload_stats,
                api_version=api_version,
                error=str(getattr(exc, "message", None) or exc),
            )
            if (
                _is_billing_region_403(exc)
                and attempt < _VERTEX_BILLING_REGION_403_MAX_ATTEMPTS
            ):
                last_exc = exc
                backoff = _billing_region_403_backoff_seconds(attempt)
                rem_after = _vertex_deadline_remaining_seconds()
                if rem_after is not None and rem_after < (backoff + 1.0):
                    raise
                logger.warning(
                    "VERTEX_BILLING_REGION_403_RETRY label=%s model=%s attempt=%s/%s "
                    "backoff_s=%.2f",
                    call_label,
                    model,
                    attempt,
                    _VERTEX_BILLING_REGION_403_MAX_ATTEMPTS,
                    backoff,
                )
                _sleep_vertex_retry(backoff)
                continue
            try:
                code_i = int(getattr(exc, "code", 0) or 0)
            except (TypeError, ValueError):
                code_i = 0
            if code_i == 429 or code_i >= 500:
                delay = (
                    retry_after_seconds_from_api_error(exc)
                    if code_i == 429
                    else None
                )
                raise GeminiProviderError(
                    code_i,
                    str(getattr(exc, "message", None) or exc),
                    retry_after_seconds=delay,
                ) from exc
            raise
        except TimeoutError as exc:
            _log_vertex_call_diag(
                label=call_label,
                model=model,
                attempt=attempt,
                http_status="timeout",
                duration_ms=(time.monotonic() - started) * 1000.0,
                payload_stats=payload_stats,
                api_version=api_version,
                error=str(exc),
            )
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("generate_content_via_vertex exhausted retries without result")
