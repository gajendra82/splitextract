"""OpenAI Secondary Sales extraction provider (Responses API).

Independent of the Gemini routes: nothing in the existing pipeline imports this
module. It reuses, without changing them:

* the Secondary Sales vision prompt (``_FALLBACK_PROMPT``),
* the document preparation for images (``_document_parts``),
* the JSON normaliser (``_finish_gemini_result``),

so a GPT candidate has the same statement shape as a Direct Gemini result.

It never writes to any database and never falls back to Gemini. Disabled unless
``OPENAI_SALES_ENABLED`` is true.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import requests

from services import openai_sales_prompt_v2 as v2

logger = logging.getLogger(__name__)

PROVIDER = "openai"
API_URL = "https://api.openai.com/v1/responses"
DEFAULT_MODEL = "gpt-6.3-astra"
# Standard processing. Omitting it lets the OpenAI project pick the tier.
REQUESTED_SERVICE_TIER = "default"
PRICING_PATH = Path(__file__).with_name("openai_sales_pricing.json")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf"}
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_BACKOFF_SECONDS = 60.0
DEFAULT_PROMPT_VERSION = "v1"
PROMPT_VERSIONS = ("v1", "v2")
DEFAULT_REASONING_EFFORT = "medium"
REQUEST_EFFORTS = ("medium", "high")  # per-request choices; "high" is for forced double-reads

# 429 codes that will not clear by retrying.
QUOTA_ERROR_CODES = {
    "insufficient_quota",
    "credit_balance_exhausted",
    "project_spend_limit_exceeded",
    "organization_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
}
# Same reasons the existing fallback treats as "this is not a real extraction".
SEVERE_QUALITY_REASONS = {
    "empty_line_items",
    "header_as_product_rows",
    "all_zero_suspicious",
    "missing_product_names",
}


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class OpenAISalesConfig:
    enabled: bool
    model: str
    timeout_seconds: int
    max_retries: int
    max_concurrent_requests: int
    max_output_tokens: int
    reasoning_effort: str
    image_detail: str
    api_key: str = field(repr=False, default="")
    prompt_version: str = DEFAULT_PROMPT_VERSION
    rerun: bool = False  # a forced re-run of a file that may already be completed

    def snapshot(self) -> Dict[str, Any]:
        """Run configuration for storage. The API key is never included."""
        data = asdict(self)
        data.pop("api_key", None)
        data.pop("enabled", None)  # turning the provider on must not invalidate a run
        data["provider"] = PROVIDER
        data["service_tier"] = REQUESTED_SERVICE_TIER
        data["prompt_schema_sha256"] = prompt_schema_fingerprint(self.prompt_version)
        # Absent at their defaults, so runs stored before these existed still match.
        if data["prompt_version"] == DEFAULT_PROMPT_VERSION:
            data.pop("prompt_version")
        if not data["rerun"]:
            data.pop("rerun")
        return data


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(str(env.get(name, default)).strip()))
    except (TypeError, ValueError):
        return default


def load_config(env: Optional[Mapping[str, str]] = None) -> OpenAISalesConfig:
    """Settings from ``env``, or from the process environment when omitted."""
    env = os.environ if env is None else env

    def text(name: str, default: str = "") -> str:
        return str(env.get(name, "")).strip() or default

    return OpenAISalesConfig(
        enabled=text("OPENAI_SALES_ENABLED").lower() in {"1", "true", "yes", "on"},
        model=text("OPENAI_SALES_MODEL", DEFAULT_MODEL),
        timeout_seconds=_env_int(env, "OPENAI_SALES_TIMEOUT_SECONDS", 180, 1),
        max_retries=_env_int(env, "OPENAI_SALES_MAX_RETRIES", 3, 0),
        max_concurrent_requests=_env_int(env, "OPENAI_SALES_MAX_CONCURRENT_REQUESTS", 1, 1),
        max_output_tokens=_env_int(env, "OPENAI_SALES_MAX_OUTPUT_TOKENS", 32000, 1000),
        reasoning_effort=text("OPENAI_SALES_REASONING_EFFORT", "medium"),
        image_detail=text("OPENAI_SALES_IMAGE_DETAIL", "high"),
        api_key=text("OPENAI_API_KEY"),
    )


def versioned(
    config: OpenAISalesConfig, prompt_version: str, rerun: bool = False, effort: Optional[str] = None
) -> OpenAISalesConfig:
    """``config`` as used for one run with the given prompt version and effort.

    ``effort=None`` keeps the service's configured reasoning effort.
    """
    if prompt_version not in PROMPT_VERSIONS:
        raise ValueError(f"unknown prompt_version '{prompt_version}'")
    if effort is not None and effort not in REQUEST_EFFORTS:
        raise ValueError(f"unknown reasoning_effort '{effort}'")
    tokens = config.max_output_tokens
    if prompt_version == v2.PROMPT_VERSION:
        tokens = max(tokens, v2.MIN_OUTPUT_TOKENS)
    return replace(
        config,
        prompt_version=prompt_version,
        rerun=rerun,
        max_output_tokens=tokens,
        reasoning_effort=effort or config.reasoning_effort,
    )


_slots_lock = threading.Lock()
_slots: Dict[int, threading.BoundedSemaphore] = {}


def _request_slot(limit: int) -> threading.BoundedSemaphore:
    """Per-process concurrency cap."""
    with _slots_lock:
        if limit not in _slots:
            _slots[limit] = threading.BoundedSemaphore(limit)
        return _slots[limit]


# --------------------------------------------------------------------------- schema


def _nullable(kind: str) -> Dict[str, Any]:
    return {"type": [kind, "null"]}


def _obj(properties: Dict[str, Any]) -> Dict[str, Any]:
    # Strict mode: every property required, no additional properties.
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_STR = _nullable("string")
_NUM = _nullable("number")

# The "Return JSON only" shape of the existing Secondary Sales vision prompt. The
# four extra stock columns are ones the existing normaliser already preserves.
STATEMENT_SCHEMA: Dict[str, Any] = _obj(
    {
        "stockist_name": _STR,
        "stockist_address": _STR,
        "company_name": _STR,
        "period_from": _STR,
        "period_to": _STR,
        "report_title": _STR,
        "line_items": {
            "type": "array",
            "items": _obj(
                {
                    "product_code": _STR,
                    "product_name": {"type": "string"},
                    "packing": _STR,
                    "opening_qty": _NUM,
                    "receipts_qty": _NUM,
                    "sales_qty": _NUM,
                    "sales_value": _NUM,
                    "closing_qty": _NUM,
                    "closing_value": _NUM,
                    "extra": _obj(
                        {
                            "rate": _NUM,
                            "prior_month_a_qty": _NUM,
                            "prior_month_b_qty": _NUM,
                            "institution_sale_qty": _NUM,
                            "free_out_qty": _NUM,
                            "total_stock_qty": _NUM,
                            "dump_qty": _NUM,
                            "near_expiry_qty": _NUM,
                            "remain_day_stock": _NUM,
                        }
                    ),
                }
            ),
        },
        "totals": _obj(
            {
                "sales_value": _NUM,
                "closing_value": _NUM,
                "extra": _obj({"opening_value": _NUM, "purchase_value": _NUM}),
            }
        ),
    }
)


STATEMENT_SCHEMA_V2 = v2.build_schema(STATEMENT_SCHEMA, _nullable, _obj)


def schema_for(prompt_version: str) -> Dict[str, Any]:
    return STATEMENT_SCHEMA_V2 if prompt_version == v2.PROMPT_VERSION else STATEMENT_SCHEMA


def validate_against_schema(value: Any, schema: Dict[str, Any], path: str = "$") -> List[str]:
    """Check the subset of JSON Schema used by ``STATEMENT_SCHEMA``."""
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    checks = {
        "null": lambda v: v is None,
        "string": lambda v: isinstance(v, str),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
    }
    if not any(checks[k](value) for k in kinds):
        return [f"{path}: expected {'|'.join(kinds)}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: not one of {schema['enum']}"]
    errors: List[str] = []
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        errors += [f"{path}.{k}: missing" for k in schema.get("required", []) if k not in value]
        for key, child in value.items():
            if key in properties:
                errors += validate_against_schema(child, properties[key], f"{path}.{key}")
            else:
                errors.append(f"{path}.{key}: not in schema")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            errors += validate_against_schema(child, schema["items"], f"{path}[{index}]")
    return errors[:20]


def _prompt(prompt_version: str = DEFAULT_PROMPT_VERSION) -> str:
    from services.gemini_extraction_fallback import _FALLBACK_PROMPT

    if prompt_version == v2.PROMPT_VERSION:
        return v2.build_prompt(_FALLBACK_PROMPT)
    return _FALLBACK_PROMPT


def prompt_schema_fingerprint(prompt_version: str = DEFAULT_PROMPT_VERSION) -> str:
    blob = _prompt(prompt_version) + json.dumps(schema_for(prompt_version), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- document


class UnsupportedDocument(ValueError):
    def __init__(self, classification: str, message: str):
        super().__init__(message)
        self.classification = classification


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _png_frames(file_bytes: bytes) -> List[bytes]:
    """BMP/TIFF are not accepted by the API; re-encode each frame losslessly."""
    from PIL import Image, ImageSequence

    frames: List[bytes] = []
    with Image.open(io.BytesIO(file_bytes)) as image:
        for frame in ImageSequence.Iterator(image):
            buffer = io.BytesIO()
            frame.convert("RGB").save(buffer, format="PNG")
            frames.append(buffer.getvalue())
    return frames


def build_document_content(
    file_bytes: bytes, filename: str, image_detail: str
) -> Tuple[List[Dict[str, Any]], str, Optional[int]]:
    """Return ``(content parts, extension, page count or None)``."""
    from services.sales_statement_extractor import _sniff_extension

    if not file_bytes:
        raise UnsupportedDocument("unreadable_file", "empty file")
    if len(file_bytes) > MAX_FILE_BYTES:
        raise UnsupportedDocument("unsupported_file", "file exceeds 50 MB")
    ext = _sniff_extension(file_bytes, filename or "upload")
    if ext not in SUPPORTED_EXTENSIONS:
        raise UnsupportedDocument("unsupported_file", f"unsupported file type '{ext}'")

    if ext == ".pdf":
        # Sent whole: the Gemini page rendering stops after 4 pages, which
        # would silently drop rows here.
        pages: Optional[int] = None
        try:
            import fitz

            with fitz.open(stream=file_bytes, filetype="pdf") as document:
                pages = document.page_count
        except Exception as exc:
            raise UnsupportedDocument("unreadable_file", "PDF could not be opened") from exc
        part = {
            "type": "input_file",
            "filename": "statement.pdf",  # original name may carry identifiers
            "file_data": _data_url("application/pdf", file_bytes),
            "detail": "high",
        }
        return [part], ext, pages

    try:
        if ext in {".bmp", ".tif", ".tiff"}:
            images = [("image/png", frame) for frame in _png_frames(file_bytes)]
        else:
            from services.gemini_extraction_fallback import _document_parts

            images = [
                (p["inline_data"]["mime_type"], base64.b64decode(p["inline_data"]["data"]))
                for p in _document_parts(file_bytes, ext)
            ]
    except Exception as exc:
        raise UnsupportedDocument("unreadable_file", "image could not be prepared") from exc
    parts = [
        {"type": "input_image", "image_url": _data_url(mime, data), "detail": image_detail}
        for mime, data in images
    ]
    return parts, ext, len(parts)


def build_request_payload(config: OpenAISalesConfig, content: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "model": config.model,
        "service_tier": REQUESTED_SERVICE_TIER,
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": _prompt(config.prompt_version)}] + content,
            }
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "secondary_sales_statement",
                "strict": True,
                "schema": schema_for(config.prompt_version),
            }
        },
        "reasoning": {"effort": config.reasoning_effort},
        "max_output_tokens": config.max_output_tokens,
        "store": False,
        # No breakpoints are placed, so no billed cache writes are created.
        "prompt_cache_options": {"mode": "explicit"},
    }


# --------------------------------------------------------------------------- cost


def load_pricing(path: Optional[str] = None) -> Dict[str, Any]:
    target = Path(path or os.getenv("OPENAI_SALES_PRICING_FILE", "") or PRICING_PATH)
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def compute_cost(
    model: str,
    usage: Optional[Dict[str, Any]],
    service_tier: Optional[str],
    pricing: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """USD cost at the tier the API says it used.

    None when usage, the tier or its price is unknown; another tier's price is
    never substituted.
    """
    if not usage or usage.get("input_tokens") is None or usage.get("output_tokens") is None:
        return None
    table = (pricing if pricing is not None else load_pricing()).get(model)
    if not table or not service_tier:
        return None
    total_input = int(usage["input_tokens"])
    threshold = table.get("long_context_threshold_input_tokens")
    context = "long_context" if threshold and total_input > threshold else "standard"
    try:
        tier = (table.get("tier_aliases") or {}).get(service_tier, service_tier)
        rates = table["tiers"][tier][context]
        cached = int(usage.get("cached_input_tokens") or 0)
        written = int(usage.get("cache_write_tokens") or 0)
        uncached = max(0, total_input - cached - written)
        cost = {
            "input_cost": uncached * rates["input"] / 1e6,
            "cached_input_cost": cached * rates["cached_input"] / 1e6,
            "cache_write_cost": written * rates["cache_write"] / 1e6 if written else 0.0,
            "output_cost": int(usage["output_tokens"]) * rates["output"] / 1e6,
        }
    except (KeyError, TypeError, ValueError):
        return None
    cost = {key: round(value, 8) for key, value in cost.items()}
    cost["total_cost"] = round(sum(cost.values()), 8)
    cost["currency"] = "USD"
    cost["service_tier"] = service_tier
    cost["context_band"] = context
    return cost


def _usage_from_response(body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    input_details = usage.get("input_tokens_details") or {}
    output_details = usage.get("output_tokens_details") or {}
    return {
        "input_tokens": usage.get("input_tokens"),
        "cached_input_tokens": input_details.get("cached_tokens"),
        "cache_write_tokens": input_details.get("cache_write_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": output_details.get("reasoning_tokens"),
        "total_tokens": usage.get("total_tokens"),
    }


# --------------------------------------------------------------------------- errors


def redact_body(text: Any, api_key: str = "") -> str:
    """Remove key material; keep the whole body."""
    value = str(text or "")
    if api_key:
        value = value.replace(api_key, "[redacted]")
    return re.sub(r"\bsk-[A-Za-z0-9_\-*]{6,}", "[redacted]", value)


def redact(text: Any, api_key: str = "") -> str:
    return redact_body(text, api_key)[:4000]


@dataclass
class ExtractionOutcome:
    status: str  # completed | failed | uncertain
    model: str
    failure_classification: Optional[str] = None
    failure_detail: Optional[str] = None
    provider_error: Optional[Dict[str, Any]] = None
    request_id: Optional[str] = None
    response_id: Optional[str] = None
    response_model: Optional[str] = None
    candidate_json: Optional[Dict[str, Any]] = None  # exactly what the model returned
    statement: Optional[Dict[str, Any]] = None  # normalised application shape
    raw_response: Optional[Dict[str, Any]] = None
    usage: Optional[Dict[str, Any]] = None
    cost: Optional[Dict[str, Any]] = None
    validation: Optional[str] = None
    quality: Optional[Dict[str, Any]] = None
    page_count: Optional[int] = None
    client_request_id: Optional[str] = None
    requested_service_tier: str = REQUESTED_SERVICE_TIER
    returned_service_tier: Optional[str] = None
    diagnostics: Optional[Dict[str, Any]] = None
    duration_seconds: float = 0.0
    retry_count: int = 0
    attempts: List[Dict[str, Any]] = field(default_factory=list)


class RequestJournal:
    """Durable record of what was sent and received. The default keeps nothing.

    ``before_send`` runs before each attempt; if it raises, nothing is sent.
    ``after_response`` runs before the body is interpreted; if it raises, the
    caller sees the exception and the item is never marked completed.
    """

    def before_send(self, attempt: int, client_request_id: str) -> None:
        pass

    def after_response(
        self,
        attempt: int,
        http_status: int,
        request_id: Optional[str],
        raw_body: str,
        usage: Optional[Dict[str, Any]],
        service_tier: Optional[str],
    ) -> None:
        pass


def _not_transmitted(exc: BaseException) -> bool:
    """True only when the connection was never established."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError) and exc.args:
        reason = getattr(exc.args[0], "reason", None)
        return type(reason).__name__ in {"NewConnectionError", "NameResolutionError"}
    return False


