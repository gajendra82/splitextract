"""One paid Gemini Vision pass when the existing extract fails the quality gate.

Does not replace format parsers. Does not calculate missing source values.
Reuses the same quota client as /split-and-extract.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from services.extraction_quality import (
    assess_source_text_quality,
    evaluate_extraction_quality,
    quality_threshold,
)

logger = logging.getLogger(__name__)

_FALLBACK_PROMPT = """
You are extracting a Secondary Sales / Stock Statement (NOT an invoice).
The attachment is the original document page image(s), not an OCR transcript.
Read it visually. Extract only values printed in the document.

Do not invent missing values.
Do not calculate a missing quantity or amount from other columns.
Do not compute closing_value as closing_qty × (sales_value / sales_qty).
If a closing value is printed, copy that printed closing value exactly.
If closing value is not printed, return null.
If sales value is not printed, return null.
Preserve product names, packing, and product codes as printed.
Do not expand a short printed name into a catalogue name.
Do not invent product rows that are not visible on the image.
Do not use the filename as the statement period.
A date printed beside the stockist name is a run date unless the document
also prints a From and To period. Use the From and To period when it is printed.
Read every supplied page. Do not stop after the first page.
Do not treat a total, subtotal, address, GSTIN, or page footer as a product.
Do not treat STOCK REPORT / COMPANY NAME banner lines as products.

When headers are Product Name|Pack|Rate|Previous Last Sale|Previous Sale|
Opening|Receipt|Sales|Free|Sales RTN|Sale Value|Purchase RTN|Others|
Closing|Cl Value|expQty|nonMove Qty|Flag:
- Previous Last Sale and Previous Sale are last-month history — never map
  them to opening_qty, receipts_qty, or sales_qty.
- opening_qty = Opening, receipts_qty = Receipt, sales_qty = Sales.
- sales_value = Sale Value (money after Sales RTN), never leave it 0/null
  when a Sale Value digit is printed.
- closing_qty = Closing, closing_value = Cl Value.
- Keep blank Free / Sales RTN / Purchase RTN / Others cells so columns do
  not shift left.
- When the same header band repeats in stacked blocks, continue one table
  top-to-bottom; emit each visible product once; never invent catalog SKUs.
- Mark ----Total---->> / ---Total--->> as totals (not a product row).
  Copy its Sale Value into totals.sales_value and Cl Value into
  totals.closing_value.

When headers are Item Name|Op.|Pur|SP|Aug|Sep|Sale|SFree|Ins Sale|Ins Free|
Stk|Rate|Sh.E (Stock and Sales Report):
- Op. -> opening_qty, Pur -> receipts_qty, Sale -> sales_qty, Stk -> closing_qty.
- Rate -> extra.rate ONLY. NEVER put Rate into closing_value or sales_value.
  Many rows print only Rate with blank Op/Pur/Sale/Stk — closing_value stays null.
- Aug/Sep (any month pair) -> extra.prior_month_a_qty / prior_month_b_qty
  (also aug_qty/sep_qty). NEVER receipts_qty / sales_qty / opening_qty.
- SP / SFree / Ins Free -> extra (not sales_qty). Ins Sale -> extra.institution_sale_qty.
- Sh.E -> ignore. No per-row closing_value column on this layout.
- stockist_name = letterhead agency; stockist_address = street/city/PIN under it;
  company_name = division band (e.g. 068 HIMALAYA ZEAL DIV), not the letterhead.
- Skip division banners like "068 HIMALAYA ZEAL DIV" as products.
- Footer Opg.Stk Val / Cl.Stk Val / Pur Val / Sales Val / SalRet Val /
  NetSal (GVal) are totals only. When multiple TOTAL / GRAND TOTAL bands
  print, use ONLY the last GRAND TOTAL (else the last TOTAL).

When headers are Op.Bal / Receipt / Total / Issue / Closing (qty-only Sales & Stock,
optional Dump / Near Expiry / Remain Day — no Sale Value column):
- opening_qty = Op.Bal Qty, receipts_qty = Receipt Qty.
- extra.total_stock_qty = Total Qty ONLY (never sales_qty / never closing_qty).
- sales_qty = Issue Qty (positional; copy even when non-zero).
- closing_qty = Closing Balance (positional; do NOT swap with Issue).
- sales_value = null and closing_value = null on every line. Never put Issue Qty
  digits into sales_value. Never invent money.
- Example pattern: Op.Bal=22, Receipt=0, Total=22, Issue=1, Closing=21
  → sales_qty=1, closing_qty=21 (NOT 21/1). A balanced row can still be wrong
  if Issue/Closing were swapped — trust left→right column order.
- Example pattern: Op.Bal=2640, Issue=2551, Closing=89 → sales_qty=2551,
  sales_value=null (2551 is Issue Qty, not money).
- Total Qty must equal opening_qty + receipts_qty when printed.
- Closing Qty must equal Total Qty − Issue Qty when those columns are printed.
- Period "MONTH-OCT 2026" → period_from=2026-10-01, period_to=2026-10-31.

