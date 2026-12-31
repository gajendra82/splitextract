"""GSTL extraction-mode switch for the existing Secondary Sales pipeline.

``existing`` always calls the current extractor. Direct Gemini reuses the
Secondary Sales vision prompt, document preparation, and JSON normalizer in
``services.gemini_extraction_fallback``. It does not invent a second schema
and it does not switch back to the native pipeline.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, Literal, Optional, Tuple

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

EXTRACTION_MODES = ("existing", "gemini_bad_quality", "gemini_all")
QUALITY_CLASSIFICATIONS = ("poor", "good", "unclassified")
ExtractionModeName = Literal["existing", "gemini_bad_quality", "gemini_all"]
QualityName = Literal["poor", "good", "unclassified"]
ExtractionRouteName = Literal["existing", "direct_gemini"]
# Request-scoped Direct Gemini overrides only. Does not change the global default.
DIRECT_GEMINI_MODEL_OVERRIDES = frozenset({"gemini-3.8-flash"})
# Vertex call timeout only when the submit explicitly sets direct_gemini_model
# to gemini-3.8-flash. Does not change GEMINI_MODELS or Lite defaults.
DIRECT_GEMINI_38_TIMEOUT_SECONDS = 120
MEDIA_RESOLUTION_VALUES = frozenset(
    {
        "MEDIA_RESOLUTION_HIGH",
        "MEDIA_RESOLUTION_MEDIUM",
        "MEDIA_RESOLUTION_LOW",
        "MEDIA_RESOLUTION_UNSPECIFIED",
    }
)
DIRECT_GEMINI_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".jpg",
        ".jpeg",
        ".png",
        ".bmp",
        ".tif",
        ".tiff",
        ".webp",
        ".doc",
        ".docx",
    }
)
_NON_PERSIST_VALIDATIONS = frozenset(
    {
        "invalid_json",
        "empty_response",
        "missing_fields",
        "unsupported_file",
        "unreadable_file",
        "provider_timeout",
        "provider_rate_limited",
        "provider_unavailable",
        "gemini_timeout",
        "gemini_429",
        "gemini_auth_failed",
        "gemini_budget_exhausted",
        "gemini_disabled",
        "gemini_model_unsupported",
        "gemini_error",
    }
)
_FAILURE_MESSAGES = {
    "unsupported_file": (
        "Direct Gemini cannot read this file type. "
        "The statement was not saved."
    ),
    "unreadable_file": (
        "The file could not be prepared for Direct Gemini. "
        "The statement was not saved."
    ),
    "invalid_json": (
        "Gemini returned JSON that does not match the sales-statement schema. "
        "The statement was not saved."
    ),
    "empty_response": (
        "Gemini returned an empty response. The statement was not saved."
    ),
    "missing_fields": (
        "Gemini JSON is missing line items. The statement was not saved."
    ),
    "provider_timeout": (
        "Gemini provider timed out or returned HTTP 504. "
        "The statement was not saved."
    ),
    "provider_rate_limited": (
        "Gemini returned HTTP 429 (rate limited). The statement was not saved."
    ),
    "provider_unavailable": (
        "Gemini provider was unavailable. The statement was not saved."
    ),
    "gemini_timeout": "Gemini timed out. The statement was not saved.",
    "gemini_429": "Gemini returned HTTP 429. The statement was not saved.",
    "gemini_auth_failed": (
        "Gemini authentication failed. The statement was not saved."
    ),
    "gemini_budget_exhausted": (
        "The Gemini call budget for this file is already used. "
        "The statement was not saved."
    ),
    "gemini_disabled": (
        "Direct Gemini is turned off. The statement was not saved."
    ),
    "gemini_model_unsupported": (
        "The requested Direct Gemini model is unavailable. "
        "The statement was not saved."
    ),
    "gemini_error": "Gemini extraction failed. The statement was not saved.",
}


class ExtractionModeError(ValueError):
    """Caller sent an extraction_mode or quality_classification we do not accept."""


class SalesExtractionStatus(BaseModel):
    """GET /extract-sales-statement/status/{request_id} body."""

    status: str
    stage: Optional[str] = None
    label: Optional[str] = None
    request_id: Optional[str] = None
    filename: Optional[str] = None
    file_type: Optional[str] = None
    stage_duration_seconds: Optional[float] = None
    final_status: Optional[str] = None
    queue_wait_seconds: Optional[float] = None
    extraction_duration_seconds: Optional[float] = None
    extraction_mode: Optional[ExtractionModeName] = Field(
        None, description="Selected extraction mode."
    )
    quality_classification: Optional[QualityName] = Field(
        None, description="Caller quality classification. Not inferred from errors."
    )
    extraction_route: Optional[ExtractionRouteName] = Field(
        None, description="Route that ran: existing or direct_gemini."
    )
    gemini_model: Optional[str] = Field(
        None, description="Model id when Direct Gemini ran. Null on the existing route."
    )
    media_resolution: Optional[str] = Field(
        None,
        description=(
            "Request-scoped media resolution applied to a single-image "
            "Direct Gemini call. Null when unused or skipped."
        ),
    )
    extraction_started_at: Optional[float] = None
    extraction_ended_at: Optional[float] = None
    retry_count: Optional[int] = None
    fallback_route: Optional[str] = Field(
        None, description="Always null. Direct Gemini does not switch routes."
    )
    json_validation: Optional[str] = Field(
        None,
        description=(
            "not_applicable, pass, invalid_json, empty_response, missing_fields, "
            "unsupported_file, unreadable_file, provider_timeout, "
            "provider_rate_limited, provider_unavailable, gemini_timeout, "
            "gemini_429, gemini_auth_failed, gemini_budget_exhausted, "
            "gemini_disabled, gemini_model_unsupported, or gemini_error."
        ),
    )
    route_status: Optional[str] = None
    error: Optional[Dict[str, Any]] = None
    result: Optional[Dict[str, Any]] = None


def normalize_extraction_request(
    extraction_mode: Optional[str],
    quality_classification: Optional[str],
) -> Tuple[str, str]:
    """Return ``(mode, quality)``. Omitted mode is ``existing``. Omitted quality is ``unclassified``."""
    if extraction_mode is None or str(extraction_mode).strip() == "":
        mode = "existing"
    else:
        mode = str(extraction_mode).strip().lower()
        if mode not in EXTRACTION_MODES:
            raise ExtractionModeError(
                "Unsupported extraction_mode "
                f"'{extraction_mode}'. Supported: {', '.join(EXTRACTION_MODES)}."
            )
    if quality_classification is None or str(quality_classification).strip() == "":
        quality = "unclassified"
    else:
        quality = str(quality_classification).strip().lower()
        if quality not in QUALITY_CLASSIFICATIONS:
            raise ExtractionModeError(
                "Unsupported quality_classification "
                f"'{quality_classification}'. Supported: "
                f"{', '.join(QUALITY_CLASSIFICATIONS)}."
            )
    return mode, quality


def normalize_direct_gemini_overrides(
    direct_gemini_model: Optional[str] = None,
    media_resolution: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Validate optional Direct Gemini overrides. Omitted values stay None."""
    model = None
    if direct_gemini_model is not None and str(direct_gemini_model).strip() != "":
        model = str(direct_gemini_model).strip()
        if model not in DIRECT_GEMINI_MODEL_OVERRIDES:
            raise ExtractionModeError(
                "Unsupported direct_gemini_model "
                f"'{direct_gemini_model}'. Supported: "
                f"{', '.join(sorted(DIRECT_GEMINI_MODEL_OVERRIDES))}."
            )
    media = None
    if media_resolution is not None and str(media_resolution).strip() != "":
        media = str(media_resolution).strip()
        if media not in MEDIA_RESOLUTION_VALUES:
            raise ExtractionModeError(
                "Unsupported media_resolution "
                f"'{media_resolution}'. Supported: "
                f"{', '.join(sorted(MEDIA_RESOLUTION_VALUES))}."
            )
    return model, media