def _response_text(response: Any) -> str:
    content = getattr(response, "content", None)
    if isinstance(content, bytes):
        return content.decode("utf-8", errors="replace")
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    return json.dumps(response.json(), ensure_ascii=False)


def _error_body(response: Any) -> Dict[str, Any]:
    try:
        error = response.json().get("error")
        if isinstance(error, dict):
            return error
    except Exception:
        pass
    return {"message": getattr(response, "text", "")}


def _retry_after(response: Any) -> Optional[float]:
    try:
        return max(0.0, float(response.headers.get("Retry-After")))
    except (TypeError, ValueError, AttributeError):
        return None


def _send(
    config: OpenAISalesConfig,
    payload: Dict[str, Any],
    outcome: ExtractionOutcome,
    post: Callable[..., Any],
    sleep: Callable[[float], None],
    journal: RequestJournal,
) -> Optional[Dict[str, Any]]:
    """POST with bounded retries. Returns the response body, or None after
    recording the failure on ``outcome``.

    Only a 429 rate limit, a 503, or a connection that was never established
    is retried. Anything that leaves the result unknown marks the item
    ``uncertain`` and it is not sent again.
    """
    total = config.max_retries + 1
    for attempt in range(1, total + 1):
        client_id = str(uuid.uuid4())
        record: Dict[str, Any] = {"attempt": attempt, "client_request_id": client_id}
        journal.before_send(attempt, client_id)
        outcome.attempts.append(record)
        outcome.retry_count = attempt - 1
        outcome.client_request_id = client_id
        outcome.request_id = None  # never report an earlier attempt's id
        retry_in: Optional[float] = None
        try:
            response = post(
                API_URL,
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                    "X-Client-Request-Id": client_id,
                },
                json=payload,
                timeout=(10, config.timeout_seconds),
                allow_redirects=False,
            )
        except Exception as exc:
            record["error"] = type(exc).__name__
            if _not_transmitted(exc):
                _fail(outcome, "failed", "provider_unavailable", "connection_not_established", config, exc)
                retry_in = 2.0 ** (attempt - 1)
            elif isinstance(exc, requests.exceptions.Timeout):
                _fail(outcome, "uncertain", "provider_timeout", "no_response_in_time", config, exc)
                return None
            else:
                _fail(outcome, "uncertain", "provider_unavailable", "transport_error", config, exc)
                return None
        else:
            code = int(response.status_code)
            request_id = response.headers.get("x-request-id")
            outcome.request_id = request_id
            record.update({"http_status": code, "request_id": request_id})
            body: Any = None
            try:
                body = response.json()
            except ValueError:
                pass
            usage = tier = None
            if isinstance(body, dict):
                tier = body.get("service_tier")
                try:
                    usage = _usage_from_response(body)
                except (AttributeError, TypeError):
                    pass  # an odd usage block must not stop the body being saved
            journal.after_response(
                attempt, code, request_id, redact_body(_response_text(response), config.api_key), usage, tier
            )
            if 200 <= code < 300:
                outcome.failure_classification = None
                outcome.failure_detail = None
                outcome.provider_error = None
                if not isinstance(body, dict):
                    # Accepted (and probably billed) but the reply is unreadable.
                    _fail(outcome, "uncertain", "invalid_json", "unparseable_http_body", config)
                    return None
                return body
            error = _error_body(response)
            outcome.provider_error = {
                "http_status": code,
                "type": error.get("type"),
                "code": error.get("code"),
                "param": error.get("param"),
                "message": redact(error.get("message"), config.api_key),
            }
            record["error"] = error.get("code") or error.get("type") or f"http_{code}"
            status, classification, retryable = "failed", "provider_rejected", False
            if code == 429:
                classification = "provider_rate_limited"
                retryable = not (
                    {str(error.get("code")), str(error.get("type"))} & QUOTA_ERROR_CODES
                )
            elif code == 503:
                classification, retryable = "provider_unavailable", True
            elif code in (408, 502, 504, 524):
                status, classification = "uncertain", "provider_timeout"
            elif code >= 500:
                status, classification = "uncertain", "provider_unavailable"
            outcome.status = status
            outcome.failure_classification = classification
            outcome.failure_detail = str(record["error"])
            if retryable:
                retry_in = _retry_after(response) or 2.0 ** (attempt - 1)
        if retry_in is None or attempt >= total:
            return None
        sleep(min(retry_in, MAX_BACKOFF_SECONDS))
    return None


