"""Reject a stock-statement result that belongs to a different stockist.

The check uses the words printed on this file. It does not pick a parser from
a stockist name, a filename code, or a previous file. A Himalaya catalogue
overlap is not enough: ASHVAGANDHA on both pages still fails when the
letterhead is a different firm.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_STOP = frozenset(
    {
        "MEDICAL",
        "STORE",
        "STORES",
        "DISTRIBUTORS",
        "DISTRIBUTOR",
        "AGENCY",
        "AGENCIES",
        "PHARMA",
        "PHARMACEUTICAL",
        "PHARMACEUTICALS",
        "ENTERPRISES",
        "TRADERS",
        "PRIVATE",
        "LIMITED",
        "COMPANY",
        "HIMALAYA",
        "HERBS",
        "WELLNESS",
        "DRUG",
        "INDIA",
        "THE",
        "AND",
        "PVT",
        "LTD",
        "INC",
        "LLP",
        "ANALYSIS",
        "STOCK",
        "SALES",
        "OPENING",
        "RECEIPT",
        "ISSUE",
        "CLOSING",
        "ITEM",
        "DESCRIPTION",
    }
)


def stockist_grounding_enabled() -> bool:
    """STOCK_RESULT_STOCKIST_GROUNDING — drop a result whose firm is not on the page.

    Default ON. Set to false to keep the previous accept-any-stockist behaviour.
    """
    raw = os.getenv("STOCK_RESULT_STOCKIST_GROUNDING", "true")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _words(text: str) -> List[str]:
    return [w.upper() for w in re.findall(r"[A-Za-z]{4,}", text or "")]


def _distinctive(text: str) -> List[str]:
    out: List[str] = []
    seen = set()
    for word in _words(text):
        if word in _STOP or len(word) < 5 or word in seen:
            continue
        seen.add(word)
        out.append(word)
    return out


def _on_page(token: str, page_words: List[str]) -> bool:
    if token in page_words:
        return True
    for word in page_words:
        if abs(len(word) - len(token)) > 2:
            continue
        if difflib.SequenceMatcher(None, token, word).ratio() >= 0.84:
            return True
    return False


def _firm_line(page_text: str) -> str:
    for line in (page_text or "").splitlines():
        if re.search(r"\b(STORE|DISTRIBUTORS?|AGENCY|PHARMA)\b", line, re.I):
            return line
    return ""


def grounding_decision(
    result: Dict[str, Any], page_text: str
) -> Tuple[bool, str]:
    """True when this result may be returned for this page.

    Shared catalogue words such as HIMALAYA do not count. A result is foreign
    when its firm is not printed here and the page letterhead names somewhere
    else. If OCR missed the proper name but the page still says MEDICAL STORE
    and the result does too, the result stays.
    """
    if not re.search(
        r"\b(OPENING|RECEIPT|ISSUE|CLOSING|STOCK|SALES)\b",
        page_text or "",
        re.I,
    ):
        return True, "page_unreadable"
    page_words = _words(page_text)
    stockist = str((result or {}).get("stockist_name") or "")
    address = str((result or {}).get("stockist_address") or "")
    result_tokens = _distinctive(f"{stockist} {address}")
    if result_tokens and any(_on_page(tok, page_words) for tok in result_tokens):
        return True, "stockist_on_page"
    firm = _firm_line(page_text)
    firm_tokens = _distinctive(firm)
    result_blob = f"{stockist} {address}".upper()
    if firm_tokens and any(tok in result_blob for tok in firm_tokens):
        return True, "letterhead_on_result"
    page_has_store = bool(re.search(r"\bMEDICAL\s+STORE\b", page_text or "", re.I))
    result_has_store = bool(re.search(r"\bMEDICAL\s+STORE\b", stockist, re.I))
    if page_has_store and result_has_store and not firm_tokens:
        return True, "shared_store_line"
    if result_tokens and (firm_tokens or _distinctive(page_text[:500])):
        return False, "stockist_not_on_page"
    return True, "no_conflict"


def _clear_unprinted_money(result: Dict[str, Any], page_text: str) -> Dict[str, Any]:
    """Qty-only OPENING/RECEIPT/ISSUE/CLOSING has no sales or closing amount."""
    from services.sales_statement_extractor import _is_ssa_oric_qty_only_text

    if not _is_ssa_oric_qty_only_text(page_text or ""):
        return result
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        item["sales_value"] = None
        item["closing_value"] = None
        extra = item.setdefault("extra", {})
        if isinstance(extra, dict):
            fs = extra.setdefault("field_source", {})
            if isinstance(fs, dict):
                fs["sales_value"] = "missing"
                fs["closing_value"] = "missing"
    totals = result.setdefault("totals", {})
    if isinstance(totals, dict):
        bag = totals.setdefault("extra", {})
        if isinstance(bag, dict):
            bag["qty_only"] = True
            bag["no_sales_value"] = True
            # ISSUE/CLOSING footers are the printed sales/closing totals.
            try:
                issue_total = float(totals.get("sales_qty"))
            except (TypeError, ValueError):
                issue_total = None
            try:
                closing_total = float(totals.get("closing_qty"))
            except (TypeError, ValueError):
                closing_total = None
            if (
                issue_total is not None
                and abs(issue_total) > 0.001
                and bag.get("line_sales_value_sum") in (None, "", 0, 0.0)
            ):
                bag["line_sales_value_sum"] = float(issue_total)
                bag["line_sales_value_sum_source"] = "printed_issue_total"
            if (
                closing_total is not None
                and abs(closing_total) > 0.001
                and bag.get("line_closing_value_sum") in (None, "", 0, 0.0)
            ):
                bag["line_closing_value_sum"] = float(closing_total)
                bag["line_closing_value_sum_source"] = "printed_closing_total"
            bag["stockist_grounding_money"] = "cleared_qty_only"
        totals["sales_value"] = None
        totals["closing_value"] = None
    logger.info(
        "STOCKIST_GROUNDING money=cleared reason=qty_only_no_value_column rows=%s "
        "line_sales_value_sum=%s line_closing_value_sum=%s",
        len(result.get("line_items") or []),
        ((result.get("totals") or {}).get("extra") or {}).get("line_sales_value_sum"),
        ((result.get("totals") or {}).get("extra") or {}).get("line_closing_value_sum"),
    )
    return result


def _page_text(file_bytes: bytes) -> str:
    from services.sales_statement_extractor import _ocr_image_to_text

    try:
        return _ocr_image_to_text(file_bytes, psm=6, enhance=True) or ""
    except Exception as exc:
        logger.info(
            "STOCKIST_GROUNDING ocr_skipped error=%s",
            type(exc).__name__,
        )
        return ""


def apply_stockist_grounding(
    result: Dict[str, Any],
    file_bytes: bytes,
    filename: str,
    ext: str,
) -> Dict[str, Any]:
    """Keep the result only when its stockist is printed on this file.

    When it is not, re-read this file. A qty-only grid is parsed from the
    page text. The other stockist's rows are not returned.
    """
    if not stockist_grounding_enabled():
        return result
    if not isinstance(result, dict):
        return result
    if (ext or "").lower() not in {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".gif",
    }:
        return result
    page_text = _page_text(file_bytes)
    ok, reason = grounding_decision(result, page_text)
    if ok:
        logger.info(
            "STOCKIST_GROUNDING file=%s decision=keep reason=%s stockist=%r",
            filename,
            reason,
            result.get("stockist_name"),
        )
        try:
            from services.sales_statement_extractor import (
                _enrich_stock_statement_header_from_ocr,
                _stamp_oric_letterhead,
            )

            if not result.get("report_title") or not result.get("company_name"):
                _enrich_stock_statement_header_from_ocr(result, page_text)
            if not result.get("report_title") or not result.get("company_name"):
                _stamp_oric_letterhead(result, page_text)
        except Exception:
            pass
        return _clear_unprinted_money(result, page_text)

    logger.info(
        "STOCKIST_GROUNDING file=%s decision=reject reason=%s stockist=%r",
        filename,
        reason,
        result.get("stockist_name"),
    )
    replacement: Optional[Dict[str, Any]] = None
    try:
        from services.sales_statement_extractor import (
            _extract_ssa_oric_qty_only_photo,
        )

        replacement = _extract_ssa_oric_qty_only_photo(
            file_bytes, filename, ext, ocr_hint=page_text
        )
    except Exception as exc:
        logger.info(
            "STOCKIST_GROUNDING file=%s reread_failed error=%s",
            filename,
            type(exc).__name__,
        )
        replacement = None
    if replacement and replacement.get("line_items"):
        repl_ok, repl_reason = grounding_decision(replacement, page_text)
        if repl_ok:
            bag = replacement.setdefault("totals", {}).setdefault("extra", {})
            if isinstance(bag, dict):
                bag["stockist_grounding"] = "replaced"
                bag["stockist_grounding_reason"] = reason
                bag["rejected_stockist_name"] = result.get("stockist_name")
            logger.info(
                "STOCKIST_GROUNDING file=%s decision=replaced reason=%s "
                "new_stockist=%r rows=%s repl_reason=%s",
                filename,
                reason,
                replacement.get("stockist_name"),
                len(replacement.get("line_items") or []),
                repl_reason,
            )
            return _clear_unprinted_money(replacement, page_text)
        logger.info(
            "STOCKIST_GROUNDING file=%s reread_not_grounded reason=%s stockist=%r",
            filename,
            repl_reason,
            replacement.get("stockist_name"),
        )

    # Do not ship the other firm's rows.
    kept = dict(result)
    kept["line_items"] = []
    kept["stockist_name"] = None
    kept["company_name"] = None
    totals = dict(kept.get("totals") or {})
    bag = dict(totals.get("extra") or {})
    bag["stockist_grounding"] = "rejected"
    bag["stockist_grounding_reason"] = reason
    bag["rejected_stockist_name"] = result.get("stockist_name")
    totals["extra"] = bag
    for key in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "opening_value",
        "receipts_value",
        "sales_value",
        "closing_value",
    ):
        totals[key] = None
    kept["totals"] = totals
    logger.info(
        "STOCKIST_GROUNDING file=%s decision=dropped_foreign_rows reason=%s",
        filename,
        reason,
    )
    return kept
