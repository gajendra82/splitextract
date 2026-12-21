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
    if not sparse and not zero_sv:
        return result

    try:
        import pdfplumber
    except Exception:
        return result

    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            if not pdf.pages:
                return result
            all_text = "\n".join((p.extract_text() or "") for p in pdf.pages)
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


# Import AGM modules so they register themselves.
# Order matters: more specific layouts (kangon_tandular/saras) before general (sourav_mukherjee/sitaram).
from services.agm_parsers import kangon_tandular, vikram_aditya, sourav_mukherjee  # noqa: E402, F401