def _fail(
    outcome: ExtractionOutcome,
    status: str,
    classification: str,
    detail: str,
    config: OpenAISalesConfig,
    exc: Optional[BaseException] = None,
) -> ExtractionOutcome:
    outcome.status = status
    outcome.failure_classification = classification
    outcome.failure_detail = detail
    if exc is not None:
        outcome.provider_error = {
            "type": type(exc).__name__,
            "message": redact(exc, config.api_key),
        }
    return outcome


# --------------------------------------------------------------------------- extraction


def _final_answer(body: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """``(text, problem)`` of the message that holds the structured answer.

    A response can carry several messages. ``phase == "final_answer"`` wins;
    otherwise commentary is ignored and the last message that parses as a JSON
    object is used.
    """
    messages: List[Tuple[Optional[str], str, bool]] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("role") not in (None, "assistant"):
            continue
        parts = [p for p in item.get("content") or [] if isinstance(p, dict)]
        text = "".join(p.get("text") or "" for p in parts if p.get("type") == "output_text")
        refused = any(p.get("type") == "refusal" for p in parts)
        messages.append((item.get("phase"), text, refused))
    final = [m for m in messages if m[0] == "final_answer"]
    candidates = final[-1:] or [m for m in messages if m[0] != "commentary"]
    if candidates and candidates[-1][2]:
        return "", "refusal"
    with_text = [m[1] for m in candidates if m[1].strip()]
    if not with_text:
        return "", "refusal" if any(m[2] for m in messages) else "empty"
    for text in reversed(with_text):
        try:
            if isinstance(json.loads(text), dict):
                return text, None
        except ValueError:
            continue
    return with_text[-1], None


def _restore_model_figures(source: Dict[str, Any], statement: Dict[str, Any]) -> None:
    """Put the model's quantities, money and totals back after normalisation.

    The shared normaliser applies layout rules written for the other parsers. One
    of them nulls every amount when the title says "Group Wise Sales", even when
    the amounts are printed. For GPT it may clean names, headers and heading
    rows, but it may not change a figure. A null from the model stays null.
    """
    rows = source.get("line_items") or []
    for row in statement.get("line_items") or []:
        index = (row.get("extra") or {}).get(_ROW_MARKER)
        if not isinstance(index, int) or not 0 <= index < len(rows):
            continue
        raw = rows[index]
        for name in (*_QTY_FIELDS, *_MONEY_FIELDS):
            if name in raw or name in row:
                row[name] = raw.get(name)
        extra = row.setdefault("extra", {})
        for name, value in (raw.get("extra") or {}).items():
            if value is not None or name in extra:
                extra[name] = value
    raw_totals = source.get("totals") or {}
    totals = statement.setdefault("totals", {})
    for name in ("sales_value", "closing_value"):
        totals[name] = raw_totals.get(name)
    extra = totals.setdefault("extra", {})
    for name, value in (raw_totals.get("extra") or {}).items():
        if value is not None or name in extra:
            extra[name] = value


def _normalise(candidate: Dict[str, Any], filename: str, ext: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return ``(statement, normalisation report)`` using the existing normaliser."""
    from services.gemini_extraction_fallback import _finish_gemini_result

    # The normaliser mutates nested dicts; keep the model's JSON untouched. The
    # marker travels in each row's ``extra`` so rows can be matched afterwards.
    version = candidate.get("prompt_version")
    working = v2.for_normaliser(candidate) if version else json.loads(json.dumps(candidate))
    for index, row in enumerate(working.get("line_items") or []):
        row["extra"][_ROW_MARKER] = index
    statement = _finish_gemini_result(working, filename, ext)
    source_json = v2.for_normaliser(candidate) if version else candidate
    attempted = compare_normalisation(source_json, statement)["flags"]
    _restore_model_figures(source_json, statement)
    # The report describes the statement that is returned; flags the restore
    # undid are listed separately.
    report = compare_normalisation(source_json, statement)
    report["overridden_flags"] = sorted(set(attempted) - set(report["flags"]))
    for row in statement.get("line_items") or []:
        index = (row.get("extra") or {}).pop(_ROW_MARKER, None)
        if version and isinstance(index, int):
            source = candidate["line_items"][index]
            for name in ("free_qty", "sales_return_qty", "purchase_return_qty", "rate", "unit_basis",
                         "pack_size", "line_check", "line_check_reason"):
                row[name] = source.get(name)
    extra = statement.setdefault("totals", {}).setdefault("extra", {})
    if version:
        for name in ("prompt_version", "column_headers", "page_row_counts", "total_check"):
            statement[name] = candidate.get(name)
        statement["server_checks"] = v2.server_checks(candidate)
    extra["extraction_method"] = "openai_sales_extraction"
    return statement, report


# --------------------------------------------------------------------------- diagnostics

_HEADER_FIELDS = ("stockist_name", "stockist_address", "company_name", "period_from", "period_to", "report_title")
_TEXT_FIELDS = ("product_code", "product_name", "packing")
_QTY_FIELDS = ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
_MONEY_FIELDS = ("sales_value", "closing_value", "opening_value", "receipts_value")
_ROW_MARKER = "_gpt_row"


def _number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _same(a: Any, b: Any) -> bool:
    x, y = _number(a), _number(b)
    if x is not None and y is not None:
        return abs(x - y) < 1e-9
    return type(a) is type(b) and a == b


def _is_money(name: str) -> bool:
    return name.split(".")[-1] in _MONEY_FIELDS


def _field_changes(raw: Dict[str, Any], new: Dict[str, Any], reason: Optional[str]) -> List[Dict[str, Any]]:
    changed = [k for k in raw if not _same(raw.get(k), new.get(k))]
    changed += [k for k in new if k not in raw and new.get(k) is not None]
    changes = []
    for name in changed:
        before, after = raw.get(name), new.get(name)
        old, now = _number(before), _number(after)
        kind, why = "value_changed", None
        if before is None and now == 0:
            kind, why = "null_to_zero", "existing normaliser fills a missing number with 0"
        elif old == 0 and after is None:
            kind = "zero_to_null"
        elif _is_money(name) and old not in (None, 0) and after in (None, 0):
            moved_to = next(
                (k for k in changed if k != name and _number(new.get(k)) == old and _number(raw.get(k)) != old),
                None,
            )
            kind = "value_moved" if moved_to else "money_cleared"
            if moved_to:
                why = f"same amount now in {moved_to}"
        elif before is None:
            kind = "value_created"
        elif isinstance(before, str) and isinstance(after, str):
            kind = "text_changed"
        changes.append(
            {"field": name, "original": before, "normalised": after, "change": kind, "reason": why or reason}
        )
    return changes


def _flat_row(row: Dict[str, Any]) -> Dict[str, Any]:
    flat = {k: row.get(k) for k in (*_TEXT_FIELDS, *_QTY_FIELDS, *_MONEY_FIELDS) if k in row}
    for key, value in (row.get("extra") or {}).items():
        if key != _ROW_MARKER and not isinstance(value, (dict, list)):
            flat[f"extra.{key}"] = value
    return flat


def _drop_reason(row: Dict[str, Any]) -> Tuple[str, str]:
    """``(flag, reason)`` using the existing predicates, read only."""
    from services import sales_statement_extractor as existing

    name = existing._clean_name(str(row.get("product_name") or ""))
    if not name:
        return "row_dropped_by_validation", "empty_product_name"
    if existing._is_non_product_line_name(name):
        return "row_dropped_as_heading", "existing heading/total/banner name rule"
    if existing._product_wise_is_company_banner(name):
        return "row_dropped_as_heading", "existing company banner rule"
    return "row_dropped_by_validation", "unknown"


def compare_normalisation(candidate: Dict[str, Any], statement: Dict[str, Any]) -> Dict[str, Any]:
    """Row-by-row report of what normalisation did to the model's JSON.

    ``statement`` rows still carry the row marker added by ``_normalise``.
    """
    kept: Dict[int, Dict[str, Any]] = {}
    added: List[Dict[str, Any]] = []
    for row in statement.get("line_items") or []:
        index = (row.get("extra") or {}).get(_ROW_MARKER)
        if isinstance(index, int) and index not in kept:
            kept[index] = row
        else:
            added.append(_flat_row(row))

    flags = set()
    totals_extra = (statement.get("totals") or {}).get("extra") or {}
    repair = (
        "repair_closing_amount_parked_in_sales_value"
        if "closing_amount_unparked_from_sales_value" in totals_extra
        else None
    )
    rows = []
    for index, raw in enumerate(candidate.get("line_items") or []):
        entry: Dict[str, Any] = {
            "row_index": index,
            "original_product_name": raw.get("product_name"),
            "original": _flat_row(raw),
            "retained": index in kept,
            "normalised_product_name": None,
            "normalised": None,
            "drop_reason": None,
            "changes": [],
        }
        if index in kept:
            new = _flat_row(kept[index])
            # Only compare what the model returned, plus any money it gained.
            compare = {k: v for k, v in new.items() if k in entry["original"] or _is_money(k)}
            entry["normalised_product_name"] = new.get("product_name")
            entry["normalised"] = new
            entry["changes"] = _field_changes(entry["original"], compare, repair)
            entry["derived_fields_added"] = sorted(
                k for k, v in new.items() if k not in compare and v is not None
            )
        else:
            flag, entry["drop_reason"] = _drop_reason(raw)
            flags.add(flag)
        for change in entry["changes"]:
            if change["change"] in ("null_to_zero", "zero_to_null", "money_cleared", "value_moved", "value_created"):
                flags.add(change["change"])
            else:
                flags.add("value_changed")
        rows.append(entry)
    if added:
        flags.add("row_added_by_normaliser")

    header = [
        {"field": k, "original": candidate.get(k), "normalised": statement.get(k)}
        for k in _HEADER_FIELDS
        if not _same(candidate.get(k), statement.get(k))
    ]
    if header:
        flags.add("header_changed")
    stockist, company = candidate.get("stockist_name"), candidate.get("company_name")
    if stockist != company and (statement.get("stockist_name"), statement.get("company_name")) == (company, stockist):
        flags.add("identity_swapped")

    raw_totals, new_totals = candidate.get("totals") or {}, statement.get("totals") or {}
    totals = []
    for field_name in ("sales_value", "closing_value", "extra.opening_value", "extra.purchase_value"):
        key = field_name.split(".")[-1]
        nested = field_name.startswith("extra.")
        before = ((raw_totals.get("extra") or {}) if nested else raw_totals).get(key)
        after = ((new_totals.get("extra") or {}) if nested else new_totals).get(key)
        if _same(before, after):
            continue
        flag = (
            "printed_total_removed" if after is None
            else "total_created" if before is None
            else "total_changed"
        )
        flags.add(flag)
        totals.append({"field": field_name, "original": before, "normalised": after, "change": flag, "reason": repair})

    return {
        "source_rows": len(rows),
        "retained_rows": len(kept),
        "dropped_rows": len(rows) - len(kept),
        "flags": sorted(flags),
        # null_to_zero happens on almost every statement; alone it is listed, not escalated.
        "needs_review": bool(flags - {"null_to_zero"}),
        "rows": rows,
        "added_rows": added,
        "header_changes": header,
        "totals_changes": totals,
    }


def run_extraction(
    file_bytes: bytes,
    filename: str,
    *,
    config: Optional[OpenAISalesConfig] = None,
    post: Optional[Callable[..., Any]] = None,
    sleep: Callable[[float], None] = time.sleep,
    journal: Optional[RequestJournal] = None,
) -> ExtractionOutcome:
    """Extract one statement. Provider and document failures are returned, not
    raised. Exceptions from ``journal`` are raised to the caller."""
    config = config or load_config()
    outcome = ExtractionOutcome(status="failed", model=config.model)
    started = time.monotonic()
    try:
        if not config.enabled:
            return _fail(outcome, "failed", "provider_disabled", "OPENAI_SALES_ENABLED is not true", config)
        if not config.api_key:
            return _fail(outcome, "failed", "provider_not_configured", "OPENAI_API_KEY is empty", config)
        try:
            content, ext, outcome.page_count = build_document_content(
                file_bytes, filename, config.image_detail
            )
        except UnsupportedDocument as exc:
            return _fail(outcome, "failed", exc.classification, str(exc), config)

        payload = build_request_payload(config, content)
        with _request_slot(config.max_concurrent_requests):
            body = _send(
                config, payload, outcome, post or requests.post, sleep, journal or RequestJournal()
            )
        if body is None:
            return outcome
        try:
            return _read_response(body, outcome, filename, ext, config)
        except Exception as exc:
            logger.warning("OPENAI_SALES processing_error=%s", type(exc).__name__)
            return _fail(outcome, "uncertain", "processing_error", type(exc).__name__, config, exc)
    finally:
        outcome.duration_seconds = round(time.monotonic() - started, 3)
        logger.info(
            "OPENAI_SALES model=%s status=%s failure=%s request_id=%s retries=%s "
            "duration=%.1fs",
            outcome.model,
            outcome.status,
            outcome.failure_classification or "-",
            outcome.request_id or "-",
            outcome.retry_count,
            outcome.duration_seconds,
        )


def _read_response(
    body: Dict[str, Any],
    outcome: ExtractionOutcome,
    filename: str,
    ext: str,
    config: OpenAISalesConfig,
) -> ExtractionOutcome:
    outcome.raw_response = body
    outcome.response_id = body.get("id")
    outcome.response_model = body.get("model")
    outcome.usage = _usage_from_response(body)
    outcome.returned_service_tier = body.get("service_tier")
    outcome.cost = compute_cost(config.model, outcome.usage, outcome.returned_service_tier)

    state = body.get("status")
    if state in ("failed", "cancelled"):
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        outcome.provider_error = {
            "code": error.get("code"),
            "type": error.get("type"),
            "param": error.get("param"),
            "message": redact(error.get("message"), config.api_key),
        }
        return _fail(outcome, "failed", "provider_failed", str(error.get("code") or state), config)
    if state == "incomplete":
        reason = (body.get("incomplete_details") or {}).get("reason") or "unspecified"
        return _fail(outcome, "failed", "provider_incomplete", str(reason), config)
    if state != "completed":
        # Queued, in progress or unknown: the request may still be running.
        return _fail(outcome, "uncertain", "provider_incomplete", f"status:{state}", config)
    text, problem = _final_answer(body)
    if problem == "refusal":
        return _fail(outcome, "failed", "provider_refused", "refusal", config)
    if problem == "empty":
        return _fail(outcome, "failed", "empty_response", "no_output_text", config)
    try:
        candidate = json.loads(text)
    except ValueError:
        return _fail(outcome, "failed", "invalid_json", "output_is_not_json", config)
    errors = validate_against_schema(candidate, schema_for(config.prompt_version))
    if errors:
        outcome.validation = "; ".join(errors)
        return _fail(outcome, "failed", "schema_validation_failed", errors[0], config)
    outcome.candidate_json = candidate
    outcome.validation = "pass"

    if not any(str(i.get("product_name") or "").strip() for i in candidate["line_items"]):
        return _fail(outcome, "failed", "extraction_quality_failed", "no_product_rows", config)
    try:
        from services.extraction_quality import evaluate_extraction_quality

        statement, outcome.diagnostics = _normalise(candidate, filename, ext)
        quality = evaluate_extraction_quality(statement, {})
    except Exception as exc:
        logger.warning("OPENAI_SALES normalise_failed error=%s", type(exc).__name__)
        return _fail(outcome, "failed", "extraction_quality_failed", f"normalise_error:{type(exc).__name__}", config)
    outcome.statement = statement
    outcome.quality = quality
    severe = sorted(SEVERE_QUALITY_REASONS & set(quality.get("reasons") or []))
    if not statement.get("line_items"):
        severe = severe or ["empty_line_items"]
    if severe:
        return _fail(outcome, "failed", "extraction_quality_failed", ",".join(severe), config)
    outcome.status = "completed"
    outcome.failure_classification = None
    return outcome


def extract_sales_statement_openai(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    """Same call signature and statement shape as ``extract_sales_statement``."""
    outcome = run_extraction(file_bytes, filename)
    if outcome.status == "completed" and outcome.statement is not None:
        return outcome.statement
    from services.sales_statement_extractor import empty_result

    failed = empty_result(filename, os.path.splitext(filename or "")[1].lstrip(".").lower())
    failed["totals"]["extra"].update(
        {
            "extraction_failed": True,
            "extraction_method": "openai_sales_extraction",
            "extraction_failed_reasons": [outcome.failure_classification],
            "provider_request_id": outcome.request_id,
        }
    )
    return failed