def direct_gemini_request_timeout_seconds(
    direct_gemini_model: Optional[str],
) -> Optional[int]:
    """Return a request-scoped Vertex timeout only for an explicit 3.8 override.

    Authorization is the submit field ``direct_gemini_model``, not the final
    resolved model name from global config.
    """
    if direct_gemini_model is None or str(direct_gemini_model).strip() == "":
        return None
    name = str(direct_gemini_model).strip()
    if name == "gemini-3.8-flash":
        return int(DIRECT_GEMINI_38_TIMEOUT_SECONDS)
    return None


def select_extraction_route(extraction_mode: str, quality_classification: str) -> str:
    """Route name ``existing`` or ``direct_gemini``. Quality is used only for bad-quality mode."""
    if extraction_mode == "gemini_all":
        return "direct_gemini"
    if extraction_mode == "gemini_bad_quality" and quality_classification == "poor":
        return "direct_gemini"
    return "existing"


def routed_extract_callable(
    extraction_mode: Optional[str],
    quality_classification: Optional[str],
    *,
    direct_gemini_model: Optional[str] = None,
    media_resolution: Optional[str] = None,
) -> Callable[[bytes, str], Dict[str, Any]]:
    """Bind a mode so the deadline runner can still call ``fn(file_bytes, filename)``."""
    mode, quality = normalize_extraction_request(
        extraction_mode, quality_classification
    )
    model_override, media_override = normalize_direct_gemini_overrides(
        direct_gemini_model, media_resolution
    )

    def _run(file_bytes: bytes, filename: str) -> Dict[str, Any]:
        return extract_sales_statement_routed(
            file_bytes,
            filename,
            extraction_mode=mode,
            quality_classification=quality,
            direct_gemini_model=model_override,
            media_resolution=media_override,
        )

    return _run