Return JSON only:
{
  "stockist_name": string|null,
  "stockist_address": string|null,
  "company_name": string|null,
  "period_from": "YYYY-MM-DD"|null,
  "period_to": "YYYY-MM-DD"|null,
  "report_title": string|null,
  "line_items": [
    {
      "product_code": string|null,
      "product_name": string,
      "packing": string|null,
      "opening_qty": number|null,
      "receipts_qty": number|null,
      "sales_qty": number|null,
      "sales_value": number|null,
      "closing_qty": number|null,
      "closing_value": number|null,
      "extra": {
        "rate": number|null,
        "prior_month_a_qty": number|null,
        "prior_month_b_qty": number|null,
        "institution_sale_qty": number|null,
        "free_out_qty": number|null
      }
    }
  ],
  "totals": {
    "sales_value": number|null,
    "closing_value": number|null,
    "extra": {
      "opening_value": number|null,
      "purchase_value": number|null
    }
  }
}
"""


def _enabled() -> bool:
    return os.getenv("ENABLE_GEMINI_EXTRACTION_FALLBACK", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _max_pages() -> int:
    try:
        return max(1, int(os.getenv("GEMINI_EXTRACTION_FALLBACK_MAX_PAGES", "4")))
    except ValueError:
        return 4


def _max_attempts() -> int:
    try:
        return max(1, min(3, int(os.getenv("GEMINI_EXTRACTION_FALLBACK_MAX_ATTEMPTS", "1"))))
    except ValueError:
        return 1


def _stamp(result: Dict[str, Any], quality: Dict[str, Any], status: str) -> None:
    extra = result.setdefault("totals", {}).setdefault("extra", {})
    extra["extraction_quality"] = {
        "quality": quality.get("quality"),
        "score": quality.get("score"),
        "reasons": list(quality.get("reasons") or []),
        "threshold": quality_threshold(),
    }
    extra["gemini_fallback"] = status


def _current_request_id(result: Optional[Dict[str, Any]] = None) -> str:
    if result is not None:
        rid = str(
            ((result.get("totals") or {}).get("extra") or {}).get("request_id") or ""
        ).strip()
        if rid:
            return rid
    try:
        from services.sales_extraction_runtime import get_sales_runtime_context

        ctx = get_sales_runtime_context()
        rid = getattr(ctx, "request_id", None) if ctx is not None else None
        if rid:
            return str(rid)
    except Exception:
        pass
    try:
        from services.sales_extraction_runtime import _deadline_local

        rid = getattr(_deadline_local, "request_id", None)
        if rid:
            return str(rid)
    except Exception:
        pass
    return "-"


def _log_fallback_decision_current(
    filename: str,
    reason: str,
    decision: str,
    parser: str = "",
    request_id: str = "",
    result: Optional[Dict[str, Any]] = None,
) -> None:
    rid = request_id or _current_request_id(result)
    logger.info(
        "FALLBACK_DECISION_CURRENT request_id=%s file=%s reason=%s decision=%s parser=%s",
        rid or "-",
        filename or "-",
        reason or "none",
        decision,
        parser or "generic",
    )


def _log_gate(
    quality: Dict[str, Any],
    used_gemini: bool,
    filename: str = "",
    result: Optional[Dict[str, Any]] = None,
) -> None:
    decision = (
        "GEMINI_VISION_FALLBACK" if quality.get("should_fallback") else "KEEP_PARSER"
    )
    reason = ",".join(quality.get("reasons") or []) or "none"
    logger.info(
        "[SalesStatement] file=%s parser=%s OCR_quality=%s decision=%s reason=%s gemini=%s",
        filename or "-",
        quality.get("parser") or "generic",
        quality.get("score"),
        decision,
        reason,
        str(used_gemini).lower(),
    )
    _log_fallback_decision_current(
        filename,
        reason,
        decision,
        str(quality.get("parser") or "generic"),
        result=result,
    )


def _source_metadata(file_bytes: bytes, ext: str) -> Dict[str, Any]:
    pages = 0
    embedded_chars = 0
    if ext == ".pdf":
        try:
            import fitz

            doc = fitz.open(stream=file_bytes, filetype="pdf")
            try:
                pages = doc.page_count
                for page in doc:
                    embedded_chars += len(re.sub(r"\s+", "", page.get_text("text") or ""))
            finally:
                doc.close()
        except Exception:
            pages = 0
    image_only = ext == ".pdf" and pages > 0 and embedded_chars < 40
    return {
        "page_count": pages,
        "size": len(file_bytes or b""),
        "embedded_chars": embedded_chars,
        "image_only_pdf": image_only,
        "source_has_visible_data": bool(file_bytes) and len(file_bytes) > 1500,
    }


def _image_part(image_bytes: bytes, mime_type: str = "image/png") -> Dict[str, Any]:
    return {
        "inline_data": {
            "mime_type": mime_type,
            "data": base64.b64encode(image_bytes).decode("ascii"),
        }
    }


def _text_image(text: str) -> bytes:
    from PIL import Image, ImageDraw

    lines = [line[:160] for line in (text or "").splitlines() if line.strip()][:120]
    if not lines:
        lines = ["(empty document)"]
    width = 1400
    height = 24 * len(lines) + 20
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    for index, line in enumerate(lines):
        draw.text((8, 8 + index * 24), line, fill="black")
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _pdf_images(file_bytes: bytes, *, max_pages: Optional[int] = None) -> List[bytes]:
    """Render PDF pages for Vision. Corrupt/truncated PDFs return [] (flagged upstream)."""
    import fitz

    images: List[bytes] = []
    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception as exc:
        logger.info(
            "GEMINI_PDF_UNREADABLE status=flagged error=%s bytes=%s",
            type(exc).__name__,
            len(file_bytes or b""),
        )
        return []
    try:
        limit = _max_pages() if max_pages is None else max(1, int(max_pages))
        # Same page scale as the /split-and-extract vision render.
        # #region agent log
        try:
            import json as _dbg_json, time as _dbg_time
            _sliced = doc[:limit]
            open(r"c:\Users\Prerana Bhalerao\OneDrive\Desktop\splitextract\debug-4e9f84.log","a",encoding="utf-8").write(_dbg_json.dumps({"sessionId":"4e9f84","hypothesisId":"A,B,C,D","location":"gemini_extraction_fallback.py:_pdf_images","message":"before iterate doc slice","data":{"fitz_compat":bool(getattr(fitz,"FITZ_COMPAT",False)),"doc_type":type(doc).__name__,"doc_mod":getattr(type(doc),"__module__",None),"limit":limit,"max_pages":max_pages,"page_count":getattr(doc,"page_count",None),"sliced_type":type(_sliced).__name__},"timestamp":int(_dbg_time.time()*1000),"runId":"pre-fix"})+"\n")
        except Exception as _dbg_exc:
            try:
                open(r"c:\Users\Prerana Bhalerao\OneDrive\Desktop\splitextract\debug-4e9f84.log","a",encoding="utf-8").write(_dbg_json.dumps({"sessionId":"4e9f84","hypothesisId":"C","location":"gemini_extraction_fallback.py:_pdf_images","message":"slice log failed","data":{"err":type(_dbg_exc).__name__,"err_msg":str(_dbg_exc)[:200]},"timestamp":int(_dbg_time.time()*1000),"runId":"pre-fix"})+"\n")
            except Exception:
                pass
        # #endregion
        try:
            for page in doc[:limit]:
                try:
                    pix = page.get_pixmap(matrix=fitz.Matrix(2.5, 2.5), alpha=False)
                    images.append(pix.tobytes("png"))
                except Exception as exc:
                    logger.info(
                        "GEMINI_PDF_PAGE_UNREADABLE page=%s error=%s",
                        getattr(page, "number", "?"),
                        type(exc).__name__,
                    )
        except Exception as _iter_exc:
            # #region agent log
            try:
                import json as _dbg_json2, time as _dbg_time2
                open(r"c:\Users\Prerana Bhalerao\OneDrive\Desktop\splitextract\debug-4e9f84.log","a",encoding="utf-8").write(_dbg_json2.dumps({"sessionId":"4e9f84","hypothesisId":"B,E","location":"gemini_extraction_fallback.py:_pdf_images","message":"doc slice iterate failed","data":{"err":type(_iter_exc).__name__,"err_msg":str(_iter_exc)[:200]},"timestamp":int(_dbg_time2.time()*1000),"runId":"pre-fix"})+"\n")
            except Exception:
                pass
            # #endregion
            raise
        # #region agent log
        try:
            import json as _dbg_json3, time as _dbg_time3
            open(r"c:\Users\Prerana Bhalerao\OneDrive\Desktop\splitextract\debug-4e9f84.log","a",encoding="utf-8").write(_dbg_json3.dumps({"sessionId":"4e9f84","hypothesisId":"B,E","location":"gemini_extraction_fallback.py:_pdf_images","message":"doc slice iterate ok","data":{"n_images":len(images)},"timestamp":int(_dbg_time3.time()*1000),"runId":"post-fix"})+"\n")
        except Exception:
            pass
        # #endregion
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return images


def _pdf_is_image_only(file_bytes: bytes) -> bool:
    meta = _source_metadata(file_bytes, ".pdf")
    return bool(meta.get("image_only_pdf"))


def _sheet_image(file_bytes: bytes, ext: str) -> Optional[bytes]:
    rows: List[List[str]] = []
    try:
        # Read the full product grid (was capped at 60 and dropped ZEAL/half sheets).
        _max_sheet_rows = int(
            os.getenv("STOCK_GEMINI_SHEET_MAX_ROWS", "500") or 500
        )
        _max_sheet_cols = int(
            os.getenv("STOCK_GEMINI_SHEET_MAX_COLS", "16") or 16
        )
        if ext in {".xlsx", ".xlsm"}:
            from openpyxl import load_workbook

            wb = load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
            try:
                ws = wb.worksheets[0]
                for index, row in enumerate(
                    ws.iter_rows(
                        max_row=_max_sheet_rows,
                        max_col=_max_sheet_cols,
                        values_only=True,
                    )
                ):
                    if index >= _max_sheet_rows:
                        break
                    rows.append(
                        ["" if cell is None else str(cell)[:80] for cell in row]
                    )
            finally:
                wb.close()
        else:
            import xlrd

            book = xlrd.open_workbook(file_contents=file_bytes)
            sheet = book.sheet_by_index(0)
            for r in range(min(sheet.nrows, _max_sheet_rows)):
                rows.append(
                    [
                        str(sheet.cell_value(r, c))[:80]
                        for c in range(min(sheet.ncols, _max_sheet_cols))
                    ]
                )
    except Exception as exc:
        logger.info("Gemini fallback could not render spreadsheet: %s", exc)
        return None
    lines = [
        " | ".join(cell for cell in row) for row in rows if any(cell.strip() for cell in row)
    ]
    if not lines:
        return None
    return _text_image("\n".join(lines))


def _word_parts(file_bytes: bytes) -> List[Dict[str, Any]]:
    """Word text/tables as an image, plus embedded pictures when present."""
    parts: List[Dict[str, Any]] = []
    try:
        from docx import Document
        from docx.oxml.ns import qn

        doc = Document(io.BytesIO(file_bytes))
    except Exception as exc:
        logger.info("Gemini fallback could not read word file: %s", exc)
        return []

    lines = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables[:8]:
        for row in table.rows[:40]:
            lines.append(" | ".join(cell.text.strip() for cell in row.cells))
    if lines:
        parts.append(_image_part(_text_image("\n".join(lines)), "image/jpeg"))

    # Embedded images — scanned statements inside .docx
    try:
        count = 0
        for rel in doc.part.rels.values():
            if "image" not in str(getattr(rel, "reltype", "")).lower():
                continue
            blob = rel.target_part.blob
            if not blob or len(blob) < 80:
                continue
            mime = "image/png"
            name = str(getattr(rel.target_part, "partname", "") or "").lower()
            if name.endswith((".jpg", ".jpeg")):
                mime = "image/jpeg"
            elif name.endswith(".webp"):
                mime = "image/webp"
            parts.append(_image_part(blob, mime))
            count += 1
            if count >= _max_pages():
                break
    except Exception as exc:
        logger.info("Gemini fallback could not read word images: %s", exc)
    return parts


def _document_parts(file_bytes: bytes, ext: str) -> List[Dict[str, Any]]:
    ext = (ext or "").lower()
    if ext in {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}:
        mime = {
            ".png": "image/png",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
            ".tif": "image/tiff",
            ".tiff": "image/tiff",
        }.get(ext, "image/jpeg")
        return [
            {
                "inline_data": {
                    "mime_type": mime,
                    "data": base64.b64encode(file_bytes).decode("ascii"),
                }
            }
        ]
    if ext == ".pdf":
        return [_image_part(image, "image/png") for image in _pdf_images(file_bytes)]
    if ext in {".xls", ".xlsx", ".xlsm"}:
        # Phase 3b: native resolver on → never render sheet as JPEG for Gemini.
        try:
            from services.stock_native_resolver import stock_native_resolver_mode

            if stock_native_resolver_mode() == "on":
                return []
        except Exception:
            pass
        image = _sheet_image(file_bytes, ext)
        return [_image_part(image, "image/jpeg")] if image else []
    if ext in {".doc", ".docx"}:
        return _word_parts(file_bytes)
    if ext in {".txt", ".htm", ".html"}:
        # Text-only: Vision needs pixels. Skip Vision; keep parser result.
        return []
    return []


class GeminiEmptyResponseError(ValueError):
    """Vertex returned HTTP 200 but no usable response text."""


class GeminiInvalidJsonError(ValueError):
    """Vertex returned HTTP 200 text that is not sales-statement JSON."""


def _count_inline_image_parts(document_parts: Optional[List[Dict[str, Any]]]) -> int:
    """Count inline image parts eligible for request-scoped media resolution."""
    count = 0
    for part in document_parts or []:
        if not isinstance(part, dict):
            continue
        inline = part.get("inline_data") or part.get("inlineData")
        if not isinstance(inline, dict):
            continue
        mime = str(
            inline.get("mime_type") or inline.get("mimeType") or ""
        ).lower()
        if mime.startswith("image/") or inline.get("data"):
            count += 1
    return count


def _call_gemini(
    file_bytes: bytes,
    ext: str,
    document_parts: Optional[List[Dict[str, Any]]] = None,
    *,
    prompt: Optional[str] = None,
    model_name: Optional[str] = None,
    media_resolution: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """One vision read through the same quota client as /split-and-extract.

    Optional ``model_name`` / ``media_resolution`` / ``timeout_seconds`` apply
    only when callers (Direct Gemini) pass them. Shared vision and quality-gate
    callers omit them and keep the global model config unchanged. Timeout is
    never inferred from the resolved model name alone.
    """
    from services.extraction_logger import log_extraction_event
    from services.sales_statement_extractor import (
        _extract_json_object,
        _gemini_response_text,
    )

    # Imported lazily so this module does not require FastAPI/app at import time.
    call_gemini_with_quota = None
    try:
        from app import call_gemini_with_quota as _app_call_gemini, get_current_model_config

        model_config = dict(get_current_model_config() or {})
        call_gemini_with_quota = _app_call_gemini
    except Exception:
        model_config = {
            "name": (
                os.getenv("VISION_MODEL")
                or os.getenv("GEMINI_MODEL")
                or "gemini-3.5-flash-lite"
            ).strip()
            or "gemini-3.5-flash-lite",
            "timeout": int(os.getenv("GEMINI_TIMEOUT_SECONDS", "60") or 60),
            "max_output_tokens": int(
                os.getenv("GEMINI_MAX_OUTPUT_TOKENS", "8192") or 8192
            ),
        }

    override_name = str(model_name or "").strip()
    if override_name:
        # Request-scoped Direct Gemini model only. Never rewrite global config.
        model_config = dict(model_config)
        model_config["name"] = override_name

    # Request-scoped timeout only when the Direct Gemini caller passes it
    # (explicit direct_gemini_model=gemini-3.8-flash). Do not infer from name.
    call_timeout = int(model_config.get("timeout") or 60)
    if timeout_seconds is not None:
        try:
            call_timeout = max(1, int(timeout_seconds))
        except (TypeError, ValueError):
            call_timeout = int(model_config.get("timeout") or 60)
        logger.info(
            "GSTL_DIRECT_GEMINI_TIMEOUT model=%s timeout_seconds=%s",
            model_config.get("name"),
            call_timeout,
        )

    parts = [{"text": prompt or _FALLBACK_PROMPT}]
    parts.extend(
        document_parts if document_parts is not None else _document_parts(file_bytes, ext)
    )
    if len(parts) < 2:
        return None
    generation_config: Dict[str, Any] = {
        "temperature": 0.0,
        "maxOutputTokens": model_config.get("max_output_tokens") or 8192,
    }
    applied_media = str(media_resolution or "").strip() or None
    if applied_media:
        # Caller already gated to a single eligible image part.
        generation_config["mediaResolution"] = applied_media
        logger.info(
            "GSTL_DIRECT_GEMINI_MEDIA_RESOLUTION model=%s mediaResolution=%s",
            model_config.get("name"),
            applied_media,
        )
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": generation_config,
    }
    sales_generate = None
    try:
        from services.sales_extraction_runtime import (
            sales_generate_content_via_vertex as _sales_generate,
        )

        sales_generate = _sales_generate
    except Exception:
        sales_generate = None

    logger.info(
        "GSTL_DIRECT_GEMINI_CALL model=%s mediaResolution=%s timeout_seconds=%s",
        model_config.get("name"),
        applied_media or "-",
        call_timeout,
    )
    if sales_generate is not None:
        # Sales path owns Vertex retries. On exhaustion propagate the provider
        # failure — never open a second same-model call via call_gemini_with_quota.
        response = sales_generate(
            model=model_config["name"],
            payload=payload,
            timeout=call_timeout,
            label="gemini_extraction_fallback",
        )
    elif call_gemini_with_quota is not None:
        response = call_gemini_with_quota(
            model=model_config["name"],
            payload=payload,
            timeout=call_timeout,
            request_type="vision",
        )
    else:
        raise RuntimeError("No Gemini client available for extraction fallback")

    if not response:
        raise GeminiEmptyResponseError("empty gemini http response")
    data = response.json() if hasattr(response, "json") else {}
    usage = (data or {}).get("usageMetadata") or {}
    log_extraction_event(
        document_id="secondary-sales",
        document_type=ext or "unknown",
        selected_strategy="gemini_extraction_fallback",
        vision_model_used=str(model_config.get("name") or ""),
        input_tokens=int(usage.get("promptTokenCount") or 0),
        output_tokens=int(usage.get("candidatesTokenCount") or 0),
    )
    text = _gemini_response_text(response)
    if not str(text or "").strip():
        raise GeminiEmptyResponseError("empty gemini response text")
    parsed = _extract_json_object(text)
    if not isinstance(parsed, dict):
        raise GeminiInvalidJsonError("gemini response is not sales-statement json")
    return parsed


def repair_closing_amount_parked_in_sales_value(result: Dict[str, Any]) -> Dict[str, Any]:
    """Move a closing AMOUNT column that was read into sales_value.

    Layout: OP-ST|RECPT|F_RE|TOTAL|ISSUE|FREE_I|CL STOCK|RATE|AMOUNT (#24868).
    AMOUNT = CL STOCK x RATE, but vision reads it as sales_value. Only fires
    when the money matches closing_qty x rate (not sales_qty x rate) on most
    rows and no closing_value is present.
    """
    items = [x for x in (result.get("line_items") or []) if isinstance(x, dict)]

    def _f(v: Any) -> Optional[float]:
        try:
            return None if v in (None, "") else float(v)
        except (TypeError, ValueError):
            return None

    def _near(a: float, b: float) -> bool:
        return abs(a - b) <= max(1.0, abs(b) * 0.01)

    if len(items) < 3:
        return result
    if any((_f(x.get("closing_value")) or 0) != 0 for x in items):
        return result
    close_hits = sales_hits = checked = 0
    for x in items:
        rate = _f((x.get("extra") or {}).get("rate"))
        sv, cq, sq = _f(x.get("sales_value")), _f(x.get("closing_qty")), _f(x.get("sales_qty"))
        if not rate or sv is None or cq is None or not sv:
            continue
        if sq is not None and _near(cq, sq):
            continue  # ambiguous row
        checked += 1
        if _near(sv, cq * rate):
            close_hits += 1
        elif sq is not None and _near(sv, sq * rate):
            sales_hits += 1
    if checked < 3 or close_hits < 0.8 * checked or sales_hits:
        return result
    for x in items:
        sv = _f(x.get("sales_value"))
        x["closing_value"] = sv if sv is not None else x.get("closing_value")
        x["sales_value"] = None
    totals = result.setdefault("totals", {})
    if _f(totals.get("sales_value")) and not _f(totals.get("closing_value")):
        totals["closing_value"] = totals.get("sales_value")
    totals["sales_value"] = None
    extra = totals.setdefault("extra", {})
    if isinstance(extra, dict):
        extra["closing_amount_unparked_from_sales_value"] = close_hits
    return result


def _finish_gemini_result(
    parsed: Dict[str, Any], filename: str, ext: str
) -> Dict[str, Any]:
    from services.sales_statement_extractor import (
        _apply_parsed_sales_json,
        _apply_stock_identity_validation,
        _ensure_stock_qty_value_fields,
        _product_wise_drop_banner_items,
        _sanitize_statement_financials,
        empty_result,
    )
    from services.stock_image_vision import repair_op_pur_sale_stk_rate_misfile
    from services.stock_native_resolver import repair_opbal_qty_only_fields

    result = empty_result(filename, (ext or "").lstrip("."))
    result = _apply_parsed_sales_json(result, parsed)
    result.setdefault("totals", {}).setdefault("extra", {})
    result["totals"]["extra"]["extraction_method"] = "gemini_extraction_fallback"
    # Preserve cells/detected_columns briefly for Stk|Rate layout repair.
    if isinstance(parsed.get("detected_columns"), list):
        result["totals"]["extra"]["detected_columns"] = [
            c for c in parsed["detected_columns"] if isinstance(c, dict)
        ]
    for src, dst in zip(parsed.get("line_items") or [], result.get("line_items") or []):
        if not isinstance(src, dict) or not isinstance(dst, dict):
            continue
        cells = src.get("cells")
        if isinstance(cells, dict) and cells:
            extra = dst.setdefault("extra", {})
            if isinstance(extra, dict):
                extra["cells"] = dict(cells)
        src_extra = src.get("extra") if isinstance(src.get("extra"), dict) else {}
        if src_extra:
            dst_extra = dst.setdefault("extra", {})
            if isinstance(dst_extra, dict):
                for key in (
                    "rate",
                    "prior_month_a_qty",
                    "prior_month_b_qty",
                    "aug_qty",
                    "sep_qty",
                    "institution_sale_qty",
                    "free_out_qty",
                    "total_stock_qty",
                    "total_stock",
                    "dump_qty",
                    "near_expiry_qty",
                    "remain_day_stock",
                ):
                    if src_extra.get(key) not in (None, "") and dst_extra.get(key) in (
                        None,
                        "",
                    ):
                        dst_extra[key] = src_extra.get(key)
    result = repair_op_pur_sale_stk_rate_misfile(result)
    result = repair_closing_amount_parked_in_sales_value(result)
    for item in result.get("line_items") or []:
        if isinstance(item, dict):
            ex = item.get("extra") if isinstance(item.get("extra"), dict) else None
            if isinstance(ex, dict):
                ex.pop("cells", None)
    result = _sanitize_statement_financials(result)
    # Op.Bal qty-only: stamp qty_only + unpark Issue from sales_value BEFORE
    # identity/recon so money_from_qty cannot steal large Issue counts.
    result = repair_opbal_qty_only_fields(result)
    result = _apply_stock_identity_validation(result)
    result = _ensure_stock_qty_value_fields(result)
    return _product_wise_drop_banner_items(result)


_IMAGE_COLUMN_IDENTIFY_PROMPT = """\
This is a pharmaceutical stock / sales statement image (photo, scan, or screenshot).
Look at the TABLE COLUMN HEADERS ONLY (the row that labels the data columns).

For each column header, identify what field it represents.
Return a JSON array ordered LEFT-TO-RIGHT across the page:

[
  {"header": "exact header text as printed", "field": "<field>"},
  ...
]

<field> must be one of:
  serial, product_name, packing, batch,
  opening_qty, opening_value,
  purchase_qty, purchase_value,
  sales_qty, sales_value,
  closing_qty, closing_value,
  free_qty, rate, ignore

Rules:
- "OPENING STOCK" / "Op. Stk" / "OP BAL" / "Opening" → opening_qty
- "OPENING VALUE" / "OP VAL" / "Op.Val" → opening_value
- "PURCHASE" / "RECEIPT" / "REC" / "In" / "Inward" / "Pur" → purchase_qty
- "PURCHASE VALUE" / "Pur Val" / "Receipt Value" → purchase_value
- "SALE" / "ISSUE" / "SALES" / "Out" / "Outward" → sales_qty
- "SALE VALUE" / "SALES VALUE" / "Issue Value" / "Sal.Val" / "Sa val" / "Sale Amt" / "Sales Amount" → sales_value
- "CLOSING STOCK" / "CL STK" / "CL.QTY" / "BAL QTY" / "Balance" / "Bal" → closing_qty
- "CLOSING VALUE" / "CL VAL" / "Cl.Val" / "Bal Val" / "Stock Value" / "Stk Val" → closing_value
- "MRP" / "RATE" / "PTR" → rate
- SNO / SR / S.NO → serial
- ITEM / PRODUCT / PARTICULARS / DESCRIPTION → product_name
- PACK / PACKING / UNIT → packing
- Ignore LMS, dump, near-expiry, sample, return, free columns → ignore

Return ONLY the JSON array.
"""


def gemini_column_aware_image_extract(
    file_bytes: bytes,
    filename: str,
    ext: str,
) -> Optional[Dict[str, Any]]:
    """Two-pass Gemini extraction for images: identify columns first, then extract.

    Pass 1: Send image + column-identify prompt → get column layout
    Pass 2: Build a column-specific extraction prompt → extract with correct mapping

    Returns a finished result dict or None on failure.
    """
    from services.sales_statement_extractor import (
        _extract_json_array_from_text,
        _gemini_response_text,
    )
    try:
        from services.sales_extraction_runtime import (
            sales_generate_content_via_vertex as generate_content_via_vertex,
        )
    except Exception:
        return None

    model = os.getenv("VISION_MODEL", "gemini-2.5-flash-lite").strip()
    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"

    # --- Pass 1: Column identification ---
    b64 = base64.b64encode(file_bytes).decode("ascii")
    col_payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": _IMAGE_COLUMN_IDENTIFY_PROMPT},
                    {"inline_data": {"mime_type": mime, "data": b64}},
                ],
            }
        ],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 4096},
    }

    gemini_columns = None
    for attempt in range(2):
        try:
            response = generate_content_via_vertex(
                model=model, payload=col_payload, timeout=60,
            )
            text = _gemini_response_text(response)
            parsed = _extract_json_array_from_text(text)
            if parsed and len(parsed) >= 3:
                gemini_columns = parsed
                break
        except Exception as exc:
            logger.info(
                "IMAGE_COLUMN_IDENTIFY file=%s attempt=%d error=%s",
                filename, attempt, type(exc).__name__,
            )
            time.sleep(min(2 ** attempt, 4))

    if not gemini_columns:
        logger.info("IMAGE_COLUMN_IDENTIFY file=%s status=no_columns", filename)
        return None

    col_fields = [c.get("field", "ignore") for c in gemini_columns]
    col_headers = [c.get("header", "?") for c in gemini_columns]
    logger.info(
        "IMAGE_COLUMN_IDENTIFY file=%s columns=%s headers=%s",
        filename, col_fields, col_headers,
    )

    # --- Build column-specific extraction prompt ---
    field_map = {
        "serial": None,
        "product_name": "product_name",
        "packing": "packing",
        "batch": None,
        "opening_qty": "opening_qty",
        "opening_value": "extra.opening_value",
        "purchase_qty": "receipts_qty",
        "purchase_value": "extra.receipts_value",
        "sales_qty": "sales_qty",
        "sales_value": "sales_value",
        "closing_qty": "closing_qty",
        "closing_value": "closing_value",
        "free_qty": None,
        "rate": "extra.rate",
        "ignore": None,
    }
    col_mapping_lines = []
    for col in gemini_columns:
        hdr = col.get("header", "?")
        fld = col.get("field", "ignore")
        mapped = field_map.get(fld)
        if mapped:
            col_mapping_lines.append(f'- "{hdr}" → {mapped}')

    has_sv = "sales_value" in col_fields
    has_cv = "closing_value" in col_fields
    sv_header = next(
        (c["header"] for c in gemini_columns if c.get("field") == "sales_value"), None
    )
    cv_header = next(
        (c["header"] for c in gemini_columns if c.get("field") == "closing_value"), None
    )

    extract_prompt = f"""This is a pharmaceutical stock / sales statement image.
The column headers on this document are (left to right):
{', '.join(f'"{h}"' for h in col_headers)}

Column mapping (use this EXACTLY — do not guess):
{chr(10).join(col_mapping_lines)}

{"IMPORTANT: The column '" + sv_header + "' is SALES VALUE (money). Copy it into sales_value for each row." if sv_header else "No per-item sales_value column found — set sales_value to null on each item."}
{"The column '" + cv_header + "' is CLOSING VALUE (money). Copy it into closing_value for each row." if cv_header else ""}

Extract every product row. Skip headers, footers, totals, addresses.
Read the TOTAL / GRAND TOTAL footer row into totals (not line_items).
Do not invent values. A blank cell is 0 for qty, null for value.
stockist_name = the shop/distributor name (letterhead), not the company/division.
company_name = the division/manufacturer name on the title line.

Return ONLY JSON:
{{
  "stockist_name": string|null,
  "company_name": string|null,
  "period_from": "YYYY-MM-DD"|null,
  "period_to": "YYYY-MM-DD"|null,
  "line_items": [
    {{
      "product_name": string,
      "packing": string|null,
      "opening_qty": number|null,
      "receipts_qty": number|null,
      "sales_qty": number|null,
      "sales_value": number|null,
      "closing_qty": number|null,
      "closing_value": number|null,
      "extra": {{}}
    }}
  ],
  "totals": {{
    "sales_value": number|null,
    "closing_value": number|null
  }}
}}
"""

    # --- Pass 2: Column-aware extraction ---
    extract_payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": extract_prompt},
                    {"inline_data": {"mime_type": mime, "data": b64}},
                ],
            }
        ],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 8192},
    }

    parsed_result = None
    for attempt in range(2):
        try:
            response = generate_content_via_vertex(
                model=model, payload=extract_payload, timeout=90,
            )
            text = _gemini_response_text(response)
            from services.sales_statement_extractor import _extract_json_object
            parsed_result = _extract_json_object(text)
            if parsed_result and parsed_result.get("line_items"):
                break
        except Exception as exc:
            logger.info(
                "IMAGE_COLUMN_EXTRACT file=%s attempt=%d error=%s",
                filename, attempt, type(exc).__name__,
            )
            time.sleep(min(2 ** attempt, 4))

    if not parsed_result or not parsed_result.get("line_items"):
        logger.info("IMAGE_COLUMN_EXTRACT file=%s status=no_result", filename)
        return None

    # Finish the result through the standard pipeline
    result = _finish_gemini_result(parsed_result, filename, ext)
    result.setdefault("totals", {}).setdefault("extra", {})
    result["totals"]["extra"]["extraction_method"] = "gemini_column_aware_image"
    result["totals"]["extra"]["identified_columns"] = col_fields
    result["totals"]["extra"]["identified_headers"] = col_headers
    logger.info(
        "IMAGE_COLUMN_EXTRACT file=%s items=%d sv=%s",
        filename,
        len(result.get("line_items") or []),
        result.get("totals", {}).get("sales_value"),
    )
    return result


def _controlled_failure(
    filename: str, ext: str, quality: Dict[str, Any], reason: str
) -> Dict[str, Any]:
    from services.sales_statement_extractor import empty_result

    failed = empty_result(filename, (ext or "").lstrip("."))
    failed.setdefault("totals", {}).setdefault("extra", {})
    failed["totals"]["extra"]["extraction_failed"] = True
    failed["totals"]["extra"]["extraction_method"] = "gemini_extraction_fallback"
    _stamp(failed, quality, reason)
    logger.info(
        "[SalesStatement] file=%s GEMINI_FALLBACK status=failed reason=%s",
        filename,
        reason,
    )
    return failed


def _result_is_weak(result: Dict[str, Any], quality: Dict[str, Any]) -> bool:
    """True when returning the parser result would look like a false success."""
    if quality.get("should_fallback"):
        reasons = set(quality.get("reasons") or [])
        if reasons & {
            "empty_line_items",
            "header_as_product_rows",
            "high_ocr_noise",
            "all_zero_suspicious",
            "missing_product_names",
        }:
            # IDENTITY_VETO / stock_identity_failure alone must not wipe the OCR
            # result via _controlled_failure — keep flagged rows (and unresolved).
            return True
    items = []
    if isinstance(result, dict):
        items = [
            i
            for i in (result.get("line_items") or [])
            if isinstance(i, dict)
        ]
        if result.get("multi_statement") and result.get("statements"):
            items = []
            for stmt in result["statements"]:
                if isinstance(stmt, dict):
                    items.extend(
                        i
                        for i in (stmt.get("line_items") or [])
                        if isinstance(i, dict)
                    )
    return not items


def _pack_rate_prev_sale_shift_suspected(result: Dict[str, Any]) -> bool:
    """True when Prev Sale/Opening/Sale Value look column-shifted on Pack|Rate grids.

    Typical failure: sales_value mostly null/0 while Cl Value money lands in
    closing_value, or sales_qty=1 (Previous Last Sale) with large receipts.
    """
    items = [
        i
        for i in (result.get("line_items") or [])
        if isinstance(i, dict)
        and str(i.get("product_name") or "").strip()
        and not re.search(r"total", str(i.get("product_name") or ""), re.I)
    ]
    if len(items) < 8:
        return False

    def _n(v: Any) -> Optional[float]:
        if v is None or isinstance(v, bool):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    sval_missing = 0
    cval_money = 0
    tiny_sales = 0
    for item in items:
        sv = _n(item.get("sales_value"))
        if sv is None or abs(sv) < 0.005:
            sval_missing += 1
        cv = _n(item.get("closing_value"))
        if cv is not None and abs(cv) >= 100.0:
            cval_money += 1
        sq = _n(item.get("sales_qty"))
        if sq is not None and abs(sq - 1.0) < 0.001:
            tiny_sales += 1
    half = max(5, int(0.45 * len(items)))
    if sval_missing >= half and cval_money >= 2:
        return True
    if tiny_sales >= 2 and sval_missing >= half:
        return True
    return False


def try_gemini_vision_extract(
    file_bytes: bytes,
    filename: str,
    ext: str,
) -> Optional[Dict[str, Any]]:
    """Direct Vision extract used as an early escape for unreadable image PDFs.

    Returns a validated statement or None (caller continues existing parsers).
    """
    if not _enabled():
        return None
    document_parts = _document_parts(file_bytes, ext)
    if not document_parts:
        return None
    started = time.time()
    parsed = None
    try:
        for _ in range(_max_attempts()):
            parsed = _call_gemini(file_bytes, ext, document_parts)
            if parsed and parsed.get("line_items"):
                break
    except Exception as exc:
        logger.warning(
            "[SalesStatement] file=%s early Vision unavailable: %s", filename, exc
        )
        return None
    if not parsed or not parsed.get("line_items"):
        return None
    gemini_result = _finish_gemini_result(parsed, filename, ext)
    gemini_quality = evaluate_extraction_quality(
        gemini_result, _source_metadata(file_bytes, ext)
    )
    # Gemini method is weak — re-score ignoring method protection by checking items.
    if not gemini_result.get("line_items"):
        return None
    if gemini_quality.get("reasons") and set(gemini_quality["reasons"]) & {
        "empty_line_items",
        "high_ocr_noise",
        "header_as_product_rows",
        "missing_product_names",
    }:
        return None
    if _pack_rate_prev_sale_shift_suspected(gemini_result):
        logger.info(
            "[SalesStatement] file=%s decision=GEMINI_VISION_FALLBACK "
            "reason=PACK_RATE_PREV_SALE_SHIFT_REJECT rows=%s — defer to "
            "vision_table vertical split",
            filename,
            len(gemini_result.get("line_items") or []),
        )
        return None
    _stamp(gemini_result, gemini_quality, "early_success")
    logger.info(
        "[SalesStatement] file=%s decision=GEMINI_VISION_FALLBACK reason=EARLY_IMAGE_ONLY "
        "pages=%s gemini_duration=%.1fs line_items=%s validation=PASS",
        filename,
        _source_metadata(file_bytes, ext).get("page_count"),
        time.time() - started,
        len(gemini_result.get("line_items") or []),
    )
    return gemini_result


def _log_identity_veto_override(
    result: Dict[str, Any],
    gate: str,
    old_decision: str,
    veto_info: Dict[str, Any],
) -> None:
    rid = _current_request_id(result)
    import json as _json

    logger.info(
        "IDENTITY_VETO_OVERRIDE request_id=%s gate=%s old_decision=%s counts=%s "
        "valid_ratio=%s",
        rid or "-",
        gate,
        old_decision,
        _json.dumps(veto_info.get("counts") or {}),
        veto_info.get("valid_ratio"),
    )


def _attach_gemini_as_candidates(
    ocr_result: Dict[str, Any], gemini_result: Dict[str, Any]
) -> None:
    """Attach Gemini rows onto OCR line items as candidates (never rewrite values).

    Match by product name (exact then fuzzy), never by list index — an inserted
    or missing OCR row (e.g. dropped HIMPLASIA) must not shift every later
    candidate onto the wrong SKU.
    """
    import difflib

    gemini_items = [
        g
        for g in (gemini_result.get("line_items") or [])
        if isinstance(g, dict) and not _is_total_row_name(g.get("product_name"))
    ]
    ocr_items = ocr_result.get("line_items") or []
    remaining = list(range(len(gemini_items)))

    def _pick_gemini(ocr_name: Any) -> Optional[Dict[str, Any]]:
        ocr_key = _normalize_product_key(ocr_name)
        if not ocr_key or not remaining:
            return None
        # Exact key match first.
        for pos, gi in enumerate(list(remaining)):
            g_key = _normalize_product_key(gemini_items[gi].get("product_name"))
            if g_key and g_key == ocr_key:
                remaining.pop(pos)
                return gemini_items[gi]
        # Stem containment (HIMPLASIA vs HIMPLASIA30S / HIORA D vs HIORAD...).
        best_i = -1
        best_ratio = 0.0
        for pos, gi in enumerate(remaining):
            g_key = _normalize_product_key(gemini_items[gi].get("product_name"))
            if not g_key:
                continue
            if ocr_key in g_key or g_key in ocr_key:
                if min(len(ocr_key), len(g_key)) >= 6:
                    remaining.pop(pos)
                    return gemini_items[gi]
            ratio = difflib.SequenceMatcher(None, ocr_key, g_key).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_i = pos
        if best_i >= 0 and best_ratio >= 0.85:
            gi = remaining.pop(best_i)
            return gemini_items[gi]
        return None

    for item in ocr_items:
        if not isinstance(item, dict):
            continue
        extra = item.setdefault("extra", {})
        if not isinstance(extra, dict):
            continue
        candidates = list(extra.get("candidates") or [])
        gem = _pick_gemini(item.get("product_name"))
        if gem is not None:
            candidates.append(
                {
                    "source": "gemini_extraction_fallback",
                    "fields": {
                        k: gem.get(k)
                        for k in (
                            "opening_qty",
                            "receipts_qty",
                            "sales_qty",
                            "closing_qty",
                            "sales_value",
                            "closing_value",
                            "product_name",
                            "packing",
                            "opening_value",
                        )
                    },
                }
            )
        extra["candidates"] = candidates

    # Unmatched Gemini products (dropped OCR rows) — attach as row-level
    # extras so audits can see HIMPLASIA etc. without rewriting OCR values.
    if remaining:
        bag = ocr_result.setdefault("totals", {}).setdefault("extra", {})
        if isinstance(bag, dict):
            orphan_cands = list(bag.get("unmatched_gemini_row_candidates") or [])
            for gi in remaining:
                g = gemini_items[gi]
                orphan_cands.append(
                    {
                        "source": "gemini_extraction_fallback",
                        "fields": {
                            k: g.get(k)
                            for k in (
                                "opening_qty",
                                "receipts_qty",
                                "sales_qty",
                                "closing_qty",
                                "sales_value",
                                "closing_value",
                                "product_name",
                                "packing",
                                "opening_value",
                            )
                        },
                    }
                )
            bag["unmatched_gemini_row_candidates"] = orphan_cands


def _normalize_product_key(name: Any) -> str:
    text = str(name or "").lower()
    return re.sub(r"[^a-z0-9]", "", text)


def _is_total_row_name(name: Any) -> bool:
    key = _normalize_product_key(name)
    if not key:
        return True
    if key.startswith("grouptotal"):
        return True
    return key in {
        "total",
        "grandtotal",
        "grouptotal",
        "subtotal",
        "page total",
        "pagetotal",
        "gtotal",
    } or key.startswith("total") and len(key) <= 12


def _gemini_row_coverage(
    ocr_result: Dict[str, Any], gemini_result: Dict[str, Any]
) -> float:
    """Fraction of OCR product rows matched in Gemini (name exact, then difflib).

    Gemini having *more* rows than OCR is fine (coverage can be 1.0). Only
    under-coverage (< 0.90) blocks picking Gemini by valid_ratio alone.
    """
    import difflib

    ocr_keys = [
        _normalize_product_key(item.get("product_name"))
        for item in (ocr_result.get("line_items") or [])
        if isinstance(item, dict)
        and not _is_total_row_name(item.get("product_name"))
        and _normalize_product_key(item.get("product_name"))
    ]
    gemini_keys = [
        _normalize_product_key(item.get("product_name"))
        for item in (gemini_result.get("line_items") or [])
        if isinstance(item, dict)
        and not _is_total_row_name(item.get("product_name"))
        and _normalize_product_key(item.get("product_name"))
    ]
    if not ocr_keys:
        return 1.0
    remaining = list(gemini_keys)
    matched = 0
    for ocr_key in ocr_keys:
        if ocr_key in remaining:
            remaining.remove(ocr_key)
            matched += 1
            continue
        best_i = -1
        best_ratio = 0.0
        for i, g_key in enumerate(remaining):
            ratio = difflib.SequenceMatcher(None, ocr_key, g_key).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_i = i
        if best_i >= 0 and best_ratio >= 0.85:
            remaining.pop(best_i)
            matched += 1
    return float(matched) / float(len(ocr_keys))


def maybe_apply_gemini_fallback(
    result: Dict[str, Any],
    file_bytes: bytes,
    filename: str,
    ext: str,
) -> Dict[str, Any]:
    """Keep a good existing extract. One Gemini read only when quality fails."""
    from services.stock_row_classifier import (
        bump_gemini_calls,
        classify_result,
        gemini_call_budget,
        get_gemini_calls,
        infer_input_type,
        veto_active_for,
        veto_decision,
    )

    if not _enabled():
        _log_fallback_decision_current(
            filename, "DISABLED", "KEEP_PARSER", result=result
        )
        return result

    meta = _source_metadata(file_bytes, ext)
    meta = dict(meta)
    meta["ext"] = (ext or "").lower()
    input_type = infer_input_type(ext, meta)
    meta["input_type"] = input_type
    veto_on = veto_active_for(input_type)
    veto_info = veto_decision(result, input_type) if veto_on else {
        "veto": False,
        "reason": "veto_inactive",
        "counts": {},
        "valid_ratio": 1.0,
        "flagged_rows": [],
    }
    force_veto = bool(veto_on and veto_info.get("veto"))

    _extra0 = ((result.get("totals") or {}).get("extra") or {})
    decided = _extra0.get("stock_image_vision_decided")
    _opbal_keep = bool(
        str(_extra0.get("layout") or "") == "opbal_issue_closing"
        or str(_extra0.get("total_row_format") or "").startswith("opbal_")
        or str(_extra0.get("extraction_method") or "")
        in {
            "swilerp_page_split_vision",
            "swilerp_opbal_ocr_pages",
            "opbal_issue_closing_parser",
            "opbal_issue_closing_photo",
            "op_opv_reciep_issue_vision",
        }
    )
    if (
        str(_extra0.get("extraction_method") or "") == "op_opv_reciep_issue_vision"
        and (decided or bool(_extra0.get("stock_vision_locked")))
        and float(veto_info.get("valid_ratio") or 1.0) >= 0.85
    ):
        _log_fallback_decision_current(
            filename, "op_opv_reciep_issue_vision", "SKIP_FALLBACK", result=result
        )
        return result
    # Printed TOTAL QTY/VALUE conflicts must never skip fallback as not_needed.
    # Exception: Op.Bal qty-only company GRAND TOTAL vs page line sums — keep
    # printed ISSUE as sales_qty; do not force Gemini (line-sum replacement).
    if _extra0.get("vision_footer_mismatch") and not _opbal_keep:
        decided = False
        force_veto = True
        if isinstance(_extra0, dict):
            _extra0["stock_image_vision_decided"] = False
    # Qty-only ORIC preferred path that left sales_value empty while a printed
    # TOTAL VALUE / dual-footer validation failed — reopen full vision table.
    # Do NOT reopen when the sheet is intentionally qty-only and the printed
    # OPENING|RECEIPT|ISSUE|CLOSING TOTAL was kept (TOTAL_MISMATCH vs line sums
    # is expected). Reopening caused kept_ocr_low_row_coverage to replace a
    # dense Vision read with a short OCR seed and shift mid-table RIC tuples.
    _method0 = str(_extra0.get("extraction_method") or "")
    _ptv = _extra0.get("printed_total_validation")
    _ptv_failed = isinstance(_ptv, dict) and _ptv.get("compared") and _ptv.get("ok") is False
    _sv_missing = result.get("totals", {}).get("sales_value") in (None, "") if isinstance(
        result.get("totals"), dict
    ) else True
    _oric_qty_only_kept = bool(
        _extra0.get("qty_only")
        or str(_extra0.get("layout") or "") == "opening_receipt_issue_closing_qty"
        or str(_method0).startswith("ssa_oric_qty_only")
    )
    if (
        decided
        and _sv_missing
        and not _oric_qty_only_kept
        and (
            _method0.startswith("ssa_oric_qty_only")
            or _extra0.get("stock_image_gemini_status") == "ssa_oric_qty_only_preferred"
        )
        and (
            _ptv_failed
            or _extra0.get("has_printed_sales_value") is False
            or _extra0.get("line_sales_value_sum_source")
            == "unavailable_no_line_values"
        )
    ):
        decided = False
        force_veto = True
        if isinstance(_extra0, dict):
            _extra0["stock_image_vision_decided"] = False
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK reopen "
            "reason=oric_qty_only_missing_total_value method=%s",
            filename,
            _method0 or "ssa_oric_qty_only",
        )
    elif decided and _oric_qty_only_kept and _sv_missing:
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK skip_reopen "
            "reason=oric_qty_only_printed_footer method=%s total_row_source=%s",
            filename,
            _method0 or "ssa_oric_qty_only",
            _extra0.get("total_row_source"),
        )
    if decided and not force_veto:
        _log_fallback_decision_current(
            filename, "stock_image_vision_decided", "SKIP_FALLBACK", result=result
        )
        return result
    if decided and force_veto:
        _log_identity_veto_override(
            result, "stock_image_vision_decided", "SKIP_FALLBACK", veto_info
        )

    quality = evaluate_extraction_quality(result, meta)
    if force_veto:
        reasons = list(quality.get("reasons") or [])
        if "IDENTITY_VETO" not in reasons:
            reasons.insert(0, "IDENTITY_VETO")
        quality = dict(quality)
        quality["reasons"] = reasons
        quality["should_fallback"] = True
        quality["score"] = min(int(quality.get("score") or 0), 40)

    _log_gate(
        quality,
        used_gemini=bool(quality.get("should_fallback")),
        filename=filename,
        result=result,
    )
    if not quality.get("should_fallback") and not force_veto:
        _stamp(result, quality, "not_called")
        return result

    extra = ((result.get("totals") or {}).get("extra") or {})
    parser = str(extra.get("extraction_method") or quality.get("parser") or "generic")

    def _allowlist_skip(gate: str, condition: bool) -> bool:
        if not condition:
            return False
        if force_veto:
            _log_identity_veto_override(result, gate, "KEEP_PARSER", veto_info)
            return False
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK skipped reason=%s",
            filename,
            gate,
        )
        _log_fallback_decision_current(
            filename, gate, "KEEP_PARSER", parser, result=result
        )
        _stamp(result, quality, "not_called")
        return True

    # Native PDF word geometry already reconciled product rows — do not spend
    # Gemini on soft footer/source flags when the row classifier is solid.
    _shadow = extra.get("shadow_row_classification")
    _shadow_ratio = 0.0
    if isinstance(_shadow, dict):
        try:
            _shadow_ratio = float(_shadow.get("valid_ratio") or 0.0)
        except (TypeError, ValueError):
            _shadow_ratio = 0.0
    if _allowlist_skip(
        "pdf_words_native_valid_rows",
        str(extra.get("extraction_method") or "").startswith("pdf_words")
        and len(result.get("line_items") or []) >= 3
        and _shadow_ratio >= 0.9,
    ):
        return result

    # Tally Stock Category Summary / Opening|Inwards|Outwards|Closing Qty+Value.
    # Native pdf_group_qty_value already read the chrome — do not replace.
    if _allowlist_skip(
        "pdf_group_qty_value_layout",
        (
            str(extra.get("extraction_method") or "") == "pdf_group_qty_value"
            or str(extra.get("layout_family") or "")
            == "opening_inwards_outwards_closing"
            or str(extra.get("layout") or "")
            == "opening_inwards_outwards_closing"
        )
        and len(result.get("line_items") or []) >= 3,
    ):
        return result

    # Native PDF word-coordinate free-column tables when row classifier veto
    # did NOT trigger (>=90% valid-like rows, 0 structural errors) and totals/
    # source reconciliation have no errors — keep exact vector coordinates.
    _free_cols_reasons = set(quality.get("reasons") or [])
    if _allowlist_skip(
        "pdf_words_free_columns",
        str(extra.get("extraction_method") or "") == "pdf_words_free_columns"
        and len(result.get("line_items") or []) >= 3
        and not (
            _free_cols_reasons
            & {
                "footer_totals_mismatch",
                "footer_vs_line_qty_mismatch",
                "source_reconciliation_failed",
                "header_as_product_rows",
                "empty_line_items",
            }
        ),
    ):
        return result

    # Marg PRODUCT DESCRIPTION / OPENING / RECEIVE / ISSUE photos.
    if _allowlist_skip(
        "main_stock_column_reader",
        str(extra.get("extraction_method") or "") == "main_stock_sales_statement"
        or str(extra.get("layout") or "") == "opening_receive_issue_closing",
    ):
        return result

    if _allowlist_skip(
        "branch_opening_receipt_closing_balance",
        str(extra.get("extraction_method") or "")
        == "branch_opening_receipt_closing_balance"
        or str(extra.get("layout") or "")
        == "branch_opening_receipt_closing_balance",
    ):
        return result

    if _allowlist_skip(
        "code_item_stock_statement",
        str(extra.get("extraction_method") or "")
        in {
            "code_item_stock_statement_photo",
            "code_item_stock_statement",
        }
        or str(extra.get("layout") or "") == "code_item_stock_statement",
    ):
        return result

    if _allowlist_skip(
        "op_pur_sp_sale_bal_val",
        str(extra.get("extraction_method") or "")
        in {
            "op_pur_sp_sale_bal_val_photo",
            "op_pur_sp_sale_bal_val",
            "pack_op_pur_bal_stock_sale_vision",
            "pack_op_pur_bal_stock_sale",
        }
        or str(extra.get("layout") or "")
        in {
            "op_pur_sp_sale_bal_val",
            "pack_op_pur_bal_stock_sale",
        },
    ):
        return result

    if _allowlist_skip(
        "medivision_op_purc_nm60d",
        str(extra.get("extraction_method") or "")
        in {"medivision_op_purc_nm60d", "medivision_op_val_sr_nm60d"}
        or str(extra.get("layout") or "")
        in {"medivision_op_purc_nm60d", "medivision_op_val_sr_nm60d"},
    ):
        return result

    if _allowlist_skip(
        "product_wise_stock_statement_image",
        str(extra.get("extraction_method") or "")
        == "product_wise_stock_statement_image"
        or str(extra.get("layout") or "") == "product_wise_stock_statement_photo",
    ):
        return result

    if _allowlist_skip(
        "ssa_qty_value_vision",
        str(extra.get("extraction_method") or "")
        in {
            "ssa_qty_value_vision",
            "ssa_qty_value_vision_pdf",
            "ssa_qty_value_opening_repair",
        }
        or str(extra.get("layout") or "") == "ssa_opening_receipt_issue_value",
    ):
        return result

    # PRODUCT|PACKG|SALES|CLOSING|ORD QTY DAY — locked sale_closing_only Vision.
    if _allowlist_skip(
        "product_packg_sales_closing_ord",
        str(extra.get("extraction_method") or "")
        == "product_packg_sales_closing_ord_vision"
        or str(extra.get("layout") or "") == "product_packg_sales_closing_ord",
    ):
        return result

    # Native (GroupWise) Open/Rec/Sale/Close qty+value XLS — never replace with
    # Gemini sheet-screenshot (previously truncated mid-ZEAL at 60 rows).
    if _allowlist_skip(
        "groupwise_qty_value_xls",
        str(extra.get("extraction_method") or "") == "groupwise_qty_value_xls"
        or str(extra.get("layout") or "")
        == "groupwise_opening_receipt_sales_closing_qty_value",
    ):
        return result

    # Marg OPENING/RECEIPT/ISSUE/CLOSING M.EXP grid — native cell map is authoritative.
    # Gemini often returns all-zero product shells and drops printed qtys.
    if _allowlist_skip(
        "marg_closing_mexp",
        str(extra.get("extraction_method") or "")
        in {
            "marg_closing_mexp_xls",
            "marg_closing_mexp_photo",
        }
        or str(extra.get("layout") or "") == "marg_closing_mexp",
    ):
        return result

    # Qty-only OPENING|RECEIPT|ISSUE|CLOSING|M.EXP header-x OCR is authoritative.
    # LstSL / generic Vision shifts whole rows when blank dashes are misread.
    if _allowlist_skip(
        "pack_opening_receipt_issue_mexp",
        str(extra.get("extraction_method") or "")
        == "pack_opening_receipt_issue_mexp"
        or str(extra.get("layout") or "") == "pack_opening_receipt_issue_mexp",
    ):
        return result

    # Marg SALE PURCHASES / PURCHASE SALES qty grid. SSA qty-value last-N
    # mapping glues printed qty onto the product name and zeros columns.
    if _allowlist_skip(
        "marg_sale_purchase_analysis",
        str(extra.get("extraction_method") or "") == "marg_sale_purchase_analysis"
        or str(extra.get("layout") or "") == "marg_sale_purchase_analysis",
    ):
        return result

    # Busy/Himalaya STOCK & SALES ANALYSIS: TOTAL STOCK ≠ CLOSING STOCK.
    # Gemini often maps TOTAL→closing and zeroes sales; keep native mapping.
    if _allowlist_skip(
        "stock_sales_analysis",
        str(extra.get("extraction_method") or "")
        in {
            "stock_sales_analysis",
            "stock_sales_analysis_geometry",
        }
        or str(extra.get("layout") or "") == "stock_sales_analysis",
    ):
        return result

    if _allowlist_skip(
        "swil_receipt_pur_value_vision",
        str(extra.get("extraction_method") or "")
        in {
            "swil_receipt_pur_value_vision",
            "swil_opening_receipt_value",
            "swil_landscape_qty_value",
            "swil_qty_value_pair",
        }
        or str(extra.get("layout") or "")
        in {
            "swil_receipt_pur_value",
            "swil_landscape_qty_value",
            "swil_qty_value_pair",
        },
    ):
        return result

    if _allowlist_skip(
        "packing_opstk_sps_scan",
        str(extra.get("extraction_method") or "") == "packing_opstk_sps_scan"
        or str(extra.get("layout") or "") == "packing_opstk_sps",
    ):
        return result

    if _allowlist_skip(
        "swil_opbal_lastpurc_pdf",
        str(extra.get("extraction_method") or "") == "swil_opbal_lastpurc_pdf",
    ):
        return result

    if _allowlist_skip(
        "opbal_issue_closing_photo",
        str(extra.get("extraction_method") or "")
        in {
            "opbal_issue_closing_photo",
            "swilerp_page_split_vision",
            "swilerp_opbal_ocr_pages",
            "opbal_issue_closing_parser",
        }
        or str(extra.get("layout") or "") == "opbal_issue_closing"
        or str(extra.get("total_row_format") or "").startswith("opbal_"),
    ):
        return result

    # SwilERP double-Retrn Sales & Stock (7 or 10 qty). Dedicated stacked
    # parser already mapped Issue/Closing/both Retrn columns — keep even when
    # identity veto would otherwise prefer Gemini (Gemini shifts Surplus/
    # Shortage into money and drops packing boundaries).
    _swil_retrn_keep = (
        str(extra.get("extraction_method") or "") == "swilerp_retrn_sales_stock"
        or str(extra.get("layout") or "") == "swilerp_retrn_sales_stock"
        or str(extra.get("total_row_format") or "").startswith("swilerp_retrn")
    ) and len(result.get("line_items") or []) >= 3
    if _swil_retrn_keep:
        if force_veto:
            _log_identity_veto_override(
                result, "swilerp_retrn_sales_stock", "KEEP_PARSER", veto_info
            )
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK skipped reason=%s",
            filename,
            "swilerp_retrn_sales_stock",
        )
        _log_fallback_decision_current(
            filename,
            "swilerp_retrn_sales_stock",
            "KEEP_PARSER",
            "swilerp_retrn_sales_stock",
            result=result,
        )
        _stamp(result, quality, "not_called")
        return result

    if _allowlist_skip(
        "header_driven_stock_photo",
        str(extra.get("extraction_method") or "") == "header_driven_stock_photo"
        or str(extra.get("layout") or "") == "header_driven_stock_photo",
    ):
        return result

    if _allowlist_skip(
        "company_detail_op_closing",
        str(extra.get("extraction_method") or "") == "company_detail_op_closing_pdf"
        or str(extra.get("layout") or "") == "company_detail_op_closing",
    ):
        return result

    # TXT/HTML have no visual page — do not invent Vision input.
    if (ext or "").lower() in {".txt", ".htm", ".html"}:
        _stamp(result, quality, "unavailable_text_only")
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK skipped reason=text_only",
            filename,
        )
        _log_fallback_decision_current(
            filename, "text_only", "UNAVAILABLE", parser, result=result
        )
        return result

    # Spreadsheets are cell-addressable. Never render them as a JPEG for Gemini
    # (RATE / free / return columns get shifted into closing_qty).
    if (ext or "").lower() in {".xls", ".xlsx", ".xlsm"}:
        _stamp(result, quality, "unavailable_spreadsheet")
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK skipped reason=spreadsheet",
            filename,
        )
        _log_fallback_decision_current(
            filename, "spreadsheet", "UNAVAILABLE", parser, result=result
        )
        return result

    if get_gemini_calls(result) >= gemini_call_budget(result):
        bag = result.setdefault("totals", {}).setdefault("extra", {})
        if isinstance(bag, dict):
            bag["identity_veto_unresolved"] = True
        _stamp(result, quality, "budget_exhausted")
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK skipped reason=gemini_budget "
            "calls=%s",
            filename,
            get_gemini_calls(result),
        )
        return result

    document_parts = _document_parts(file_bytes, ext)
    if not document_parts:
        _stamp(result, quality, "unavailable")
        if (ext or "").lower() == ".pdf":
            bag = result.setdefault("totals", {}).setdefault("extra", {})
            if isinstance(bag, dict):
                bag["source_flag"] = "corrupt_or_unreadable_pdf"
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK status=failed reason=unavailable",
            filename,
        )
        if _result_is_weak(result, quality):
            return _controlled_failure(filename, ext, quality, "unavailable")
        return result

    started = time.time()
    parsed = None
    try:
        for _ in range(_max_attempts()):
            bump_gemini_calls(result, 1)
            parsed = _call_gemini(file_bytes, ext, document_parts)
            if parsed and parsed.get("line_items"):
                break
    except Exception as exc:
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK status=failed reason=unavailable",
            filename,
        )
        logger.warning("Gemini extraction fallback unavailable: %s", exc)
        _stamp(result, quality, "unavailable")
        if force_veto:
            bag = result.setdefault("totals", {}).setdefault("extra", {})
            if isinstance(bag, dict):
                bag["identity_veto_unresolved"] = True
        if _result_is_weak(result, quality):
            return _controlled_failure(filename, ext, quality, "unavailable")
        return result

    if not parsed or not parsed.get("line_items"):
        if force_veto:
            bag = result.setdefault("totals", {}).setdefault("extra", {})
            if isinstance(bag, dict):
                bag["identity_veto_unresolved"] = True
        if _result_is_weak(result, quality):
            return _controlled_failure(filename, ext, quality, "validation_failed")
        _stamp(result, quality, "validation_failed")
        return result

    gemini_result = _finish_gemini_result(parsed, filename, ext)
    # Preserve call counter on the Gemini candidate.
    gemini_extra = gemini_result.setdefault("totals", {}).setdefault("extra", {})
    if isinstance(gemini_extra, dict):
        gemini_extra["gemini_calls"] = get_gemini_calls(result)
        if result.get("totals", {}).get("extra", {}).get("request_id"):
            gemini_extra.setdefault(
                "request_id",
                result["totals"]["extra"]["request_id"],
            )

    gemini_meta = dict(meta)
    gemini_quality = evaluate_extraction_quality(gemini_result, gemini_meta)
    gemini_items = gemini_result.get("line_items") or []
    shifted = 0
    for item in gemini_items:
        if not isinstance(item, dict):
            continue
        if (
            float(item.get("closing_qty") or 0) > 0
            and float(item.get("opening_qty") or 0) == 0
            and float(item.get("sales_qty") or 0) == 0
        ):
            shifted += 1
    gemini_ok = bool(gemini_items) and not (
        set(gemini_quality.get("reasons") or [])
        & {
            "empty_line_items",
            "high_ocr_noise",
            "header_as_product_rows",
            "missing_product_names",
            "stock_identity_failure",
        }
    )
    if shifted >= max(5, len(gemini_items) // 4):
        gemini_ok = False
    if gemini_ok and _pack_rate_prev_sale_shift_suspected(gemini_result):
        gemini_ok = False
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK rejected "
            "reason=pack_rate_prev_sale_shift rows=%s",
            filename,
            len(gemini_items),
        )

    def _nonzero_qty_rows(payload: Dict[str, Any]) -> int:
        count = 0
        for item in payload.get("line_items") or []:
            if not isinstance(item, dict):
                continue
            if any(
                abs(float(item.get(key) or 0)) > 0.001
                for key in (
                    "opening_qty",
                    "receipts_qty",
                    "sales_qty",
                    "closing_qty",
                )
            ):
                count += 1
        return count

    # All-zero Gemini "balances" identity but wipes a good native sheet read.
    native_nz = _nonzero_qty_rows(result)
    gemini_nz = _nonzero_qty_rows(gemini_result)
    if gemini_ok and gemini_nz == 0 and native_nz >= 3:
        gemini_ok = False
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK rejected "
            "reason=all_zero_vs_native_nonzero native_nz=%s gemini_nz=%s",
            filename,
            native_nz,
            gemini_nz,
        )
    native_n = len(result.get("line_items") or [])
    gemini_n = len(gemini_items)
    if gemini_ok and native_n >= 10 and gemini_n < native_n * 0.7:
        gemini_ok = False
        logger.info(
            "[SalesStatement] file=%s GEMINI_FALLBACK rejected "
            "reason=fewer_products_than_native native_n=%s gemini_n=%s",
            filename,
            native_n,
            gemini_n,
        )

    # Phase 1: keep whichever reading balances better under the classifier.
    if force_veto or veto_on:
        ocr_ratio = float(
            (classify_result(result) or {}).get("valid_ratio")
            or veto_info.get("valid_ratio")
            or 0.0
        )
        gemini_ratio = float(
            (classify_result(gemini_result) or {}).get("valid_ratio") or 0.0
        )
        rid = _current_request_id(result)
        coverage = _gemini_row_coverage(result, gemini_result)
        if coverage < 0.90:
            # Dense qty-only ORIC Vision beats a short OCR seed even when OCR
            # product-name keys do not fuzzy-match (ZOFLET vs KOFLET).
            _layout0 = str(
                ((result.get("totals") or {}).get("extra") or {}).get("layout") or ""
            )
            if (
                gemini_n >= max(28, int(native_n * 1.35))
                and gemini_items
                and (
                    _layout0 == "opening_receipt_issue_closing_qty"
                    or str(
                        ((gemini_result.get("totals") or {}).get("extra") or {}).get(
                            "layout"
                        )
                        or ""
                    )
                    == "opening_receipt_issue_closing_qty"
                )
                and not _pack_rate_prev_sale_shift_suspected(gemini_result)
            ):
                _stamp(gemini_result, gemini_quality, "success")
                gextra = gemini_result.setdefault("totals", {}).setdefault("extra", {})
                if isinstance(gextra, dict):
                    gextra["stock_image_vision_decided"] = True
                    gextra["final_selected_extraction"] = "gemini"
                    gextra["gemini_fallback"] = "picked_gemini_dense_oric_over_ocr"
                logger.info(
                    "VETO_RESULT_PICK request_id=%s picked=gemini "
                    "reason=DENSE_ORIC_OVER_LOW_COVERAGE coverage=%s "
                    "ocr_n=%s gemini_n=%s",
                    rid,
                    round(coverage, 4),
                    native_n,
                    gemini_n,
                )
                return gemini_result
            _attach_gemini_as_candidates(result, gemini_result)
            bag = result.setdefault("totals", {}).setdefault("extra", {})
            _src0 = str((bag or {}).get("total_row_source") or "") if isinstance(bag, dict) else ""
            _meth0 = str((bag or {}).get("extraction_method") or "") if isinstance(bag, dict) else ""
            # Marg ORIC main_stock / Vision reads are not "OCR kept" — stamp clearly
            # so gemini_extraction_fallback candidates do not look contradictory.
            if (
                _layout0
                in {
                    "opening_receive_issue_closing",
                    "opening_receipt_issue_closing_qty",
                }
                or _src0.startswith("main_stock_printed")
                or _src0.startswith("main_stock_vision")
                or "main_stock" in _meth0
            ):
                _stamp(
                    result,
                    quality,
                    "kept_main_stock_oric_gemini_candidates_only",
                )
                pick_reason = "MAIN_STOCK_ORIC_GEMINI_CANDIDATES_ONLY"
            else:
                _stamp(result, quality, "kept_ocr_low_row_coverage")
                pick_reason = "LOW_ROW_COVERAGE"
            if isinstance(bag, dict) and force_veto:
                bag["identity_veto_unresolved"] = True
            logger.info(
                "VETO_RESULT_PICK request_id=%s picked=kept reason=%s "
                "coverage=%s ocr_ratio=%s gemini_ratio=%s",
                rid,
                pick_reason,
                round(coverage, 4),
                ocr_ratio,
                gemini_ratio,
            )
            return result
        if (
            gemini_ratio >= ocr_ratio
            and gemini_items
            and not _pack_rate_prev_sale_shift_suspected(gemini_result)
        ):
            _stamp(gemini_result, gemini_quality, "success")
            logger.info(
                "VETO_RESULT_PICK request_id=%s picked=gemini ocr_ratio=%s "
                "gemini_ratio=%s coverage=%s",
                rid,
                ocr_ratio,
                gemini_ratio,
                round(coverage, 4),
            )
            logger.info(
                "[SalesStatement] file=%s decision=GEMINI_VISION_FALLBACK reason=%s "
                "pages=%s gemini_duration=%.1fs line_items=%s validation=PASS model=paid",
                filename,
                ",".join(quality.get("reasons") or []) or "IDENTITY_VETO",
                meta.get("page_count"),
                time.time() - started,
                len(gemini_items),
            )
            # Still failing after pick → flag unresolved (no more loops here).
            post = veto_decision(gemini_result, input_type) if veto_on else {"veto": False}
            if post.get("veto"):
                gextra = gemini_result.setdefault("totals", {}).setdefault("extra", {})
                if isinstance(gextra, dict):
                    gextra["identity_veto_unresolved"] = True
            return gemini_result
        if gemini_items and _pack_rate_prev_sale_shift_suspected(gemini_result):
            logger.info(
                "VETO_RESULT_PICK request_id=%s picked=ocr "
                "reason=PACK_RATE_PREV_SALE_SHIFT gemini_ratio=%s",
                rid,
                gemini_ratio,
            )

        _attach_gemini_as_candidates(result, gemini_result)
        _stamp(result, quality, "kept_ocr_better_ratio")
        bag = result.setdefault("totals", {}).setdefault("extra", {})
        if isinstance(bag, dict) and force_veto:
            bag["identity_veto_unresolved"] = True
        logger.info(
            "VETO_RESULT_PICK request_id=%s picked=ocr ocr_ratio=%s gemini_ratio=%s "
            "coverage=%s",
            rid,
            ocr_ratio,
            gemini_ratio,
            round(coverage, 4),
        )
        return result

    if not gemini_ok:
        if _result_is_weak(result, quality):
            return _controlled_failure(filename, ext, gemini_quality, "validation_failed")
        _stamp(result, quality, "validation_failed")
        return result

    _stamp(gemini_result, gemini_quality, "success")
    logger.info(
        "[SalesStatement] file=%s decision=GEMINI_VISION_FALLBACK reason=%s "
        "pages=%s gemini_duration=%.1fs line_items=%s validation=PASS model=paid",
        filename,
        ",".join(quality.get("reasons") or []) or "LOW_OCR_QUALITY",
        meta.get("page_count"),
        time.time() - started,
        len(gemini_items),
    )
    return gemini_result
