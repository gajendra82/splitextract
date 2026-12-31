"""AGM-specific statement parsers.

Each AGM module registers format-specific parsers for stockist PDF layouts
commonly seen in that region.  The main dispatcher tries each registered
parser when the standard extraction pipeline returns sparse results (< 5
items) on a text-readable PDF.

Usage from sales_statement_extractor::

    from services.agm_parsers import pdf_sparse_text_fallback
    result = pdf_sparse_text_fallback(result, file_bytes, filename)
"""

from __future__ import annotations

import io
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _sfb_num(s: str) -> float:
    return float(s.replace(",", "").strip()) if s and s.strip() else 0.0


def empty_line_item() -> Dict[str, Any]:
    return {
        "product_code": None,
        "product_name": None,
        "packing": None,
        "opening_qty": 0.0,
        "receipts_qty": 0.0,
        "sales_qty": 0.0,
        "sales_value": 0.0,
        "closing_qty": 0.0,
        "closing_value": 0.0,
        "extra": {},
    }


_SPARSE_SKIP_RE = re.compile(
    r"(?i)"
    r"(stock\s+statement|for\s+the\s+period|product\s+nam|"
    r"slno\s+product|s\.?no\s+material|page\s+\d|^grand\s+total|"
    r"opening.*closing|^={3,}|^-{3,}|^\*{2,}|MFR:|customer\s+code|"
    r"summaryf|summary\s+op|goods\s+value|^\s*$)"
)

# Header-junk patterns (items whose product_name is a header, not a product)
HEADER_JUNK_PATTERNS = re.compile(
    r"(?i)"
    r"(stock\s+statement\s+from|"
    r"stock\s+and\s+sales\s+statement|"
    r"for\s+the\s+period|"
    r"product\s+nam.*op.*bal|"
    r"slno\s+product\s+name|"
    r"s\.?no\s+material|"
    r"division\s*:|"
    r"^\*{2,}\s*stock\s+statement)"
)

# ── Registry of AGM parser classes ────────────────────────────────────────

_AGM_REGISTRY: List["BaseAGMParser"] = []


class BaseAGMParser:
    """Base class for AGM-specific statement parsers."""

    name: str = "base"
    region: str = "unknown"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        """Return a layout slug if this parser can handle the text, else None."""
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        """Parse a single data line.  Return an item dict or None."""
        return None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.name != "base":
            _AGM_REGISTRY.append(cls())


def get_all_parsers() -> List[BaseAGMParser]:
    return list(_AGM_REGISTRY)


# ── Header junk filter ────────────────────────────────────────────────────

def drop_header_junk_line_items(result: Dict[str, Any]) -> Dict[str, Any]:
    """Remove items whose product_name is a page/section header."""
    if not isinstance(result, dict):
        return result
    items = result.get("line_items") or []
    if not items:
        return result
    kept: List[Dict[str, Any]] = []
    dropped = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("product_name") or "").strip()
        if HEADER_JUNK_PATTERNS.search(name):
            dropped += 1
            continue
        kept.append(item)
    if dropped:
        logger.info("HEADER_JUNK_DROP dropped=%d kept=%d", dropped, len(kept))
        result["line_items"] = kept
    return result


# ── Main sparse-text fallback dispatcher ──────────────────────────────────