def extract_sales_statement_routed(
    file_bytes: bytes,
    filename: str,
    extraction_mode: Optional[str] = None,
    quality_classification: Optional[str] = None,
    *,
    direct_gemini_model: Optional[str] = None,
    media_resolution: Optional[str] = None,
) -> Dict[str, Any]:
    """One routing decision, then either the existing extractor or Direct Gemini."""
    mode, quality = normalize_extraction_request(
        extraction_mode, quality_classification
    )
    model_override, media_override = normalize_direct_gemini_overrides(
        direct_gemini_model, media_resolution
    )
    route = select_extraction_route(mode, quality)
    started = time.time()
    request_id = _current_request_id()
    logger.info(
        "GSTL_EXTRACTION_MODE request_id=%s mode=%s quality=%s route=%s "
        "direct_gemini_model=%s media_resolution=%s file=%s",
        request_id or "-",
        mode,
        quality,
        route,
        model_override or "-",
        media_override or "-",
        filename or "-",
    )
    _publish_route_progress(
        request_id,
        extraction_mode=mode,
        quality_classification=quality,
        extraction_route=route,
        extraction_started_at=started,
        route_status="running",
        fallback_route=None,
        retry_count=0,
        gemini_model=model_override,
        media_resolution=media_override if route == "direct_gemini" else None,
    )
    try:
        if route == "direct_gemini":
            result, outcome = _run_direct_gemini(
                file_bytes,
                filename,
                direct_gemini_model=model_override,
                media_resolution=media_override,
            )
        else:
            result = _existing_extractor()(file_bytes, filename)
            failed = bool(
                isinstance(result, dict)
                and ((result.get("totals") or {}).get("extra") or {}).get(
                    "extraction_failed"
                )
            )
            outcome = {
                "json_validation": "not_applicable",
                "gemini_model": None,
                "retry_count": _retry_count(),
                "status": "failed" if failed else "completed",
            }
    except Exception:
        _publish_route_progress(
            request_id,
            extraction_ended_at=time.time(),
            route_status="failed",
            extraction_route=route,
            extraction_mode=mode,
            quality_classification=quality,
            fallback_route=None,
        )
        raise
    audit = _audit_payload(
        request_id=request_id,
        mode=mode,
        quality=quality,
        route=route,
        started=started,
        ended=time.time(),
        outcome=outcome,
    )
    result = _attach_audit(result, audit)
    _publish_route_progress(request_id, **_progress_fields(audit))
    return result


def should_persist_extraction(result: Any) -> bool:
    """False when Direct Gemini failed validation or the statement is marked failed."""
    if not isinstance(result, dict):
        return False
    extra = (result.get("totals") or {}).get("extra") or {}
    if not isinstance(extra, dict):
        return False
    if extra.get("extraction_failed"):
        return False
    audit = extra.get("extraction_route_audit")
    if isinstance(audit, dict):
        if str(audit.get("json_validation") or "") in _NON_PERSIST_VALIDATIONS:
            return False
        if audit.get("status") == "failed":
            return False
    return True