def pdf_sparse_text_fallback(
    result: Dict[str, Any], file_bytes: bytes, filename: str,
) -> Dict[str, Any]:
    """Re-parse a text PDF when the pipeline produced sparse or zero-SV items.

    Triggers when:
    - < 5 items extracted, OR
    - items exist but total sales_value is 0/None (Gemini mapped wrong columns)
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items") or []
    totals = result.get("totals") or {}
    stored_sv = totals.get("sales_value")
    item_sv_sum = sum(float(it.get("sales_value") or 0) for it in items if isinstance(it, dict))
    sparse = len(items) < 5
    zero_sv = len(items) > 0 and item_sv_sum == 0 and (stored_sv is None or float(stored_sv or 0) == 0)
    mostly_zero_sv = len(items) > 5 and item_sv_sum < 1000
    items_with_sv = sum(1 for it in items if isinstance(it, dict) and float(it.get("sales_value") or 0) > 0)
    many_zero_items = len(items) > 10 and items_with_sv < len(items) * 0.3
    if not sparse and not zero_sv and not mostly_zero_sv and not many_zero_items:
        return result

    # A reader that already filled quantity columns must keep those printed
    # cells. Qty-only statements have sales_value 0, which used to look sparse
    # and let a later layout parser shift the columns.
    qty_rows = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        if any(it.get(fld) not in (None, "") for fld in (
            "opening_qty", "receipts_qty", "purchase_qty", "sales_qty", "closing_qty",
        )):
            qty_rows += 1
    if qty_rows >= 5 and qty_rows >= len(items) * 0.6:
        logger.info(
            "PDF_SPARSE_TEXT_FALLBACK_SKIP file=%s reason=qty_columns_already_read rows=%d",
            filename, qty_rows,
        )
        return result

    try:
        import pdfplumber
    except Exception:
        return result

    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            if not pdf.pages:
                return result
            page_texts = [(p.extract_text() or "") for p in pdf.pages]
            # Detect duplicate pages (identical content except page numbers)
            def _strip_pg(t: str) -> str:
                return re.sub(r"(?i)page\s*\d+\s*/\s*\d+", "", t).strip()
            if len(page_texts) > 1 and all(
                _strip_pg(t) == _strip_pg(page_texts[0]) for t in page_texts[1:]
            ):
                all_text = page_texts[0]
            else:
                all_text = "\n".join(page_texts)
    except Exception:
        return result

    text_lines = [ln.strip() for ln in all_text.split("\n") if ln.strip()]
    if len(text_lines) < 10:
        return result

    # Find the right AGM parser
    matched_parser: Optional[BaseAGMParser] = None
    layout: Optional[str] = None
    for parser in _AGM_REGISTRY:
        layout = parser.detect_layout(text_lines)
        if layout:
            matched_parser = parser
            break

    if not matched_parser:
        return result

    # S5 maps the last three numbers as Total / Sales / Closing. A four-column
    # Opening / Primary-or-Receipt / Sale / Closing header is a different layout.
    header_blob = " ".join(text_lines[:15]).lower()
    if matched_parser.name == "s5" and "opening" in header_blob and "closing" in header_blob and (
        "primary" in header_blob or "receipt" in header_blob or "issue" in header_blob
    ) and "sale" in header_blob:
        logger.info(
            "PDF_SPARSE_TEXT_FALLBACK_SKIP file=%s reason=four_qty_columns parser=s5",
            filename,
        )
        return result

    # Full-document parsers (e.g. split-column) override line-by-line parsing
    if hasattr(matched_parser, "parse_full_document"):
        full_result = matched_parser.parse_full_document(text_lines)
        if full_result and full_result.get("line_items"):
            full_items = full_result["line_items"]
            full_sv = sum(_sfb_num(str(it.get("sales_value") or 0)) for it in full_items)
            if len(full_items) > len(items) or full_sv > item_sv_sum:
                logger.info(
                    "PDF_SPARSE_TEXT_FALLBACK file=%s parser=%s layout=%s full_doc old=%d new=%d",
                    filename, matched_parser.name, layout, len(items), len(full_items),
                )
                result["line_items"] = full_items
                result["totals"] = full_result.get("totals", result.get("totals", {}))
                return result

    new_items: List[Dict[str, Any]] = []
    current_division: Optional[str] = None
    prev_unmatched = ""

    for line in text_lines:
        if _SPARSE_SKIP_RE.search(line):
            if re.search(r"(?i)^DIVISION|^HIMALAYA-", line):
                current_division = line
            prev_unmatched = ""
            continue
        if re.match(r"^={2,}$|^-{2,}$|^\*{2,}\s", line):
            prev_unmatched = ""
            continue

        item = matched_parser.parse_line(line, prev_unmatched)
        if item is not None:
            if current_division:
                item["extra"]["division"] = current_division
            new_items.append(item)
            prev_unmatched = ""
        else:
            prev_unmatched = line.strip()

    new_sv = sum(_sfb_num(str(it.get("sales_value") or 0)) for it in new_items)
    if len(new_items) <= len(items) and new_sv <= item_sv_sum:
        return result

    logger.info(
        "PDF_SPARSE_TEXT_FALLBACK file=%s parser=%s layout=%s old=%d new=%d",
        filename, matched_parser.name, layout, len(items), len(new_items),
    )
    result["line_items"] = new_items
    totals = result.setdefault("totals", {})
    extra = totals.setdefault("extra", {})
    extra["sparse_text_fallback"] = True
    extra["sparse_text_fallback_parser"] = matched_parser.name
    extra["sparse_text_fallback_items"] = len(new_items)
    total_sv = new_sv
    # If parser has extract_footer_sv and per-item SV is 0, use footer value
    if total_sv == 0 and hasattr(matched_parser, "extract_footer_sv"):
        footer_sv = matched_parser.extract_footer_sv(text_lines)
        if footer_sv and footer_sv > 0:
            total_sv = footer_sv
            extra["footer_sv"] = True
    total_sq = sum(_sfb_num(str(it.get("sales_qty") or 0)) for it in new_items)
    total_oq = sum(_sfb_num(str(it.get("opening_qty") or 0)) for it in new_items)
    total_cq = sum(_sfb_num(str(it.get("closing_qty") or 0)) for it in new_items)
    if total_sv > 0:
        totals["sales_value"] = total_sv
    if total_sq > 0:
        totals["sales_qty"] = total_sq
    if total_oq > 0:
        totals["opening_qty"] = total_oq
    if total_cq > 0:
        totals["closing_qty"] = total_cq
    return result


def pdf_marg_footer_correction(
    result: Dict[str, Any], file_bytes: bytes, filename: str,
) -> Dict[str, Any]:
    """Correct MARG PDFs where the pipeline picked the Total column instead of Sale.

    The "Value in Rs." footer in MARG SSA PDFs has columns:
    Opening, Purchase, Repl, Others, Total, Sale, Repl, Others, Closing
    Position [5] (0-indexed) is Sale Value.

    Runs after the main extraction when method starts with 'marg_'.
    """
    if not isinstance(result, dict):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") or {}
    method = extra.get("extraction_method", "")
    if not method.startswith("marg_"):
        return result
    stored_sv = float(totals.get("sales_value") or 0)
    if stored_sv == 0:
        return result

    try:
        import pdfplumber
    except Exception:
        return result

    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            all_text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    except Exception:
        return result

    for ln in all_text.split("\n"):
        if re.search(r"(?i)value\s+in\s+rs", ln):
            nums = re.findall(r"[\d,.]+", ln)
            float_nums = [float(n.replace(",", "")) for n in nums if n.replace(",", "").replace(".", "").isdigit()]
            if len(float_nums) >= 6:
                total_col = float_nums[4]  # Total = Opening + Purchase
                sale_col = float_nums[5]   # Sale Value (correct)
                # Only correct if stored SV matches the Total column (wrong)
                # and sale column is different
                if abs(stored_sv - total_col) < 1 and abs(sale_col - total_col) > 1:
                    logger.info(
                        "MARG_FOOTER_CORRECTION file=%s old_sv=%.2f new_sv=%.2f",
                        filename, stored_sv, sale_col,
                    )
                    totals["sales_value"] = sale_col
                    extra["marg_footer_corrected"] = True
                    extra["marg_footer_original_sv"] = stored_sv
            break

    return result


def pdf_general_footer_correction(
    result: Dict[str, Any], file_bytes: bytes, filename: str,
) -> Dict[str, Any]:
    """Correct PDFs where pipeline picked wrong footer value or duplicated pages.

    Handles common footer patterns across multiple software vendors:
    - MARG "Cur Sales: X" / "Current Sales: X"
    - BlueFox "Sal.Val(PTR+Tax): X"
    - Zandra "Sales Value:: X"
    - Daxinsoft/ProfitMaker "Sale Value: X"
    - PharmAssist "Sales: X"
    - Generic "Sales Value: X"

    Also detects duplicate pages (identical text on multiple pages) and
    corrects inflated SV from double-counting.
    """
    if not isinstance(result, dict):
        return result
    totals = result.get("totals") or {}
    stored_sv = float(totals.get("sales_value") or 0)

    try:
        import pdfplumber
    except Exception:
        return result

    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            if not pdf.pages:
                return result
            page_texts = [(p.extract_text() or "") for p in pdf.pages]
    except Exception:
        return result

    def _strip_page_nums(t: str) -> str:
        return re.sub(r"(?i)page\s*\d+\s*/\s*\d+", "", t).strip()

    is_duplicate = len(page_texts) > 1 and all(
        _strip_page_nums(t) == _strip_page_nums(page_texts[0]) for t in page_texts[1:]
    )

    text_to_scan = page_texts[0] if is_duplicate else "\n".join(page_texts)

    footer_patterns = [
        (r"(?i)cur\s+sales\s*:\s*([\d,.]+)", "marg_cur_sales"),
        (r"(?i)sal\.?\s*val\s*\(ptr\+tax\)\s*:\s*([\d,.]+)", "bluefox_sal_val"),
        (r"(?i)sales?\s+value\s*:*\s+([\d,.]+)", "general_sales_value"),
        (r"(?i)sale\s+value\s*:\s*([\d,.]+)", "daxinsoft_sale_value"),
        (r"(?i)^\s*sales\s*:\s*([\d,.]+)", "pharmassist_sales"),
        (r"(?i)(?:division|end\s+of\s+report)\s+total\s+([\d,]+)", "medica_ultimate_total"),
        (r"(?i)grand\s+total\.?\s+([\d,.]+)\s+([\d,.]+)", "bluefox_grand_total"),
    ]

    footer_sv = None
    footer_source = None
    for pattern, source in footer_patterns:
        for ln in text_to_scan.split("\n"):
            m = re.search(pattern, ln)
            if m:
                if source == "bluefox_grand_total":
                    val = float(m.group(2).replace(",", ""))
                else:
                    val = float(m.group(1).replace(",", ""))
                if val > 0:
                    footer_sv = val
                    footer_source = source
                    break
        if footer_sv:
            break

    items = result.get("line_items") or []
    item_sv_sum = sum(float(it.get("sales_value") or 0) for it in items if isinstance(it, dict))

    # Keep a sales total that already agrees with the printed line values.
    # A footer pattern that grabbed a different column must not replace it.
    try:
        stored_now = float(stored_sv or 0)
    except (TypeError, ValueError):
        stored_now = 0.0
    if footer_sv and stored_now > 0:
        line_tol = max(1.0, abs(item_sv_sum) * 0.01) if item_sv_sum else 1.0
        footer_tol = max(1.0, abs(footer_sv) * 0.01)
        stored_matches_lines = item_sv_sum > 0 and abs(stored_now - item_sv_sum) <= line_tol
        footer_matches_lines = item_sv_sum > 0 and abs(item_sv_sum - footer_sv) <= footer_tol
        if stored_matches_lines or not footer_matches_lines:
            logger.info(
                "GENERAL_FOOTER_KEEP_PRINTED file=%s stored_sv=%.2f footer_sv=%.2f line_sum=%.2f source=%s",
                filename, stored_now, footer_sv, item_sv_sum, footer_source,
            )
            return result

    # Footer takes priority over re-sum; re-sum only when no footer found
    if footer_sv is None:
        if item_sv_sum > 0 and stored_sv is not None and stored_sv < item_sv_sum * 0.1:
            logger.info(
                "RESUM_CORRECTION file=%s stored_sv=%.2f item_sv_sum=%.2f",
                filename, stored_sv, item_sv_sum,
            )
            totals["sales_value"] = item_sv_sum
            extra = totals.setdefault("extra", {})
            extra["resum_corrected"] = True
            extra["resum_original_sv"] = stored_sv
        return result

    should_correct = False
    reason = ""

    if stored_sv == 0 or stored_sv is None:
        should_correct = True
        reason = "sv_was_zero"
    elif is_duplicate and stored_sv > footer_sv * 1.5:
        should_correct = True
        reason = "duplicate_pages_inflated"
    elif abs(stored_sv - footer_sv) / max(footer_sv, 1) > 0.3:
        if item_sv_sum > 0 and abs(item_sv_sum - footer_sv) / max(footer_sv, 1) < 0.1:
            should_correct = True
            reason = "item_sum_matches_footer"
        elif stored_sv < footer_sv * 0.1:
            should_correct = True
            reason = "sv_much_lower_than_footer"
        elif stored_sv > footer_sv * 3:
            should_correct = True
            reason = "sv_much_higher_than_footer"
        elif footer_sv > stored_sv * 1.3 and footer_source != "total_row":
            should_correct = True
            reason = "footer_significantly_higher"

    if should_correct:
        logger.info(
            "GENERAL_FOOTER_CORRECTION file=%s old_sv=%.2f new_sv=%.2f source=%s reason=%s dup=%s",
            filename, stored_sv, footer_sv, footer_source, reason, is_duplicate,
        )
        totals["sales_value"] = footer_sv
        extra = totals.setdefault("extra", {})
        extra["general_footer_corrected"] = True
        extra["general_footer_source"] = footer_source
        extra["general_footer_reason"] = reason
        if is_duplicate:
            extra["duplicate_pages_detected"] = True
        if stored_sv > 0:
            extra["general_footer_original_sv"] = stored_sv

    return result


# ---------------------------------------------------------------------------
# XLSX candidate application — apply derived sales values from ZL candidates
# ---------------------------------------------------------------------------

_CALCULATED_SALES_SOURCES = frozenset({
    "zl_opening_primary_missing_sales",  # opening + primary - closing (x MRP)
    "opbal_missing_issue",               # opening + receipt - closing
    "zl_opening_bal_mrp_gap",            # (opening - closing) x MRP
})


def xlsx_apply_sales_candidates(result: Dict[str, Any]) -> Dict[str, Any]:
    """For XLSX statements where totals.sales_value is 0/None but items have
    derived-sales candidates (zl_opening_primary_missing_sales, opbal_missing_issue),
    apply those candidates and set totals.sales_value.
    """
    totals = result.get("totals") or {}
    extra = totals.get("extra", {})
    source_format = result.get("source_format", "")
    if source_format != "xlsx":
        return result

    stored_sv = float(totals.get("sales_value") or 0)
    if stored_sv > 0:
        return result

    items = result.get("line_items") or []
    if not items:
        return result

    candidate_sources = (
        "zl_opening_primary_missing_sales",
        "opbal_missing_issue",
        "zl_opening_bal_mrp_gap",
    )
    # 200 merge 2026-12-22 (user decision): a printed sales column wins; a sale
    # calculated from opening/receipts/closing is left empty for Laravel to
    # derive, so it is not calculated in two places. All three sources above are
    # identity/MRP calculations, so none is applied as a sales figure.
    candidate_sources = tuple(s for s in candidate_sources if s not in _CALCULATED_SALES_SOURCES)
    if not candidate_sources:
        return result

    applied = 0
    total_derived_sv = 0.0
    for item in items:
        if not isinstance(item, dict):
            continue
        item_extra = item.get("extra") or {}
        candidates = item_extra.get("candidates") or []
        best = None
        for c in candidates:
            src = c.get("source", "")
            fields = c.get("fields") or {}
            if src in candidate_sources and "sales_value" in fields:
                sv = float(fields["sales_value"] or 0)
                if sv > 0:
                    best = c
                    break
            if src in candidate_sources and "sales_qty" in fields:
                sq = float(fields.get("sales_qty") or 0)
                rate = float(item_extra.get("secondary_rate") or item_extra.get("unit_rate") or 0)
                if sq > 0 and rate > 0:
                    best = {"source": src, "fields": {"sales_qty": sq, "sales_value": round(sq * rate, 2)}}
                    break

        if best:
            fields = best["fields"]
            if "sales_qty" in fields and float(fields["sales_qty"] or 0) > 0:
                item["sales_qty"] = float(fields["sales_qty"])
            if "sales_value" in fields and float(fields["sales_value"] or 0) > 0:
                item["sales_value"] = float(fields["sales_value"])
                total_derived_sv += float(fields["sales_value"])
                applied += 1

    if total_derived_sv > 0:
        totals["sales_value"] = round(total_derived_sv, 2)
        extra["xlsx_candidate_applied"] = True
        extra["xlsx_candidate_count"] = applied
        extra["xlsx_candidate_sv"] = round(total_derived_sv, 2)
        logger.info(
            "XLSX_CANDIDATE_APPLY applied=%d total_sv=%.2f",
            applied, total_derived_sv,
        )

    return result


# Import AGM modules so they register themselves.
# Order matters: vijay_dixit first (murli_stock is more specific than mumbai),
# then kangon_tandular/saras, vikram_aditya, sourav_mukherjee.
from services.agm_parsers import vijay_dixit, kangon_tandular, vikram_aditya, sourav_mukherjee, mohammed_sayeeduddin, amit_ashok_tyagi  # noqa: E402, F401