def capture_route_audit(result: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(result, dict):
        return None
    audit = ((result.get("totals") or {}).get("extra") or {}).get(
        "extraction_route_audit"
    )
    if isinstance(audit, dict):
        return dict(audit)
    return None


def restore_route_audit(result: Any, audit: Optional[Dict[str, Any]]) -> Any:
    if not isinstance(audit, dict) or not isinstance(result, dict):
        return result
    return _attach_audit(result, audit)


def direct_gemini_client_error(result: Any) -> Optional[Dict[str, Any]]:
    """422 body for a Direct Gemini result that must not be stored. Existing-route results return None."""
    if not isinstance(result, dict):
        return None
    audit = capture_route_audit(result) or {}
    if audit.get("extraction_route") != "direct_gemini":
        return None
    if should_persist_extraction(result):
        return None
    extra = (result.get("totals") or {}).get("extra") or {}
    validation = str(audit.get("json_validation") or "direct_gemini_failed")
    return {
        "error": "extraction_failed",
        "message": (extra.get("extraction_failed_message") if isinstance(extra, dict) else None)
        or _FAILURE_MESSAGES.get(validation)
        or _FAILURE_MESSAGES["gemini_error"],
        "reasons": [validation],
        "extraction_route_audit": audit,
        "source_file": result.get("source_file"),
    }


def _existing_extractor():
    try:
        from app import extract_sales_statement

        return extract_sales_statement
    except Exception:
        from services.sales_statement_extractor import extract_sales_statement

        return extract_sales_statement


def _run_direct_gemini(
    file_bytes: bytes,
    filename: str,
    *,
    direct_gemini_model: Optional[str] = None,
    media_resolution: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """One Direct Gemini read. Failures stay on this route."""
    from services import gemini_extraction_fallback as fallback
    from services.sales_statement_extractor import _sniff_extension, empty_result
    from services.stock_row_classifier import (
        bump_gemini_calls,
        gemini_call_budget,
        get_gemini_calls,
    )

    ext = _sniff_extension(file_bytes or b"", filename or "upload")
    model_name = (
        str(direct_gemini_model).strip()
        if direct_gemini_model
        else _configured_gemini_model()
    )
    media_applied: Optional[str] = None
    if ext not in DIRECT_GEMINI_EXTENSIONS:
        return _direct_failure(
            filename, ext, "unsupported_file", gemini_model=None, retry_count=0
        )
    if not fallback._enabled():
        return _direct_failure(
            filename,
            ext,
            "gemini_disabled",
            gemini_model=model_name,
            retry_count=_retry_count(),
        )
    shell = empty_result(filename, ext.lstrip("."))
    used = max(get_gemini_calls(shell), _runtime_gemini_calls())
    if used >= gemini_call_budget(shell):
        failed, outcome = _direct_failure(
            filename,
            ext,
            "gemini_budget_exhausted",
            gemini_model=model_name,
            retry_count=_retry_count(),
        )
        return failed, outcome
    parts = fallback._document_parts(file_bytes, ext)
    if not parts:
        return _direct_failure(
            filename,
            ext,
            "unreadable_file",
            gemini_model=model_name,
            retry_count=_retry_count(),
        )
    image_parts = fallback._count_inline_image_parts(parts)
    if media_resolution and image_parts == 1:
        media_applied = media_resolution
    elif media_resolution:
        logger.info(
            "GSTL_DIRECT_GEMINI_MEDIA_RESOLUTION_SKIPPED file=%s "
            "requested=%s image_parts=%s reason=not_single_image",
            filename or "-",
            media_resolution,
            image_parts,
        )
    try:
        call_kwargs = {}
        if direct_gemini_model:
            call_kwargs["model_name"] = model_name
        if media_applied:
            call_kwargs["media_resolution"] = media_applied
        request_timeout = direct_gemini_request_timeout_seconds(direct_gemini_model)
        if request_timeout is not None:
            call_kwargs["timeout_seconds"] = request_timeout
        parsed = fallback._call_gemini(file_bytes, ext, parts, **call_kwargs)
    except Exception as exc:
        kind = _classify_gemini_exception(exc)
        logger.warning(
            "GSTL_EXTRACTION_MODE direct_gemini_failed file=%s kind=%s error=%s",
            filename,
            kind,
            type(exc).__name__,
        )
        failed, outcome = _direct_failure(
            filename,
            ext,
            kind,
            gemini_model=model_name,
            retry_count=_retry_count(),
            media_resolution=media_applied,
            provider_error=exc,
        )
        bump_gemini_calls(failed, 1)
        outcome["retry_count"] = _retry_count()
        return failed, outcome
    bump_gemini_calls(shell, 1)
    if not isinstance(parsed, dict):
        failed, outcome = _direct_failure(
            filename,
            ext,
            "empty_response",
            gemini_model=model_name,
            retry_count=_retry_count(),
            media_resolution=media_applied,
        )
        bump_gemini_calls(failed, 1)
        return failed, outcome
    items = parsed.get("line_items")
    if not isinstance(items, list) or not any(
        isinstance(item, dict) and str(item.get("product_name") or "").strip()
        for item in items
    ):
        failed, outcome = _direct_failure(
            filename,
            ext,
            "missing_fields",
            gemini_model=model_name,
            retry_count=_retry_count(),
            media_resolution=media_applied,
        )
        bump_gemini_calls(failed, 1)
        return failed, outcome
    try:
        result = fallback._finish_gemini_result(parsed, filename, ext)
    except Exception as exc:
        logger.warning(
            "GSTL_EXTRACTION_MODE direct_gemini_normalize_failed file=%s error=%s",
            filename,
            type(exc).__name__,
        )
        return _direct_failure(
            filename,
            ext,
            "gemini_error",
            gemini_model=model_name,
            retry_count=_retry_count(),
            media_resolution=media_applied,
        )
    if not isinstance(result, dict):
        return _direct_failure(
            filename,
            ext,
            "invalid_json",
            gemini_model=model_name,
            retry_count=_retry_count(),
            media_resolution=media_applied,
        )
    bump_gemini_calls(result, get_gemini_calls(shell) or 1)
    return result, {
        "json_validation": "pass",
        "gemini_model": model_name,
        "media_resolution": media_applied,
        "retry_count": _retry_count(),
        "status": "completed",
    }


def _direct_failure(
    filename: str,
    ext: str,
    validation: str,
    *,
    gemini_model: Optional[str],
    retry_count: int,
    media_resolution: Optional[str] = None,
    provider_error: Optional[BaseException] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from services.sales_statement_extractor import empty_result

    failed = empty_result(filename, (ext or "").lstrip("."))
    extra = failed.setdefault("totals", {}).setdefault("extra", {})
    extra["extraction_failed"] = True
    extra["extraction_method"] = "gemini_extraction_fallback"
    extra["extraction_failed_message"] = _FAILURE_MESSAGES.get(
        validation, _FAILURE_MESSAGES["gemini_error"]
    )
    extra["extraction_failed_reasons"] = [validation]
    if provider_error is not None:
        code = getattr(provider_error, "code", None)
        try:
            code_i = int(code) if code is not None else None
        except (TypeError, ValueError):
            code_i = None
        if code_i is not None:
            extra["provider_http_status"] = code_i
        extra["provider_error"] = str(provider_error)[:500]
        extra["provider_error_type"] = type(provider_error).__name__
    logger.info(
        "GSTL_EXTRACTION_MODE direct_gemini_result file=%s validation=%s "
        "provider_http_status=%s",
        filename or "-",
        validation,
        extra.get("provider_http_status", "-"),
    )
    return failed, {
        "json_validation": validation,
        "gemini_model": gemini_model,
        "media_resolution": media_resolution,
        "retry_count": retry_count,
        "status": "failed",
        "provider_http_status": extra.get("provider_http_status"),
    }


def _classify_gemini_exception(exc: BaseException) -> str:
    try:
        from services.gemini_extraction_fallback import (
            GeminiEmptyResponseError,
            GeminiInvalidJsonError,
        )
    except Exception:
        GeminiEmptyResponseError = ()  # type: ignore
        GeminiInvalidJsonError = ()  # type: ignore
    try:
        from services.vertex_gemini_client import (
            GeminiModelNotFoundError,
            GeminiProviderError,
            is_gemini_model_not_found_error,
        )
    except Exception:
        GeminiModelNotFoundError = ()  # type: ignore
        GeminiProviderError = ()  # type: ignore

        def is_gemini_model_not_found_error(exc: BaseException) -> bool:  # type: ignore
            return False

    if GeminiEmptyResponseError and isinstance(exc, GeminiEmptyResponseError):
        return "empty_response"
    if GeminiInvalidJsonError and isinstance(exc, GeminiInvalidJsonError):
        return "invalid_json"
    if isinstance(exc, TimeoutError):
        return "provider_timeout"
    if GeminiModelNotFoundError and isinstance(exc, GeminiModelNotFoundError):
        return "gemini_model_unsupported"
    if is_gemini_model_not_found_error(exc):
        return "gemini_model_unsupported"
    if GeminiProviderError and isinstance(exc, GeminiProviderError):
        code = int(getattr(exc, "code", 0) or 0)
        if code == 429:
            return "provider_rate_limited"
        if code in (401, 403):
            return "gemini_auth_failed"
        if code == 504:
            return "provider_timeout"
        if 500 <= code <= 599:
            return "provider_unavailable"
        return "gemini_error"
    # Raw google-genai APIError (if not wrapped) — classify by code/message.
    code = getattr(exc, "code", None)
    try:
        code_i = int(code) if code is not None else 0
    except (TypeError, ValueError):
        code_i = 0
    if code_i == 504:
        return "provider_timeout"
    if code_i == 429:
        return "provider_rate_limited"
    if 500 <= code_i <= 599:
        return "provider_unavailable"
    text = str(exc).lower()
    if (
        "deadline expired" in text
        or "timed out" in text
        or "timeout" in text
    ):
        return "provider_timeout"
    if "429" in text or "resource_exhausted" in text or "quota" in text:
        return "provider_rate_limited"
    if (
        "401" in text
        or "403" in text
        or "unauthenticated" in text
        or "permission denied" in text
    ):
        return "gemini_auth_failed"
    return "gemini_error"


def _configured_gemini_model() -> str:
    """The model Direct Gemini already uses. This does not change model ids."""
    try:
        from app import get_current_model_config

        name = str((get_current_model_config() or {}).get("name") or "").strip()
        if name:
            return name
    except Exception:
        pass
    import os

    return (
        os.getenv("VISION_MODEL")
        or os.getenv("GEMINI_MODEL")
        or "gemini-3.5-flash-lite"
    ).strip() or "gemini-3.5-flash-lite"


def _audit_payload(
    *,
    request_id: str,
    mode: str,
    quality: str,
    route: str,
    started: float,
    ended: float,
    outcome: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "request_id": request_id or None,
        "extraction_mode": mode,
        "quality_classification": quality,
        "extraction_route": route,
        "gemini_model": outcome.get("gemini_model"),
        "media_resolution": outcome.get("media_resolution"),
        "started_at": started,
        "ended_at": ended,
        "status": outcome.get("status") or "failed",
        "retry_count": int(outcome.get("retry_count") or 0),
        "fallback_route": None,
        "json_validation": outcome.get("json_validation") or "gemini_error",
    }


def _attach_audit(result: Dict[str, Any], audit: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(result, dict):
        return result
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return result
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return result
    extra["extraction_route_audit"] = dict(audit)
    extra["extraction_mode"] = audit.get("extraction_mode")
    extra["quality_classification"] = audit.get("quality_classification")
    extra["extraction_route"] = audit.get("extraction_route")
    return result


def _progress_fields(audit: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "extraction_mode": audit.get("extraction_mode"),
        "quality_classification": audit.get("quality_classification"),
        "extraction_route": audit.get("extraction_route"),
        "gemini_model": audit.get("gemini_model"),
        "media_resolution": audit.get("media_resolution"),
        "extraction_started_at": audit.get("started_at"),
        "extraction_ended_at": audit.get("ended_at"),
        "retry_count": audit.get("retry_count"),
        "fallback_route": audit.get("fallback_route"),
        "json_validation": audit.get("json_validation"),
        "route_status": audit.get("status"),
        "extraction_route_audit": dict(audit),
    }


def _publish_route_progress(request_id: str, **fields: Any) -> None:
    if not request_id:
        return
    try:
        from services.sales_extraction_runtime import annotate_sales_progress

        annotate_sales_progress(request_id, **fields)
    except Exception:
        logger.warning(
            "GSTL_EXTRACTION_MODE progress_annotate_failed request_id=%s",
            request_id,
        )


def _current_request_id() -> str:
    try:
        from services.sales_extraction_runtime import get_sales_runtime_context

        ctx = get_sales_runtime_context()
        rid = getattr(ctx, "request_id", None) if ctx is not None else None
        if rid:
            return str(rid)
    except Exception:
        pass
    return ""


def _retry_count() -> int:
    try:
        from services.sales_extraction_runtime import get_sales_runtime_context

        ctx = get_sales_runtime_context()
        if ctx is None:
            return 0
        return int(getattr(ctx, "gemini_retries", 0) or 0)
    except Exception:
        return 0


def _runtime_gemini_calls() -> int:
    try:
        from services.sales_extraction_runtime import get_sales_runtime_context

        ctx = get_sales_runtime_context()
        if ctx is None:
            return 0
        return int(getattr(ctx, "gemini_calls", 0) or 0)
    except Exception:
        return 0
