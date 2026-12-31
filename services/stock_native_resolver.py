"""Phase 3b: STOCK_NATIVE_RESOLVER orchestration (off | shadow | on).

Native lanes never call Gemini. Flag default OFF → byte-identical to today.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CANON_TO_ITEM = {
    "product_name": ("product_name", False),
    "product_code": ("product_code", False),
    "pack": ("packing", False),
    "batch": ("batch", True),
    "opening_qty": ("opening_qty", False),
    "opening_value": ("opening_value", False),
    "purchase_qty": ("receipts_qty", False),
    # Top-level like opening_value/sales_value/closing_value; also mirrored
    # into extra.receipts_value for consumers that read money from extra.
    "purchase_value": ("receipts_value", False),
    "sales_qty": ("sales_qty", False),
    "sales_value": ("sales_value", False),
    "closing_qty": ("closing_qty", False),
    "closing_value": ("closing_value", False),
    "sales_return_qty": ("sale_return", True),
    "purchase_return_qty": ("purchase_return", True),
    "expiry_damage_qty": ("exp_damage", True),
    "other_outward_qty": ("others_qty", True),
    "lms": ("lms", True),
    "free_in_qty": ("free_in_qty", True),
    "free_out_qty": ("free_out_qty", True),
    "total_qty": ("total_stock", True),
    "order_qty": ("order_qty", True),
    "rate": ("unit_rate", True),
}


def stock_native_resolver_mode() -> str:
    raw = os.getenv("STOCK_NATIVE_RESOLVER", "off").strip().lower()
    if raw in {"shadow", "on", "off", "false", "0", ""}:
        if raw in {"false", "0", ""}:
            return "off"
        return raw if raw in {"shadow", "on", "off"} else "off"
    return "off"


def native_resolver_active() -> bool:
    return stock_native_resolver_mode() in {"shadow", "on"}


def _norm_name(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _is_total_row_name(name: Any) -> bool:
    key = _norm_name(name).lower()
    if not key:
        return True
    if "totalvalue" in key or key.startswith("grandtotal"):
        return True
    if key.startswith("grouptotal"):
        return True
    return key in {
        "total",
        "totals",
        "grandtotal",
        "grandtotals",
        "grouptotal",
        "grouptotals",
        "subtotal",
        "subtotals",
        "pagetotal",
        "pagetotals",
        "gtotal",
        "gtotals",
    } or (key.startswith("total") and len(key) <= 12)


_SHEET_TOTAL_NAME = re.compile(
    r"(?:^|\b)(?:grand\s+|sub\s+|division\s+|company\s+|page\s+|group\s+)?"
    r"total\s+value\b"
    r"|^\s*(?:amount|qty|quantity)\s+(?:grand\s+)?total\b"
    r"|^\s*(?:division|company|group|firm)\s+totals?"
    r"(?:\s*(?:amt|amount|value))?\b"
    r"|^\s*grand\s+totals?(?:\s*(?:amt|amount|value))?\b"
    r"|^\s*group\s*totals?\b"
    r"|total\s+for\b"
    r"|^\s*total\s*count\b"
    r"|^\s*total\s*:-"
    r"|^\s*value\s+in\s+rs\.?\s*$"
    r"|^\s*(?:total\s+)?quantity\s*$"
    r"|^\s*amt\s*=>?\s*$"
    r"|^\s*amount\s*$",
    re.I,
)


_SECTION_PACK_WORD = re.compile(
    r"(?i)\b(?:tabs?|syp|syup|syrup|ml|mg|gm|grm|caps?|gel|oint|cream|drops?|"
    r"inj|balm|soap|lozenges?)\b"
)
# Pack units glued to digits (120TAB / 100ml) — \b does not split digit→letter.
_SECTION_PACK_GLUED = re.compile(
    r"(?i)\d\s*(?:tabs?|syp|syup|syrup|ml|mg|gm|grm|caps?|gel|oint|cream|"
    r"drops?|inj|balm|soap|lozenges?)\b"
    r"|\d+(?:tabs?|ml|mg|gm|caps?)\b"
)
def _is_section_banner_item(item: Dict[str, Any]) -> bool:
    """Group label with no printed opening, issue, or closing quantity.

    Receipts of 0 do not make the row a product. A name that still carries a
    pack word (TAB, ML, SYP) — or a Packing-column size — is left alone.
    Zero-movement SKUs must not be dropped when Particular/Packing print a
    product with blank Op/Pur/Sl/Cl cells.
    """
    if not isinstance(item, dict):
        return False
    if item.get("opening_qty") not in (None, ""):
        return False
    if item.get("sales_qty") not in (None, ""):
        return False
    if item.get("closing_qty") not in (None, ""):
        return False
    if item.get("receipts_qty") not in (None, "", 0, 0.0):
        return False
    pack_raw = str(item.get("packing") or "").strip()
    if pack_raw and pack_raw not in {"0", "0.0", "0.00", "-", "--"}:
        return False
    name = str(item.get("product_name") or "")
    if _SECTION_PACK_WORD.search(name) or _SECTION_PACK_GLUED.search(name):
        return False
    # "N COMPANY M Prod." footer chrome is never a product.
    if re.search(r"(?i)\b\d+\s+company\b.*\bprod\.?\b", name):
        return True
    # Multi-word Particular titles are zero-movement SKUs, not group banners.
    if len(re.findall(r"[A-Za-z0-9]+", name)) >= 3:
        return False
    return bool(re.search(r"[A-Za-z]", name))
def _brand_section_pending_skip_enabled() -> bool:
    """STOCK_PDF_WORDS_SKIP_BRAND_SECTION_PENDING — HIMALAYA ZENITH above SKUs.

    Op.Qnt/Pur/Sl/Cl STOCK REPORT prints a brand/division line with no numbers
    above the first product. Treating that line as a wrapped product title
    prepended it to the next SKU, then ``^himalaya`` dropped the whole row.
    Default ON. Kill switch STOCK_PDF_WORDS_SKIP_BRAND_SECTION_PENDING=false.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_SKIP_BRAND_SECTION_PENDING", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_BRAND_SECTION_PREFIX_RE = re.compile(r"(?i)^hima(?:laya|lya)\b")


def _is_brand_section_pending_name(frag: Any) -> bool:
    """Manufacturer / division banner — not a wrapped SKU title fragment."""
    s = re.sub(r"\s+", " ", str(frag or "")).strip()
    if not s or re.search(r"\d", s) or _SECTION_PACK_WORD.search(s):
        return False
    words = s.split()
    if not (2 <= len(words) <= 4):
        return False
    # HIMALAYA ZENITH / printed misspelling HIMALYA ZANDRA|DRUG|ZINDEL.
    return bool(_BRAND_SECTION_PREFIX_RE.match(s))


def _parse_company_stock_statement_labeled_footer(text: str) -> Dict[str, float]:
    """Stock Statement for Company: Total Amount / Stock Value:Rs. / Stock Qt.

    Opening | Purchase | Sale Return | Total Receipt | Sale | Purchase Return,
    with closing on Stock Value:Rs and Stock Qt. Printed numbers only.
    """
    found: Dict[str, float] = {}
    blob = str(text or "")
    if not blob.strip():
        return found

    def _num(raw: str) -> Optional[float]:
        try:
            return float(str(raw).replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    amount_m = re.search(
        r"(?i)Total\s+Amount\s*:?\s*"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)",
        blob,
    )
    if amount_m:
        amount_map = (
            ("opening_value", amount_m.group(1)),
            ("purchase_value", amount_m.group(2)),
            ("sale_return_value", amount_m.group(3)),
            ("receipts_value", amount_m.group(4)),
            ("sales_value", amount_m.group(5)),
            ("purchase_return_value", amount_m.group(6)),
        )
        for key, raw in amount_map:
            parsed = _num(raw)
            if parsed is not None:
                found[key] = parsed
    qty_total_m = re.search(
        r"(?i)Total\s+Quantity\s*:?\s*"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)\s+"
        r"([0-9,]+(?:\.\d+)?)",
        blob,
    )
    if qty_total_m:
        qty_map = (
            ("opening_qty", qty_total_m.group(1)),
            ("purchase_qty", qty_total_m.group(2)),
            ("sale_return_qty", qty_total_m.group(3)),
            ("receipts_qty", qty_total_m.group(4)),
            ("sales_qty", qty_total_m.group(5)),
            ("purchase_return_qty", qty_total_m.group(6)),
        )
        for key, raw in qty_map:
            parsed = _num(raw)
            if parsed is not None:
                found[key] = parsed
    value_m = re.search(
        r"(?i)Stock\s*Value\s*:?\s*Rs\.?\s*:?\s*([0-9,]+\.\d{2})",
        blob,
    )
    if value_m:
        parsed = _num(value_m.group(1))
        if parsed is not None:
            found["closing_value"] = parsed
    qt_m = re.search(
        r"(?i)Stock\s*Qt\.?\s*:?\s*([0-9,]+\.?\d*)",
        blob,
    )
    if qt_m:
        parsed = _num(qt_m.group(1))
        if parsed is not None:
            found["closing_qty"] = parsed
    return found


def _fill_company_stock_statement_totals(
    result: Dict[str, Any], text: str
) -> bool:
    """Copy company-stock footer numbers onto empty statement totals only.

    Does not replace a total that is already present, and does not write
    footer quantities onto product rows.
    """
    found = _parse_company_stock_statement_labeled_footer(text)
    if not found or not isinstance(result, dict):
        return False
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return False
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    filled: List[str] = []
    for key, val in found.items():
        if val is None:
            continue
        if totals.get(key) in (None, ""):
            totals[key] = val
            filled.append(key)
        if extra.get(key) in (None, ""):
            extra[key] = val
    if not filled:
        return False
    extra["company_stock_statement_footer"] = True
    logger.info(
        "STOCK_PDF_WORDS_COMPANY_STMT_FOOTER filled=%s sales_value=%s "
        "closing_value=%s",
        ",".join(filled),
        totals.get("sales_value"),
        totals.get("closing_value"),
    )
    return True


def _parse_stock_report_arrow_footer(text: str) -> Dict[str, float]:
    """Parse printed ``Value-> OB`` / ``Qnt-> OB`` STOCK REPORT footers.

    Source-of-truth amounts from the page — never derived from line sums.
    """
    found: Dict[str, float] = {}
    blob = str(text or "")
    if not blob.strip():
        return found

    def _num(raw: str) -> Optional[float]:
        try:
            return float(str(raw).replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    value_m = re.search(
        r"(?i)Value\s*->\s*OB\s*:?\s*([0-9,]+\.\d+)\s+"
        r"Purchase\s*:?\s*([0-9,]+\.\d+)\s+"
        r"Sale\s*:?\s*([0-9,]+\.\d+)\s+"
        r"Closing\s*:?\s*([0-9,]+\.\d+)",
        blob,
    )
    if value_m:
        mapping = (
            ("opening_value", value_m.group(1)),
            ("purchase_value", value_m.group(2)),
            ("receipts_value", value_m.group(2)),
            ("sales_value", value_m.group(3)),
            ("closing_value", value_m.group(4)),
        )
        for key, raw in mapping:
            parsed = _num(raw)
            if parsed is not None:
                found[key] = parsed
    qty_m = re.search(
        r"(?i)Qnt\s*->\s*OB\s*:?\s*([0-9,]+\.?\d*)\s+"
        r"Pur\s*:?\s*([0-9,]+\.?\d*)\s+"
        r"Sale\s*:?\s*([0-9,]+\.?\d*)\s+"
        r"Closing\s*:?\s*([0-9,]+\.?\d*)",
        blob,
    )
    if qty_m:
        mapping_q = (
            ("opening_qty", qty_m.group(1)),
            ("receipts_qty", qty_m.group(2)),
            ("purchase_qty", qty_m.group(2)),
            ("sales_qty", qty_m.group(3)),
            ("closing_qty", qty_m.group(4)),
        )
        for key, raw in mapping_q:
            parsed = _num(raw)
            if parsed is not None:
                found[key] = parsed
    prod_m = re.search(
        r"(?i)(\d+)\s+COMPANY\s+(\d+)\s+Prod\.?",
        blob,
    )
    if prod_m:
        found["company_count"] = float(prod_m.group(1))
        found["product_count"] = float(prod_m.group(2))
    return found


def _parse_company_section_summaries(text: str) -> List[Dict[str, Any]]:
    """Extract per-company printed ``COMPANY Total :`` rows with section names.

    Each summary preserves the printed Op/Pur/Sl/Cl qty+value octets exactly.
    """
    summaries: List[Dict[str, Any]] = []
    if not (text or "").strip():
        return summaries
    current: Optional[str] = None
    total_re = re.compile(
        r"(?i)^COMPANY\s+Total\s*:?\s*"
        r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+"
        r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+"
        r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+"
        r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*$"
    )
    for raw in str(text).splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        if _is_brand_section_pending_name(line):
            current = line
            continue
        # Continuation-page brand without being pending-shaped still allowed.
        if (
            _BRAND_SECTION_PREFIX_RE.match(line)
            and not re.search(r"\d", line)
            and "total" not in line.lower()
            and 2 <= len(line.split()) <= 4
        ):
            current = line
            continue
        m = total_re.match(line)
        if not m:
            continue

        def _f(g: str) -> float:
            return float(g)

        summaries.append(
            {
                "company_name": current,
                "opening_qty": _f(m.group(1)),
                "opening_value": _f(m.group(2)),
                "receipts_qty": _f(m.group(3)),
                "purchase_qty": _f(m.group(3)),
                "purchase_value": _f(m.group(4)),
                "receipts_value": _f(m.group(4)),
                "sales_qty": _f(m.group(5)),
                "sales_value": _f(m.group(6)),
                "closing_qty": _f(m.group(7)),
                "closing_value": _f(m.group(8)),
                "source": "printed_company_total",
            }
        )
    return summaries


def _apply_company_names_from_sections(
    items: List[Dict[str, Any]], text: str
) -> None:
    """Stamp ``company_name`` on products from printed brand section order."""
    if not items or not (text or "").strip():
        return
    sections: List[Tuple[str, List[str]]] = []
    current: Optional[str] = None
    names_in_section: List[str] = []

    def _flush() -> None:
        nonlocal names_in_section
        if current is not None:
            sections.append((current, names_in_section))
        names_in_section = []

    for raw in str(text).splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        if (
            _is_brand_section_pending_name(line)
            or (
                _BRAND_SECTION_PREFIX_RE.match(line)
                and not re.search(r"\d", line)
                and "total" not in line.lower()
                and 2 <= len(line.split()) <= 4
            )
        ):
            _flush()
            current = line
            continue
        if re.match(r"(?i)^COMPANY\s+Total\b", line):
            continue
        if re.match(
            r"(?i)^(?:Particular|Value\s*->|Qnt\s*->|\d+\s+COMPANY\b|_{3,})",
            line,
        ):
            continue
        if current is None:
            continue
        # Product title = text before the first movement number (or whole line).
        name_m = re.match(
            r"^(.+?)(?:\s+-?\d+(?:\.\d+)?(?:\s|$)|$)",
            line,
        )
        pname = (name_m.group(1) if name_m else line).strip()
        if pname:
            names_in_section.append(pname)
    _flush()
    if not sections:
        return
    # Walk items in order; assign company when name matches next section product.
    sec_i = 0
    name_i = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("company_name"):
            continue
        pname = str(item.get("product_name") or "").strip()
        if not pname:
            continue
        assigned = False
        for try_sec in range(sec_i, len(sections)):
            co, names = sections[try_sec]
            start = name_i if try_sec == sec_i else 0
            for j in range(start, len(names)):
                cand = names[j]
                cu = cand.upper()
                pu = pname.upper()
                if (
                    pu == cu
                    or pu in cu
                    or cu in pu
                    or (len(pu) >= 8 and (pu[:10] in cu or cu[:10] in pu))
                ):
                    item["company_name"] = co
                    sec_i = try_sec
                    name_i = j + 1
                    assigned = True
                    break
            if assigned:
                break
            # Section exhausted — advance.
            if try_sec == sec_i and name_i >= len(names):
                sec_i = try_sec + 1
                name_i = 0


def _is_sheet_total_name(name: Any) -> bool:
    """Division / company / value totals — not a product 'Total :' lot row."""
    text = str(name or "").strip()
    if not text:
        return False
    if _SHEET_TOTAL_NAME.search(text):
        return True
    key = _norm_name(text).lower()
    return "totalvalue" in key


def _footer_row_label_blob(tokens: List[Dict[str, Any]]) -> str:
    parts = [
        str(t.get("text") or "").strip()
        for t in (tokens or [])
        if isinstance(t, dict) and str(t.get("text") or "").strip()
    ]
    return " ".join(parts)


def _footer_totals_from_page_results(
    page_results: List[Dict[str, Any]],
) -> Dict[str, float]:
    """Copy printed TOTAL QUANTITY / TOTAL VALUE cells onto statement totals.

    Column assignment uses the same header bands as product rows. TOTAL VALUE
    and GroupTotal money land in qty canons because the header is qty; remap
    those to values. When several TOTAL / GRAND TOTAL / GroupTotal bands print,
    prefer the last GRAND TOTAL; else the last GroupTotal / value footer.
    """
    from services.stock_header_resolver import assign_cells
    from services.stock_native_tables import (
        _footer_totals_enabled,
        _sheet_total_row_kind,
        resolver_ready,
    )

    if not _footer_totals_enabled():
        return {}
    # (priority, order, fragment) — higher priority wins; last among equals.
    # GRAND TOTAL = 2, GroupTotal / TOTAL VALUE = 1, qty TOTAL = 0.
    candidates: List[Tuple[int, int, Dict[str, float]]] = []
    saw_busy_value_rs = False
    order = 0
    for page in page_results or []:
        ready = resolver_ready(page.get("header_cells") or [])
        columns = ready.get("columns") or []
        if not columns:
            continue
        for row in page.get("data_rows") or []:
            kind = _sheet_total_row_kind(row)
            if not kind:
                continue
            assigned = assign_cells(row, columns)
            item = fields_to_line_item(assigned.get("fields") or {})
            frag: Dict[str, float] = {}
            label = _footer_row_label_blob(row)
            if kind == "value" and re.search(
                r"(?i)\bvalue\s+in\s+rs\.?\b", label
            ):
                saw_busy_value_rs = True
            is_group_total = bool(re.search(r"(?i)\bgroup\s*totals?\b", label))

            def _footer_num(raw: Any) -> Optional[float]:
                if raw in (None, ""):
                    return None
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    return None

            # Printed money columns (AMOUNT-I / AMOUNT-II, Sale Value, …).
            # Harvest these first so a nameless qty+value footer is never
            # remapped as if SALE/CL.STOCK qty were rupees.
            extra_item = (
                item.get("extra") if isinstance(item.get("extra"), dict) else {}
            )
            printed_values: Dict[str, float] = {}
            for src in (
                "opening_value",
                "receipts_value",
                "sales_value",
                "closing_value",
            ):
                val = _footer_num(item.get(src))
                if val is None:
                    val = _footer_num(extra_item.get(src))
                if val is not None:
                    printed_values[src] = val
            # Ignore trivial 0.0 from Purchase|Purchase|Purchase qty chrome
            # remapped as purchase_value — that must not block Sale* money
            # under qty headers from becoming sales_value on TOTAL VALUE.
            has_paired_value_cols = False
            for _pkey in (
                "sales_value",
                "closing_value",
                "opening_value",
                "receipts_value",
            ):
                _pval = printed_values.get(_pkey)
                if _pval is None:
                    continue
                try:
                    if abs(float(_pval)) < 1.0:
                        continue
                except (TypeError, ValueError):
                    continue
                has_paired_value_cols = True
                break

            # Qty columns always keep qty identity when value columns exist.
            # Pure money-under-qty-header footers (no value canons) still remap.
            if kind == "value" and not has_paired_value_cols:
                # GroupTotal prints money under Opening/Received/Issued/Closing;
                # Issued is sales-at-cost, while "Sales Value On prate" often
                # sits in the trailing free column.
                sales_dest = (
                    "sales_issue_value" if is_group_total else "sales_value"
                )
                mapping = (
                    ("opening_qty", "opening_value"),
                    ("receipts_qty", "receipts_value"),
                    ("sales_qty", sales_dest),
                    ("closing_qty", "closing_value"),
                )
            else:
                mapping = (
                    ("opening_qty", "opening_qty"),
                    ("receipts_qty", "receipts_qty"),
                    ("sales_qty", "sales_qty"),
                    ("closing_qty", "closing_qty"),
                )
            for src, dest in mapping:
                val = _footer_num(item.get(src))
                if val is None:
                    continue
                frag[dest] = val
            if re.search(r"(?i)\bstock\s*qt\.?\b", label):
                # Total Quantity / Stock Qt. sits under the Stock Value header.
                # That trailing number is closing qty, not closing money.
                qt = _footer_num(item.get("closing_value"))
                if qt is None:
                    qt = _footer_num(extra_item.get("closing_value"))
                if qt is not None and frag.get("closing_qty") is None:
                    frag["closing_qty"] = qt
                    logger.info(
                        "STOCK_PDF_WORDS_FOOTER_STOCK_QT_AS_CLOSING_QTY value=%s",
                        qt,
                    )
            else:
                for src, val in printed_values.items():
                    frag[src] = val
            if kind == "value" and is_group_total and frag.get("sales_value") is None:
                free_val = None
                for key in ("free_out_qty", "free_in_qty", "sample_qty"):
                    raw = item.get(key)
                    if raw in (None, ""):
                        raw = extra_item.get(key)
                    free_val = _footer_num(raw)
                    if free_val is not None:
                        break
                if free_val is not None and abs(free_val) >= 1.0:
                    frag["sales_value"] = free_val
            if re.search(r"(?i)\bgrand\s*totals?\b", label):
                priority = 2
            elif is_group_total or kind == "value":
                priority = 1
            else:
                priority = 0
            candidates.append((priority, order, frag))
            order += 1
            logger.info(
                "STOCK_PDF_WORDS_FOOTER_TOTALS kind=%s paired_values=%s "
                "priority=%s opening=%s receipts=%s sales_qty=%s sales_value=%s "
                "closing_qty=%s closing_value=%s",
                kind,
                has_paired_value_cols,
                priority,
                frag.get("opening_qty", frag.get("opening_value")),
                frag.get("receipts_qty", frag.get("receipts_value")),
                frag.get("sales_qty"),
                frag.get("sales_value", frag.get("sales_issue_value")),
                frag.get("closing_qty"),
                frag.get("closing_value"),
            )
    if not candidates:
        return {}
    best_priority = max(c[0] for c in candidates)
    value_keys = (
        "opening_value",
        "receipts_value",
        "sales_value",
        "closing_value",
        "sales_issue_value",
        "last_month_sales_value",
    )
    qty_keys = ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")

    def _frag_has_value(frag: Dict[str, float]) -> bool:
        return any(frag.get(k) is not None for k in value_keys)

    def _frag_has_qty(frag: Dict[str, float]) -> bool:
        return any(frag.get(k) is not None for k in qty_keys)

    out: Dict[str, float] = {}
    for pri, _ord, frag in candidates:
        if pri != best_priority:
            continue
        for key, val in frag.items():
            if val is not None:
                out[key] = val
    # Value footers remap money onto *_value — drop stray qty slots on that row.
    if _frag_has_value(out):
        for key in qty_keys:
            out.pop(key, None)
    # A separate Company Total (qty) beside an Amt=> (value) row must keep both.
    # The value row wins priority, so copy qty from the last qty-only footer.
    if _frag_has_value(out) and not _frag_has_qty(out):
        for _pri, _ord, frag in reversed(candidates):
            if not _frag_has_qty(frag) or _frag_has_value(frag):
                continue
            for key in qty_keys:
                if out.get(key) is None and frag.get(key) is not None:
                    out[key] = frag[key]
            logger.info(
                "STOCK_PDF_WORDS_FOOTER_TOTALS merge_qty_beside_value "
                "opening=%s receipts=%s sales_qty=%s closing=%s",
                out.get("opening_qty"),
                out.get("receipts_qty"),
                out.get("sales_qty"),
                out.get("closing_qty"),
            )
            break
    # TOTAL QTY + TOTAL VALUE (or Busy Value in Rs.) print as separate rows.
    # After the value footer wins, recover qty from the last qty-only footer.
    # Never invent; never assign qty totals to sales_value.
    # Busy SSA: Grand Total Quantity + Value in Rs. split across two rows.
    if not any(out.get(k) is not None for k in qty_keys):
        for _pri, _ord, frag in reversed(candidates):
            if not _frag_has_qty(frag) or _frag_has_value(frag):
                continue
            for key in qty_keys:
                if out.get(key) is None and frag.get(key) is not None:
                    out[key] = frag[key]
            if any(out.get(k) is not None for k in qty_keys):
                break
    if saw_busy_value_rs and not any(
        out.get(k) is not None for k in value_keys
    ):
        for _pri, _ord, frag in reversed(candidates):
            if not _frag_has_value(frag):
                continue
            for key in value_keys:
                if out.get(key) is None and frag.get(key) is not None:
                    out[key] = frag[key]
    # Promote issue-band money only when Sales Value On prate was absent.
    if out.get("sales_value") is None and out.get("sales_issue_value") is not None:
        out["sales_value"] = out["sales_issue_value"]
    return out


def _money_footer_remap_enabled() -> bool:
    """Move a rupee TOTAL that was read under qty headers. Default ON."""
    return True


def _remap_money_footer_read_as_qty(
    footer: Optional[Dict[str, Any]], items: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Qty-only OPENING|RECEIPT|ISSUE|CLOSING prints (Marg) end with a bare
    ``TOTAL 779687 352368 346361 793474`` row that is rupees, not qty.

    A real qty footer matches the line qty sums; this one is ~100x larger.
    When every footer qty is far above its line sum (and no value total was
    printed), the footer numbers are moved to the *_value totals.
    """
    if not footer or not _money_footer_remap_enabled():
        return footer
    qty_keys = ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
    value_keys = ("opening_value", "receipts_value", "sales_value", "closing_value")
    if any(footer.get(k) is not None for k in value_keys):
        return footer
    present = [k for k in qty_keys if footer.get(k) is not None]
    if len(present) < 3 or not items:
        return footer
    # A sheet that already prints sale or closing money on the product rows
    # keeps this footer as quantity. The rupee-under-qty case has no row money.
    for it in items:
        if not isinstance(it, dict):
            continue
        for vk in ("sales_value", "closing_value"):
            raw = it.get(vk)
            if raw in (None, "", 0, 0.0):
                continue
            try:
                if abs(float(raw)) >= 0.01:
                    return footer
            except (TypeError, ValueError):
                continue

    def _line_sum(key: str) -> float:
        total = 0.0
        for it in items:
            try:
                total += abs(float(it.get(key) or 0))
            except (TypeError, ValueError):
                continue
        return total

    ratios = []
    for key in present:
        try:
            printed = abs(float(footer[key]))
        except (TypeError, ValueError):
            return footer
        line = _line_sum(key)
        if printed < 1000:
            return footer
        ratios.append(printed / max(line, 1.0))
    # Every column must be far above its qty sum (Opening/Closing sums are
    # never 0 on such prints); a genuine qty footer is ~1x.
    if min(ratios) < 15.0:
        return footer
    out = dict(footer)
    for qk, vk in zip(qty_keys, value_keys):
        if qk in out:
            out[vk] = out.pop(qk)
    logger.info(
        "STOCK_PDF_WORDS_MONEY_FOOTER_REMAP ratios=%s opening_value=%s "
        "receipts_value=%s sales_value=%s closing_value=%s",
        [round(r, 1) for r in ratios],
        out.get("opening_value"),
        out.get("receipts_value"),
        out.get("sales_value"),
        out.get("closing_value"),
    )
    return out


def _row_match_key(item: Dict[str, Any]) -> Tuple[str, str, str]:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    return (
        _norm_name(item.get("product_name")),
        _norm_name(item.get("packing") or extra.get("pack")),
        _norm_name(item.get("batch") or extra.get("batch")),
    )


def _row_key(item: Dict[str, Any]) -> Tuple[str, str, str]:
    return _row_match_key(item)


def native_row_coverage(
    old_items: List[Dict[str, Any]], new_items: List[Dict[str, Any]]
) -> float:
    """Fraction of old non-total product rows matched in new (exact, then difflib >= 0.85)."""
    import difflib

    def _product_rows(items: List[Dict[str, Any]]) -> List[Tuple[str, str, str]]:
        out: List[Tuple[str, str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if _is_total_row_name(item.get("product_name")):
                continue
            key = _row_match_key(item)
            if not key[0]:
                continue
            out.append(key)
        return out

    old_keys = _product_rows(old_items)
    new_keys = _product_rows(new_items)
    if not old_keys:
        return 1.0
    remaining = list(new_keys)
    matched = 0
    for okey in old_keys:
        # Exact on full key, then on product_name alone with pack/batch fuzzy.
        if okey in remaining:
            remaining.remove(okey)
            matched += 1
            continue
        best_i = -1
        best_ratio = 0.0
        for i, nkey in enumerate(remaining):
            # Require pack/batch exact when present on old.
            if okey[1] and okey[1] != nkey[1]:
                continue
            if okey[2] and okey[2] != nkey[2]:
                continue
            ratio = difflib.SequenceMatcher(None, okey[0], nkey[0]).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_i = i
        if best_i >= 0 and best_ratio >= 0.85:
            remaining.pop(best_i)
            matched += 1
    return float(matched) / float(len(old_keys))


def _empty_line_item() -> Dict[str, Any]:
    return {
        "product_code": None,
        "product_name": None,
        "packing": None,
        "opening_qty": None,
        "opening_value": None,
        "receipts_qty": None,
        "receipts_value": None,
        "sales_qty": None,
        "sales_value": None,
        "closing_qty": None,
        "closing_value": None,
        "extra": {},
    }


_DASH_QTY_ZERO = frozenset({"-", "--", "—", "–"})
# A run of hyphens (——) is the same printed zero as a single dash.
_PRINTED_DASH_QTY_RE = re.compile(r"^[-–—−]+$")
_DASH_QTY_CANONS = frozenset(
    {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "closing_qty",
        "sales_return_qty",
        "purchase_return_qty",
        "expiry_damage_qty",
        "free_in_qty",
        "free_out_qty",
        "total_qty",
        "order_qty",
        "lms",
        "other_outward_qty",
    }
)


def _native_dash_qty_zero_enabled() -> bool:
    """STOCK_NATIVE_DASH_QTY_ZERO — printed '-' in a qty column is 0.

    Particulars/Open/Purch/Sales&DC/Misc Out/Cls Stock PDFs print '-' for a
    zero movement. Kill switch: false. Default ON.
    """
    return os.getenv("STOCK_NATIVE_DASH_QTY_ZERO", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def fields_to_line_item(
    fields: Dict[str, Any],
    *,
    formula_tokens: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Map resolver field texts onto a stock line_item."""
    from services.stock_header_resolver import parse_number
    from services.stock_row_classifier import RowStatus

    item = _empty_line_item()
    extra = item["extra"]
    field_source: Dict[str, str] = {}
    empty_printed: set = set()
    formula_tokens = formula_tokens or []
    dash_qty_zero = _native_dash_qty_zero_enabled()

    for canon, raw in (fields or {}).items():
        mapping = _CANON_TO_ITEM.get(canon)
        if not mapping:
            continue
        dest, into_extra = mapping
        if canon == "product_name":
            item["product_name"] = str(raw).strip() if raw not in (None, "") else None
            continue
        if canon == "product_code":
            code = str(raw).strip() if raw not in (None, "") else None
            if code:
                item["product_code"] = code
            continue
        if canon == "pack":
            pack = str(raw).strip() if raw not in (None, "") else None
            # Op.Stk|…|Rate|CL.Val sheets park MRP (1401.63) under Pack — not a pack size.
            if pack and re.fullmatch(r"\d{1,3}(?:,\d{3})*\.\d{2}", pack):
                try:
                    if abs(float(pack.replace(",", ""))) >= 20.0:
                        extra["mrp_misfiled_as_pack"] = float(pack.replace(",", ""))
                        logger.info(
                            "STOCK_NATIVE_PACK_REJECT_MRP pack=%s", pack
                        )
                        pack = None
                except (TypeError, ValueError):
                    pass
            item["packing"] = pack
            continue
        if raw is None or raw == "":
            # Blank printed cell in a present column — keep null, never invent 0.
            if into_extra:
                extra[dest] = None
            else:
                item[dest] = None
            field_source[dest] = "missing"
            empty_printed.add(dest)
            continue
        raw_s = str(raw).strip()
        if dash_qty_zero and canon in _DASH_QTY_CANONS and _is_printed_dash_qty(raw_s):
            number = 0.0
            logger.info(
                "STOCK_NATIVE_DASH_QTY_ZERO canon=%s dest=%s",
                canon,
                dest,
            )
        else:
            number = parse_number(raw)
        if number is None and raw_s.startswith("="):
            # Uncached formula string in the cell text.
            if into_extra:
                extra[dest] = None
            else:
                item[dest] = None
            field_source[dest] = "missing"
            cands = extra.setdefault("candidates", [])
            cands.append(
                {
                    "source": "xlsx_formula",
                    "fields": {dest: None},
                    "reason": str(raw),
                }
            )
            continue
        if into_extra:
            extra[dest] = number
            # Keep sale_return on the line_item contract as well as extra.
            if dest == "sale_return" and number is not None:
                item["sale_return"] = number
        else:
            item[dest] = number
            if dest == "receipts_value":
                # Pur.Value stays distinct from Sl.Value — mirror for API readers.
                extra["receipts_value"] = number
                extra["purchase_value"] = number
                item["purchase_value"] = number

    for tok in formula_tokens:
        if not isinstance(tok, dict) or not tok.get("formula"):
            continue
        # Mark as missing; never coerce to 0.
        cands = extra.setdefault("candidates", [])
        cands.append(
            {
                "source": "xlsx_formula",
                "fields": {},
                "reason": str(tok.get("formula")),
            }
        )
        extra["row_status"] = RowStatus.MISSING_VALUE.value

    if field_source:
        extra["field_source"] = field_source
        # An empty cell under a printed column stays missing and null.
        # It is not an extraction miss. Only an unreadable qty marks MISSING_VALUE.
        qty_keys = {
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
        }
        if any(
            field_source.get(k) == "missing" and k not in empty_printed
            for k in qty_keys
        ):
            extra.setdefault("row_status", RowStatus.MISSING_VALUE.value)
    _peel_leading_product_code(item)
    _peel_trailing_pack_from_product_code(item)
    _peel_trailing_rate_garbage_from_product_name(item)
    _join_split_frac_pack_from_name(item)
    _recover_unit_rate_from_printed_pairs(item)
    return item


def _join_split_frac_pack_from_name(item: Dict[str, Any]) -> None:
    """Join ``NAME 14`` + packing ``1`` into packing ``14/1``.

    Op.Stk|Pack sheets print pack as two tokens (numerator after |, denominator
    under Pack). Never invents — only when both sides are bare small integers.
    Does not peel MRP decimals glued onto the name (e.g. ``… 187.50``).
    """
    if not isinstance(item, dict):
        return
    name = str(item.get("product_name") or "").strip()
    pack = str(item.get("packing") or "").strip()
    if not name or not re.fullmatch(r"\d{1,3}", pack):
        return
    # Reject MRP tails like "187.50" / "187." — only bare whole pack counts.
    if re.search(r"\.\d*$", name):
        return
    match = re.match(r"^(?P<head>.*[A-Za-z])\s+(?P<num>\d{1,3})$", name)
    if not match:
        return
    head = str(match.group("head") or "").strip(" |")
    num = str(match.group("num") or "")
    if not head or not num:
        return
    item["product_name"] = head
    item["packing"] = f"{num}/{pack}"
    logger.info(
        "STOCK_NATIVE_JOIN_FRAC_PACK name=%s pack=%s",
        head[:40],
        item["packing"],
    )


def _recover_unit_rate_enabled() -> bool:
    """STOCK_PDF_RECOVER_UNIT_RATE — fill unit_rate from printed value÷qty.

    When the Rate cell is OCR garbage (unparseable) but Opening/Sales/Closing
    value÷qty agree, store that consensus as extra.unit_rate with
    field_source=derived. Never rewrites qty/value. Default ON.
    Kill switch: STOCK_PDF_RECOVER_UNIT_RATE=false.
    """
    return os.getenv("STOCK_PDF_RECOVER_UNIT_RATE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _recover_unit_rate_from_printed_pairs(item: Dict[str, Any]) -> None:
    """Derive unit_rate from agreeing printed value/qty pairs when Rate is missing."""
    if not _recover_unit_rate_enabled() or not isinstance(item, dict):
        return
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("unit_rate") not in (None, ""):
        return
    pairs: List[float] = []
    for qty_key, val_key in (
        ("opening_qty", "opening_value"),
        ("receipts_qty", "receipts_value"),
        ("sales_qty", "sales_value"),
        ("closing_qty", "closing_value"),
    ):
        qty = item.get(qty_key)
        val = item.get(val_key)
        if val in (None, "") and isinstance(extra, dict):
            val = extra.get(val_key)
        try:
            qf = float(qty)
            vf = float(val)
        except (TypeError, ValueError):
            continue
        if abs(qf) < 1e-9:
            continue
        pairs.append(vf / qf)
    if not pairs:
        return
    # Require at least one pair; when 2+ exist they must agree within 0.05.
    rate = pairs[0]
    for other in pairs[1:]:
        if abs(other - rate) > 0.051:
            logger.info(
                "STOCK_PDF_RECOVER_UNIT_RATE status=disagree name=%s rates=%s",
                str(item.get("product_name") or "")[:40],
                [round(p, 4) for p in pairs],
            )
            return
    rate = round(sum(pairs) / len(pairs), 2)
    item.setdefault("extra", {})
    item["extra"]["unit_rate"] = rate
    fs = item["extra"].setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["unit_rate"] = "derived"
    logger.info(
        "STOCK_PDF_RECOVER_UNIT_RATE name=%s rate=%s pairs=%s",
        str(item.get("product_name") or "")[:40],
        rate,
        len(pairs),
    )


def _peel_trailing_rate_garbage_enabled() -> bool:
    """STOCK_PDF_PEEL_RATE_COLUMN_GARBAGE — strip Rate OCR mash off product_name.

    Default ON. Kill switch STOCK_PDF_PEEL_RATE_COLUMN_GARBAGE=false.
    """
    return os.getenv(
        "STOCK_PDF_PEEL_RATE_COLUMN_GARBAGE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _peel_trailing_rate_garbage_from_product_name(item: Dict[str, Any]) -> None:
    """Drop a trailing Rate-column OCR mash already glued into product_name."""
    if not _peel_trailing_rate_garbage_enabled() or not isinstance(item, dict):
        return
    name = str(item.get("product_name") or "").strip()
    if not name:
        return
    parts = name.rsplit(None, 1)
    if len(parts) != 2:
        return
    head, tail = parts
    try:
        from services.stock_native_tables import _looks_like_rate_column_garbage
    except Exception:
        return
    if not _looks_like_rate_column_garbage(tail):
        return
    if not re.search(r"[A-Za-z]{3,}", head):
        return
    item["product_name"] = head
    logger.info(
        "STOCK_PDF_PEEL_RATE_COLUMN_GARBAGE name=%s junk=%s",
        head[:40],
        tail,
    )


def _peel_product_code_enabled() -> bool:
    """STOCK_PDF_WORDS_PEEL_PRODUCT_CODE — split leading code out of product_name.

    StockStatement rows often glue Code into the Product cell
    (\"60300 ABANA TAB #\"). Default ON.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_PEEL_PRODUCT_CODE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_LEADING_PRODUCT_CODE = re.compile(
    r"^(?:(?P<co>[A-Za-z][A-Za-z0-9 .&']{0,24}?)\s*-\s+)?"
    r"(?P<code>(?:S[O0]\d{4,}|\d{4,8}|PROD\d+))\s+(?P<rest>.+)$",
    re.I,
)


def _peel_leading_product_code(item: Dict[str, Any]) -> None:
    """Move a leading catalogue code from product_name into product_code."""
    if not _peel_product_code_enabled() or not isinstance(item, dict):
        return
    name = str(item.get("product_name") or "").strip()
    if not name:
        return
    match = _LEADING_PRODUCT_CODE.match(name)
    if not match:
        return
    rest = str(match.group("rest") or "").strip()
    code = str(match.group("code") or "").strip()
    if not rest or not code or not re.search(r"[A-Za-z]{2,}", rest):
        return
    if not item.get("product_code"):
        item["product_code"] = code
    item["product_name"] = rest
    logger.info(
        "STOCK_PDF_WORDS_PEEL_PRODUCT_CODE code=%s name=%s",
        code,
        rest[:40],
    )


_TRAILING_CODE_PACK = re.compile(
    r"^(?P<code>(?:S[O0]\d{4,}|\d{4,8}|PROD\d+))\s+"
    r"(?P<pack>\d{2,4}S?|\d+\s*(?:ML|GM|G|MG|TAB|TABS|CAP|CAPS)?)$",
    re.I,
)


def _peel_trailing_pack_from_product_code_enabled() -> bool:
    """STOCK_PDF_WORDS_PEEL_CODE_PACK — split \"SO39037 105\" into code + pack.

    Months SS Report often glues a pack fragment into the Item/code cell.
    Default ON. Kill switch STOCK_PDF_WORDS_PEEL_CODE_PACK=false.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_PEEL_CODE_PACK", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _peel_trailing_pack_from_product_code(item: Dict[str, Any]) -> None:
    """Move a trailing pack token off product_code (keep existing packing)."""
    if not _peel_trailing_pack_from_product_code_enabled() or not isinstance(
        item, dict
    ):
        return
    raw = str(item.get("product_code") or "").strip()
    match = _TRAILING_CODE_PACK.match(raw)
    if not match:
        return
    code = str(match.group("code") or "").strip()
    pack = str(match.group("pack") or "").strip()
    if not code or not pack:
        return
    item["product_code"] = code
    if not str(item.get("packing") or "").strip():
        item["packing"] = pack
    logger.info(
        "STOCK_PDF_WORDS_PEEL_CODE_PACK code=%s pack=%s",
        code,
        pack,
    )


def _sale_sub_column_indices(
    columns: List[Dict[str, Any]],
) -> List[int]:
    """Col-indices of 'ignore' columns that were deduped from sales_qty.

    When a header has SALE-TRADE | SALE-APOLLO | TOTAL SALES, the first two
    are deduped to 'ignore' and TOTAL SALES keeps sales_qty.  Some PDFs leave
    TOTAL SALES blank for rows that only have SALE-TRADE.  This function
    identifies the sub-column indices so the caller can sum them as a
    fallback when sales_qty is empty.
    """
    from services.stock_header_resolver import normalize_header as _nh

    indices: List[int] = []
    for c in columns:
        if (
            str(c.get("canonical") or "") == "ignore"
            and str(c.get("reason") or "") == "DUPLICATE_CANONICAL"
        ):
            hdr = _nh(c.get("header_text") or c.get("text") or "")
            if re.search(r"\bsale\b|\bsales\b", hdr):
                indices.append(int(c.get("col_index", -1)))
    return [i for i in indices if i >= 0]


def _sale_sub_x_centers(
    columns: List[Dict[str, Any]],
    sub_indices: List[int],
) -> List[Optional[float]]:
    """X-centers of sale sub-columns, parallel to *sub_indices*."""
    idx_to_xc: Dict[int, Optional[float]] = {}
    for c in columns:
        ci = int(c.get("col_index", -1))
        if ci in sub_indices:
            xc = c.get("x_center")
            idx_to_xc[ci] = float(xc) if xc is not None else None
    return [idx_to_xc.get(i) for i in sub_indices]


def _sum_sale_sub_tokens(
    tokens: List[Dict[str, Any]],
    sub_indices: List[int],
    sub_x_centers: Optional[List[Optional[float]]] = None,
) -> Optional[float]:
    """Sum numeric tokens at sale sub-column positions.

    Uses col_index matching for aligned rows.  When tokens still carry an
    ``x`` field (geometry-mode rows where the product name was multi-word),
    falls back to x-proximity matching against sub-column header centres.
    """
    if not sub_indices or not tokens:
        return None
    from services.stock_header_resolver import parse_number

    total = 0.0
    found = False

    has_x = any(
        isinstance(t, dict) and t.get("x") is not None for t in tokens
    )
    valid_xc = (
        [(i, xc) for i, xc in enumerate(sub_x_centers or []) if xc is not None]
        if has_x and sub_x_centers
        else []
    )

    if valid_xc:
        for tok in tokens:
            if not isinstance(tok, dict):
                continue
            tx = tok.get("x")
            if tx is None:
                continue
            tx = float(tx)
            best_dist = float("inf")
            for _si, xc in valid_xc:
                dist = abs(tx - xc)
                if dist < best_dist:
                    best_dist = dist
            if best_dist < 0.045:
                raw = str(tok.get("text") or "").strip()
                if raw in ("-", ""):
                    continue
                val = parse_number(raw)
                if val is not None and val > 0:
                    total += val
                    found = True
    else:
        tok_by_col: Dict[int, str] = {}
        for tok in tokens:
            if not isinstance(tok, dict):
                continue
            ci = tok.get("col_index")
            if ci is None:
                continue
            tok_by_col[int(ci)] = str(tok.get("text") or "")
        for ci in sub_indices:
            raw = tok_by_col.get(ci, "").strip()
            if raw in ("-", ""):
                continue
            val = parse_number(raw)
            if val is not None and val > 0:
                total += val
                found = True
    return total if found else None


def build_line_items_from_tokens(
    columns: List[Dict[str, Any]],
    token_rows: List[List[Dict[str, Any]]],
    *,
    current_company: Optional[List[Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    from services.stock_header_resolver import assign_cells
    from services.stock_row_classifier import RowStatus, record_candidate

    from services.stock_native_tables import is_software_price_ad_name

    items: List[Dict[str, Any]] = []
    _sub_sale_indices = _sale_sub_column_indices(columns)
    _sub_x_centers = _sale_sub_x_centers(columns, _sub_sale_indices) if _sub_sale_indices else None
    pending_name: Optional[str] = None
    # Mutable 1-slot so multi-page callers keep the active brand section.
    company_slot: List[Optional[str]] = (
        current_company if current_company is not None else [None]
    )

    def _stamp_company(row: Dict[str, Any]) -> None:
        co = company_slot[0]
        if co and not str(row.get("company_name") or "").strip():
            row["company_name"] = co
            extra = row.setdefault("extra", {})
            if isinstance(extra, dict) and not extra.get("company_name"):
                extra["company_name"] = co

    in_purchase_register = False
    for tokens in token_rows:
        blob = " ".join(
            str(t.get("text") or "").strip()
            for t in tokens
            if isinstance(t, dict) and t.get("text") not in (None, "")
        )
        if is_software_price_ad_name(blob):
            logger.info("STOCK_SOFTWARE_AD_SKIP blob=%s", blob[:80])
            continue
        # A purchase register (SUPPLIER NAME | INVOICE NO. | DATE | AMOUNT) printed
        # under the stock grid: skip its ledger lines (not products). Resume at
        # the next company/division banner or repeated stock header so a later
        # company's grid is still parsed. Same marker the text parsers honour.
        if re.match(r"^\s*(?:PURCHASE\s+DETAIL|SUPPLIER\s+NAME)\b", blob, re.I):
            logger.info("STOCK_PDF_WORDS_PURCHASE_REGISTER_SKIP blob=%s", blob[:80])
            in_purchase_register = True
            continue
        if in_purchase_register:
            resume = bool(
                re.search(r"\b(?:OPENING|CLOSING|ISSUE|RECEIPT)\b", blob, re.I)
                and len(re.findall(r"\d", blob)) == 0
            ) or bool(
                re.match(r"^\s*(?:THE\s+)?HIMALAYA\b", blob, re.I)
                and not re.search(r"\d", blob)
            )
            if not resume:
                continue
            in_purchase_register = False
            logger.info("STOCK_PDF_WORDS_PURCHASE_REGISTER_RESUME blob=%s", blob[:80])
        # Credit/debit-note ledger under the grid: note number + date, not a SKU.
        # Credit/debit-note ledger under the grid (#24446): "HIMALAYA WELLNESS
        # COMPANY  *DNB00043  03-02-2025  60795.00  60795.00  635" - note no +
        # date + amounts, never a SKU (amount was read as 60795 sales qty).
        if re.search(
            r"(?:^|\s)[*]?[A-Z]{0,3}(?:CN|DN|CDN|DNB|CNB|CDNB)[A-Z]?\d{3,}\s+"
            r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b",
            blob,
            re.I,
        ):
            logger.info("STOCK_PDF_WORDS_NOTE_LEDGER_SKIP blob=%s", blob[:80])
            continue
        # Bare money footer ("VALUE 208115.10", "AMOUNT 1,23,456.00") - a statement
        # total label, never a SKU.
        if re.match(r"^\s*(?:VALUE|AMOUNT|AMT)\s*[:=]?\s*-?[\d,]+(?:\.\d+)?\s*$", blob, re.I):
            logger.info("STOCK_PDF_WORDS_TOTAL_SKIP money_label blob=%s", blob[:60])
            continue
        # PharmAssist report footer: "Sales : 468958.62 Sales (Sep): 444677.91
        # Sales (Aug): ..." / "For Manufacturer" / "Printed Using PharmAssist" /
        # "Order Val :". Labels with a colon, never a SKU; the prior-month figure
        # was being booked as this month's sales value.
        if _PDF_WORDS_FOOTER_LABEL_RE.match(blob):
            logger.info("STOCK_PDF_WORDS_FOOTER_LABEL_SKIP blob=%s", blob[:80])
            continue
        structural = any(
            isinstance(t, dict) and t.get("_structural") for t in tokens
        )
        if structural:
            texts = [
                str(t.get("text") or "").strip()
                for t in tokens
                if isinstance(t, dict) and t.get("text") not in (None, "")
            ]
            if not texts:
                continue
            name = texts[0]
            if not re.search(r"[A-Za-z]", name):
                continue
            if re.match(r"^(TOTAL|GRAND|SUB\s*TOTAL)\b", name, re.I):
                continue
            item = _empty_line_item()
            item["product_name"] = name
            item["extra"]["row_status"] = RowStatus.STRUCTURAL_ERROR.value
            record_candidate(
                item,
                {"printed_tokens": texts},
                "native_pdf_no_header",
                "page_without_header_or_carry",
            )
            items.append(item)
            continue
        token_blob = " ".join(
            str(t.get("text") or "") for t in tokens if isinstance(t, dict)
        )
        if _is_sheet_total_name(token_blob):
            logger.info(
                "STOCK_PDF_WORDS_TOTAL_SKIP sheet_total blob=%s",
                token_blob[:60],
            )
            continue
        try:
            from services.stock_native_tables import (
                _is_nameless_money_footer_tokens,
                _looks_like_legend_or_footer_header,
                _sheet_total_row_kind,
            )

            footer_kind = _sheet_total_row_kind(tokens)
            if footer_kind:
                logger.info(
                    "STOCK_PDF_WORDS_TOTAL_SKIP footer_kind=%s blob=%s",
                    footer_kind,
                    token_blob[:60],
                )
                continue
        except Exception:
            pass
        try:
            from services.stock_native_tables import (
                _is_nameless_money_footer_tokens,
                _looks_like_legend_or_footer_header,
            )

            if _is_nameless_money_footer_tokens(tokens):
                logger.info(
                    "STOCK_PDF_WORDS_MONEY_FOOTER_SKIP blob=%s",
                    token_blob[:60],
                )
                continue
            if _looks_like_legend_or_footer_header(tokens):
                logger.info(
                    "STOCK_PDF_WORDS_FOOTER_CHROME_SKIP blob=%s",
                    token_blob[:60],
                )
                continue
        except Exception:
            pass
        # Product lot totals print "Total :" — not sheet "Total Count:" / "Total:-".
        is_product_total = bool(
            re.search(r"\bTotal\s*:", token_blob, re.I)
            and not re.search(
                r"\bTotal\s*Count\b|\bTotal\s*:-", token_blob, re.I
            )
        )
        assign_tokens = tokens
        if is_product_total:
            # Drop the "Total :" label so amounts keep Op/Pur/Sl/Cl geometry.
            assign_tokens = [
                t
                for t in tokens
                if isinstance(t, dict)
                and not re.search(r"\btotal\b", str(t.get("text") or ""), re.I)
            ]
        assign_tokens = _join_leading_particular_tokens(assign_tokens)
        assigned = assign_cells(assign_tokens, columns)
        fields = assigned.get("fields") or {}
        # Fallback: fill sales_qty from sale sub-columns (SALE-TRADE etc.)
        # when TOTAL SALES is blank/dash but sub-columns have values.
        _sq = fields.get("sales_qty")
        _sq_empty = (
            not _sq
            or str(_sq).strip() in ("-", "0", "0.0", "0.00")
        )
        if _sub_sale_indices and _sq_empty:
            sub_total = _sum_sale_sub_tokens(
                assign_tokens, _sub_sale_indices, _sub_x_centers
            )
            if sub_total is not None and sub_total > 0:
                fields["sales_qty"] = str(int(sub_total)) if sub_total == int(sub_total) else str(sub_total)
        formula_toks = [t for t in tokens if isinstance(t, dict) and t.get("formula")]
        item = fields_to_line_item(fields, formula_tokens=formula_toks)
        name = item.get("product_name")
        if _is_sheet_total_name(name):
            logger.info("STOCK_PDF_WORDS_TOTAL_SKIP name=%s", str(name)[:60])
            continue
        # Pipe-ruled sheets print a product Total row after multi-lot lines.
        # Prefer those printed totals over the first lot line alone.
        total_label = str(name or "")
        if items and is_product_total:
            # Bare sheet TOTAL: / TOTAL with .xx money must not overwrite the
            # last SKU (qty-only FREE/P.RETURN grids print value footers).
            moneyish = 0
            for t in tokens:
                if not isinstance(t, dict):
                    continue
                raw = str(t.get("text") or "").replace(",", "").strip()
                if re.search(r"\.\d{2}$", raw):
                    moneyish += 1
            bare_total_name = bool(
                _is_total_row_name(name)
                or re.match(
                    r"(?i)^(?:grand\s+|sub\s+)?totals?\s*:?\s*$",
                    str(name or "").strip(),
                )
            )
            nameless_money_footer = (
                moneyish >= 2
                and (
                    bare_total_name
                    or not name
                    or not re.search(r"[A-Za-z]", str(name))
                )
            )
            if bare_total_name or nameless_money_footer:
                logger.info(
                    "STOCK_PDF_WORDS_SHEET_TOTAL_SKIP product_total "
                    "name=%s moneyish=%s blob=%s",
                    str(name or "")[:40],
                    moneyish,
                    token_blob[:60],
                )
                continue
            prev = items[-1]
            for key in (
                "opening_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
                "sales_value",
                "closing_value",
                "opening_value",
            ):
                val = item.get(key)
                if val not in (None, ""):
                    prev[key] = val
            prev_extra = prev.setdefault("extra", {})
            item_extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            for key in ("opening_value", "receipts_value", "sales_value", "closing_value"):
                val = item_extra.get(key)
                if val in (None, ""):
                    val = item.get(key)
                if val not in (None, ""):
                    prev_extra[key] = val
            if item.get("closing_value") not in (None, ""):
                prev["closing_value"] = item.get("closing_value")
            # Printed totals replace lot-line gaps — drop stale missing flags.
            prev_extra.pop("row_status", None)
            fs = prev_extra.get("field_source")
            if isinstance(fs, dict):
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
                    if prev.get(key) not in (None, "") or prev_extra.get(key) not in (
                        None,
                        "",
                    ):
                        fs.pop(key, None)
            logger.info(
                "STOCK_PDF_WORDS_PRODUCT_TOTAL applied name=%s label=%s",
                str(prev.get("product_name") or "")[:40],
                (total_label or token_blob)[:40],
            )
            continue
        # Particular words sometimes arrive as separate tokens with collapsed
        # x_centers (OPHTHACARE|EYE|DROP) so product_name stays empty — rebuild.
        if (
            (not name or not re.search(r"[A-Za-z]", str(name)))
            and _recover_split_particular_name(tokens, item)
        ):
            name = item.get("product_name")
        # Nameless lot / batch lines under a product: sum into the previous SKU.
        if (
            (not name or not re.search(r"[A-Za-z]", str(name)))
            and items
            and _merge_nameless_lot_into_prev(items[-1], item, tokens)
        ):
            continue
        # Still nameless but carries a product_code and movement numbers: name
        # the row by its code rather than dropping it. Fallback only — the
        # pending_name / wrap-fragment logic below still wins a real title.
        if not name or not re.search(r"[A-Za-z]", str(name)):
            _code_as_name = item.get("product_code")
            _has_movement = any(
                item.get(k) not in (None, "", 0, 0.0)
                for k in ("opening_qty", "sales_qty", "closing_qty")
            )
            if _code_as_name and _has_movement:
                item["product_name"] = str(_code_as_name)
                name = item["product_name"]
        if re.match(r"^(TOTAL|GRAND|SUB\s*TOTAL)\b", str(name or ""), re.I):
            continue
        # Period banner "01/10/26 To :31/10/26" is never a product row.
        if re.match(
            r"(?i)^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s+To\s*:?\s*"
            r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$",
            str(name or "").strip(),
        ):
            logger.info(
                "STOCK_PDF_WORDS_PERIOD_BANNER_SKIP name=%s", str(name or "")[:60]
            )
            pending_name = None
            continue
        # Footer chrome like "Qnt-> OB" / "Value->" after the table.
        if re.match(
            r"(?i)^(?:qnt|qty|value)\s*[-–>]+\s*(?:ob|op|cl|cb|pur|sl)?\b",
            str(name or "").strip(),
        ):
            logger.info(
                "STOCK_PDF_WORDS_FOOTER_ARROW_SKIP name=%s", str(name or "")[:60]
            )
            pending_name = None
            continue
        # Letterhead / address chrome on continuation pages is not a product.
        _name_for_skip = f"{name or ''} {item.get('product_code') or ''}"
        if re.search(
            r"(?i)\b(?:private\s+limited|pvt\.?\s*ltd|fssai|gstin|email|"
            r"pharmaceuticals?\s+private|contact:|mobile:-|"
            r"akkamahadev|vijayapura|vjayapura|karnataka|arnataka|"
            r"banashankari|suprabhat)\b",
            _name_for_skip,
        ) or re.match(
            r"(?i)^(?:cts\s*n[o0]\.?|year\s*:)", str(name or "")
        ):
            logger.info(
                "STOCK_PDF_WORDS_LETTERHEAD_SKIP name=%s", str(name or "")[:60]
            )
            pending_name = None
            continue
        # Wrapped product-name fragment with no movement numbers → append.
        # Only short letter-only wraps (CREAM / GEL ANTI ACNE), never codes or
        # footer chrome ("2 COMPANY 99 Prod.").
        # Printed 0 / 0.00 is a real STOCK STATEMENT row — not a wrap fragment.
        qty_missing = all(
            item.get(k) in (None, "")
            for k in (
                "opening_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
                "sales_value",
                "closing_value",
            )
        )
        qty_empty = all(
            item.get(k) in (None, "", 0, 0.0)
            for k in (
                "opening_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
                "sales_value",
                "closing_value",
            )
        )
        has_code = bool(re.search(r"[A-Za-z0-9]", str(item.get("product_code") or "")))
        frag = str(name or "").strip()
        # Code+qty row with name on the line above: apply pending before the
        # empty-name skip (Item|Item Name layouts park the SKU in product_code).
        if pending_name and (has_code or not qty_empty):
            if _brand_section_pending_skip_enabled() and _is_brand_section_pending_name(
                pending_name
            ):
                company_slot[0] = pending_name
                logger.info(
                    "STOCK_PDF_WORDS_BRAND_SECTION_PENDING_DROP pending=%s "
                    "company=%s",
                    pending_name[:60],
                    pending_name[:60],
                )
                pending_name = None
            else:
                cur = frag
                # Next row already has its own product title — emit the pending
                # name-only SKU (zero movement) instead of concatenating.
                if (
                    cur
                    and len(cur.split()) >= 2
                    and pending_name.lower() not in cur.lower()
                    and cur.upper() not in pending_name.upper()
                ):
                    empty = _empty_line_item()
                    empty["product_name"] = pending_name
                    _stamp_company(empty)
                    items.append(empty)
                    logger.info(
                        "STOCK_PDF_WORDS_NAME_PENDING_EMIT pending=%s next=%s",
                        pending_name[:40],
                        cur[:40],
                    )
                    pending_name = None
                else:
                    if not cur or cur.upper() in pending_name.upper():
                        item["product_name"] = pending_name
                    elif pending_name.lower() not in cur.lower():
                        item["product_name"] = f"{pending_name} {cur}".strip()
                    else:
                        item["product_name"] = cur
                    logger.info(
                        "STOCK_PDF_WORDS_NAME_PENDING_APPLY name=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    pending_name = None
                    name = item.get("product_name")
                    frag = str(name or "").strip()
        # Name printed above the code/qty row (Months SS Report wraps).
        # Require truly missing movement cells — not printed zeros.
        if (
            qty_missing
            and frag
            and not has_code
            and not item.get("packing")
            and not _SKIP_CONTINUATION.search(frag)
            and re.search(r"[A-Za-z]{2,}", frag)
            and len(frag.split()) <= 6
            and not re.search(
                r"(?i)\b(?:company|total|page|software|report|manufacturer|"
                r"division|period|months?\s+ss|private\s+limited)\b",
                frag,
            )
        ):
            letter_only = not re.search(r"\d", frag)
            if letter_only:
                # Single-token wraps (CREAM / INDIA) may glue to the previous
                # SKU; multi-word lines are the next product's title banner.
                if (
                    items
                    and not pending_name
                    and len(frag.split()) == 1
                ):
                    prev = str(items[-1].get("product_name") or "").strip()
                    if frag.lower() not in prev.lower():
                        items[-1]["product_name"] = (prev + " " + frag).strip()
                        logger.info(
                            "STOCK_PDF_WORDS_NAME_CONTINUATION prev=%s frag=%s",
                            prev[:40],
                            frag[:40],
                        )
                    continue
                if re.search(
                    r"(?i)\b(?:akkamahadev|vijayapura|vjayapura|karnataka|"
                    r"suprabhat|private|limited|fssai)\b",
                    frag,
                ):
                    pending_name = None
                    continue
                if _brand_section_pending_skip_enabled() and _is_brand_section_pending_name(
                    frag
                ):
                    company_slot[0] = frag
                    logger.info(
                        "STOCK_PDF_WORDS_BRAND_SECTION_SKIP name=%s company=%s",
                        frag[:60],
                        frag[:60],
                    )
                    pending_name = None
                    continue
                # Zero-movement product with a pack word (KARELA TAB) — keep row.
                # Multi-word Particular titles (GENTLE BABY WIPES) are SKUs too.
                if (
                    (len(frag.split()) >= 2 and _SECTION_PACK_WORD.search(frag))
                    or len(re.findall(r"[A-Za-z0-9]+", frag)) >= 3
                ):
                    logger.info(
                        "STOCK_PDF_WORDS_ZERO_NAME_KEEP name=%s", frag[:60]
                    )
                else:
                    pending_name = (
                        f"{pending_name} {frag}".strip() if pending_name else frag
                    )
                    logger.info(
                        "STOCK_PDF_WORDS_NAME_PENDING name=%s", pending_name[:60]
                    )
                    continue
        elif qty_empty and not qty_missing and frag:
            logger.info(
                "STOCK_PDF_WORDS_ZERO_MOVEMENT_KEEP name=%s pack=%s",
                frag[:60],
                str(item.get("packing") or "")[:20],
            )
        if not frag and not has_code:
            code = item.get("product_code")
            has_nums = any(
                item.get(k) not in (None, "", 0, 0.0)
                for k in ("opening_qty", "sales_qty", "closing_qty")
            )
            if code and has_nums:
                item["product_name"] = str(code)
                name = item["product_name"]
                frag = str(name or "").strip()
            else:
                continue
        if frag and not re.search(r"[A-Za-z]", frag) and not has_code:
            has_nums = any(
                item.get(k) not in (None, "", 0, 0.0)
                for k in ("opening_qty", "sales_qty", "closing_qty")
            )
            if has_nums:
                pass
            else:
                continue
        if not frag and has_code:
            item["product_name"] = str(item.get("product_code") or "").strip()
        _recover_pack_from_row_tokens(item, tokens, columns)
        _peel_trailing_pack_into_packing(item, columns)
        _stamp_company(item)
        items.append(item)
    # Trailing zero-movement title left as pending (last SKU on last page).
    if pending_name and (
        _brand_section_pending_skip_enabled()
        and _is_brand_section_pending_name(pending_name)
    ):
        company_slot[0] = pending_name
        pending_name = None
    if pending_name:
        empty = _empty_line_item()
        empty["product_name"] = pending_name
        _stamp_company(empty)
        items.append(empty)
        logger.info(
            "STOCK_PDF_WORDS_NAME_PENDING_FLUSH name=%s", pending_name[:60]
        )
    return items


def _pdf_words_lot_continuation_enabled() -> bool:
    """STOCK_PDF_WORDS_LOT_CONTINUATION — sum nameless batch lines into prior SKU.

    STOCK REPORT sheets print one Particular then several Op/Sl/Cl lot lines
    with no product name. Default ON. Kill switch: false.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_LOT_CONTINUATION", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _pdf_words_split_particular_enabled() -> bool:
    """STOCK_PDF_WORDS_SPLIT_PARTICULAR — rebuild Particular from split tokens.

    Default ON. Kill switch: false.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_SPLIT_PARTICULAR", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


# PharmAssist footer labels skipped by the PDF-words row builder. Colon
# labels, never SKUs.
_PDF_WORDS_FOOTER_LABEL_RE = re.compile(
    r"^\s*(?:Sales\s*(?:\(\s*[A-Za-z]{3,9}\s*\))?\s*:|For\s+Manufacturer\b|"
    r"Printed\s+(?:Using|By)\b|Order\s+Val\s*:|Report\s+Date\s*:)",
    re.I,
)

_LOT_SKIP_ALPHA = re.compile(
    r"(?i)^(?:total|company|grand|sub|page|value|qnt|ob|pur|sale|closing|"
    r"prod\.?|i|gm|ml|mg|tab|cap|syp)$"
)


def _join_leading_particular_tokens(
    tokens: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Merge leading Particular word fragments and reindex so qty bands align.

    Plumber often emits OPHTHACARE|EYE|DROP as three tokens with col_index 0..2,
    which shifts Op.Qnt into sales_qty. Join them before assign_cells.
    """
    if not _pdf_words_split_particular_enabled() or not tokens:
        return tokens
    from services.stock_header_resolver import parse_number

    leading_idx: List[int] = []
    for i, tok in enumerate(tokens):
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        if not text:
            continue
        if re.fullmatch(r"-?\d+(?:,\d{3})*(?:\.\d+)?", text.replace(",", "")):
            break
        # Tally qty+unit / accounting negatives: "1,344 NOs", "(-)232 NOs".
        if parse_number(text) is not None:
            break
        if re.fullmatch(r"\d{1,2}/\d{2,4}", text):
            break
        # Packing (75 G / 60 ML / 60'S) and Last P.Bill Date stay in their
        # columns. Joining them into Particular drops pack and keeps the date.
        if re.fullmatch(
            r"(?i)\d{1,2}[/.-](?:[A-Za-z]{3}|\d{1,2})[/.-]\d{2,4}",
            text,
        ):
            break
        if re.fullmatch(
            r"(?i)\d+(?:\.\d+)?\s*(?:'s|s|gm|gms|g|mg|ml|kg|ltr|lt|l|tab|cap|pcs|pc|nos|no)"
            r"|\d+\s*[xX]\s*\d+",
            text,
        ):
            break
        if re.fullmatch(r"-+", text) or _is_printed_dash_qty(text):
            break
        if re.search(r"[A-Za-z]", text):
            leading_idx.append(i)
            continue
        break
    if len(leading_idx) < 2:
        return tokens
    parts = [str(tokens[i].get("text") or "").strip() for i in leading_idx]
    if not any(len(p) >= 3 and not _LOT_SKIP_ALPHA.fullmatch(p) for p in parts):
        return tokens
    name = re.sub(r"\s+", " ", " ".join(parts)).strip()
    if not name or _is_total_row_name(name) or _is_sheet_total_name(name):
        return tokens
    first = leading_idx[0]
    skip = set(leading_idx[1:])
    joined = dict(tokens[first])
    joined["text"] = name
    out: List[Dict[str, Any]] = []
    for i, tok in enumerate(tokens):
        if i == first:
            out.append(joined)
        elif i in skip:
            continue
        elif isinstance(tok, dict):
            out.append(dict(tok))
    for i, tok in enumerate(out):
        tok["col_index"] = i
    logger.info("STOCK_PDF_WORDS_SPLIT_PARTICULAR joined=%s", name[:48])
    return out


def _recover_split_particular_name(
    tokens: List[Dict[str, Any]], item: Dict[str, Any]
) -> bool:
    """Fallback: set product_name from leading alpha tokens after assign."""
    if not _pdf_words_split_particular_enabled():
        return False
    from services.stock_header_resolver import parse_number

    existing = str(item.get("product_name") or "").strip()
    if existing and re.search(r"[A-Za-z]", existing):
        return False
    leading: List[str] = []
    seen_name = False
    for tok in tokens or []:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        if not text:
            continue
        # Skip leading row serial (No column) before the product title.
        if not seen_name and re.fullmatch(r"\d{1,3}", text):
            continue
        if re.fullmatch(r"-?\d+(?:,\d{3})*(?:\.\d+)?", text.replace(",", "")):
            break
        if parse_number(text) is not None:
            break
        if re.fullmatch(r"\d{1,2}/\d{2,4}", text):
            break
        if re.fullmatch(r"-+", text):
            break
        if re.search(r"[A-Za-z]", text):
            leading.append(text)
            seen_name = True
            continue
        break
    if not leading:
        return False
    if not any(len(w) >= 3 and not _LOT_SKIP_ALPHA.fullmatch(w) for w in leading):
        return False
    name = re.sub(r"\s+", " ", " ".join(leading)).strip()
    if not name or _is_total_row_name(name) or _is_sheet_total_name(name):
        return False
    item["product_name"] = name
    # Pack often sits right after MRP when name/pack were ambiguous.
    if not str(item.get("packing") or "").strip():
        from services.stock_header_resolver import _unit_pack_token

        for tok in tokens or []:
            if not isinstance(tok, dict):
                continue
            text = str(tok.get("text") or "").strip()
            if text and _unit_pack_token(text):
                item["packing"] = text
                break
    logger.info("STOCK_PDF_WORDS_SPLIT_PARTICULAR name=%s", name[:48])
    return True


def _item_has_stock_figures(item: Dict[str, Any]) -> bool:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    for key in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_value",
        "closing_value",
        "opening_value",
    ):
        if item.get(key) not in (None, ""):
            return True
        if extra.get(key) not in (None, ""):
            return True
    return False


def _sum_stock_fields(prev: Dict[str, Any], lot: Dict[str, Any], key: str) -> None:
    """Add lot[key] into prev[key] when either side has a printed number."""
    extra_prev = prev.setdefault("extra", {})
    if not isinstance(extra_prev, dict):
        extra_prev = {}
        prev["extra"] = extra_prev
    extra_lot = lot.get("extra") if isinstance(lot.get("extra"), dict) else {}

    def _read(src: Dict[str, Any], ex: Dict[str, Any]) -> Optional[float]:
        val = src.get(key)
        if val in (None, ""):
            val = ex.get(key)
        if val in (None, ""):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    a = _read(prev, extra_prev)
    b = _read(lot, extra_lot)
    if a is None and b is None:
        return
    total = float(a or 0.0) + float(b or 0.0)
    if key in prev or key in {
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_value",
        "closing_value",
    }:
        prev[key] = total
    if key in extra_prev or key in {
        "opening_value",
        "receipts_value",
        "sales_value",
        "closing_value",
    }:
        extra_prev[key] = total
    fs = extra_prev.get("field_source")
    if isinstance(fs, dict):
        fs.pop(key, None)


def _merge_nameless_lot_into_prev(
    prev: Dict[str, Any],
    lot: Dict[str, Any],
    tokens: List[Dict[str, Any]],
) -> bool:
    """Sum a nameless Op/Sl/Cl lot line into the previous product row."""
    if not _pdf_words_lot_continuation_enabled():
        return False
    if not _item_has_stock_figures(lot):
        return False
    prev_name = str(prev.get("product_name") or "").strip()
    if not prev_name or not re.search(r"[A-Za-z]", prev_name):
        return False
    if _is_total_row_name(prev_name) or _is_sheet_total_name(prev_name):
        return False
    # Nameless money footer under qty headers is never a lot continuation.
    try:
        from services.stock_native_tables import _is_nameless_money_footer_tokens

        if _is_nameless_money_footer_tokens(tokens):
            logger.info(
                "STOCK_PDF_WORDS_LOT_CONTINUATION skip=money_footer prev=%s",
                prev_name[:40],
            )
            return False
    except Exception:
        pass
    # Reject rows that still carry alphabetic product fragments.
    for tok in tokens or []:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        if not text or _LOT_SKIP_ALPHA.fullmatch(text):
            continue
        if re.search(r"[A-Za-z]{3,}", text) and not re.fullmatch(
            r"-?\d+(?:,\d{3})*(?:\.\d+)?", text.replace(",", "")
        ):
            # Looks like a product / banner fragment, not a pure lot line.
            if not re.fullmatch(r"\d{6,}", text):  # batch codes ok
                if not re.fullmatch(r"[A-Za-z]?\d{5,}", text):
                    return False
    for key in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_value",
        "closing_value",
        "opening_value",
        "receipts_value",
    ):
        _sum_stock_fields(prev, lot, key)
    # Keep first packing/batch; do not overwrite with lot "I".
    flags = list((prev.get("extra") or {}).get("flags") or [])
    if "LOT_CONTINUATION_MERGED" not in flags:
        flags.append("LOT_CONTINUATION_MERGED")
    prev.setdefault("extra", {})["flags"] = flags
    logger.info(
        "STOCK_PDF_WORDS_LOT_CONTINUATION prev=%s op=%s is=%s cq=%s cv=%s",
        prev_name[:40],
        prev.get("opening_qty"),
        prev.get("sales_qty"),
        prev.get("closing_qty"),
        prev.get("closing_value"),
    )
    return True


def build_items_from_pdf_page_results(
    page_results: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Build line items across multi-page PDF native results."""
    from services.stock_native_tables import resolver_ready

    items: List[Dict[str, Any]] = []
    company_slot: List[Optional[str]] = [None]
    for page in page_results or []:
        rows = page.get("data_rows") or []
        if page.get("structural"):
            items.extend(
                build_line_items_from_tokens(
                    [], rows, current_company=company_slot
                )
            )
            continue
        header = page.get("header_cells") or []
        ready = resolver_ready(header)
        if not ready.get("resolved"):
            # Treat as structural if header present but unusable.
            tagged = []
            for tokens in rows:
                row = [dict(t) for t in tokens]
                if row:
                    row[0] = dict(row[0])
                    row[0]["_structural"] = True
                tagged.append(row)
            items.extend(
                build_line_items_from_tokens(
                    [], tagged, current_company=company_slot
                )
            )
            continue
        items.extend(
            build_line_items_from_tokens(
                ready.get("columns") or [],
                rows,
                current_company=company_slot,
            )
        )
    return items


def _valid_ratio(items: List[Dict[str, Any]]) -> float:
    from services.stock_row_classifier import classify_result

    classified = classify_result({"line_items": items})
    try:
        return float(classified.get("valid_ratio") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _field_diff_counts(
    old_items: List[Dict[str, Any]],
    new_items: List[Dict[str, Any]],
) -> Dict[str, int]:
    qty_fields = (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    )
    old_by = {_row_key(i): i for i in old_items if isinstance(i, dict)}
    new_by = {_row_key(i): i for i in new_items if isinstance(i, dict)}
    counts: Dict[str, int] = {}
    matched = 0
    for key, old in old_by.items():
        new = new_by.get(key)
        if new is None:
            continue
        matched += 1
        for field in qty_fields:
            ov = old.get(field)
            nv = new.get(field)
            try:
                same = (
                    ov is None and nv is None
                ) or (
                    ov is not None
                    and nv is not None
                    and abs(float(ov) - float(nv)) < 0.051
                )
            except (TypeError, ValueError):
                same = str(ov) == str(nv)
            if not same:
                counts[field] = counts.get(field, 0) + 1
    counts["_matched"] = matched
    return counts


def compare_and_maybe_apply(
    old_result: Dict[str, Any],
    *,
    input_type: str,
    parser: str,
    header_cells: Optional[List[Dict[str, Any]]] = None,
    token_rows: Optional[List[List[Dict[str, Any]]]] = None,
    request_id: str = "-",
    new_items_override: Optional[List[Dict[str, Any]]] = None,
    pages_total: Optional[int] = None,
    pages_resolved: Optional[int] = None,
) -> Dict[str, Any]:
    """Shadow or on-mode native resolver pass. Never calls Gemini."""
    mode = stock_native_resolver_mode()
    if mode == "off" or not isinstance(old_result, dict):
        return old_result

    from services.stock_native_tables import resolver_ready

    header_cells = header_cells or []
    token_rows = token_rows or []
    ready = resolver_ready(header_cells) if header_cells else {
        "resolved": bool(new_items_override),
        "columns": [],
        "errors": [] if new_items_override else ["NO_HEADER"],
    }
    resolved = bool(ready.get("resolved")) or bool(new_items_override)
    errors = ready.get("errors") or []
    error_codes = [
        e.get("code") if isinstance(e, dict) else str(e) for e in errors
    ]
    new_items: List[Dict[str, Any]] = []
    if new_items_override is not None:
        new_items = list(new_items_override)
        resolved = bool(new_items) or resolved
    elif ready.get("resolved"):
        new_items = build_line_items_from_tokens(
            ready.get("columns") or [], token_rows
        )

    old_items = [
        i for i in (old_result.get("line_items") or []) if isinstance(i, dict)
    ]
    old_ratio = _valid_ratio(old_items)
    new_ratio = _valid_ratio(new_items) if new_items else 0.0
    diffs = _field_diff_counts(old_items, new_items)
    matched = int(diffs.pop("_matched", 0))
    coverage = native_row_coverage(old_items, new_items)

    page_bits = ""
    page_args: List[Any] = []
    if pages_total is not None:
        page_bits = " pages_total=%s pages_resolved=%s"
        page_args = [pages_total, pages_resolved if pages_resolved is not None else 0]

    logger.info(
        "NATIVE_RESOLVER_SHADOW request_id=%s input_type=%s parser=%s "
        "resolved=%s errors=%s rows_old=%s rows_new=%s matched=%s "
        "field_diffs=%s old_valid_ratio=%s new_valid_ratio=%s coverage=%s"
        + page_bits,
        request_id,
        input_type,
        parser or "-",
        str(resolved).lower(),
        json.dumps(error_codes),
        len(old_items),
        len(new_items),
        matched,
        json.dumps(diffs, sort_keys=True),
        round(old_ratio, 4),
        round(new_ratio, 4),
        round(coverage, 4),
        *page_args,
    )

    if mode != "on":
        return old_result

    # On mode: coverage first (same rule as Phase 1 OCR-vs-Gemini pick).
    if coverage < 0.90:
        if new_items:
            extra = old_result.setdefault("totals", {}).setdefault("extra", {})
            if isinstance(extra, dict):
                extra["native_resolver_candidates"] = new_items
                extra["native_resolver_picked"] = "old"
                extra["native_resolver_coverage"] = round(coverage, 4)
        logger.info(
            "NATIVE_RESOLVER_PICK request_id=%s picked=old reason=LOW_ROW_COVERAGE "
            "coverage=%s input_type=%s parser=%s resolved=%s "
            "old_valid_ratio=%s new_valid_ratio=%s rows_old=%s rows_new=%s",
            request_id,
            round(coverage, 4),
            input_type,
            parser or "-",
            str(resolved).lower(),
            round(old_ratio, 4),
            round(new_ratio, 4),
            len(old_items),
            len(new_items),
        )
        return old_result

    pick_new = resolved and new_items and new_ratio >= old_ratio
    logger.info(
        "NATIVE_RESOLVER_PICK request_id=%s picked=%s input_type=%s parser=%s "
        "resolved=%s old_valid_ratio=%s new_valid_ratio=%s rows_old=%s rows_new=%s "
        "coverage=%s",
        request_id,
        "new" if pick_new else "old",
        input_type,
        parser or "-",
        str(resolved).lower(),
        round(old_ratio, 4),
        round(new_ratio, 4),
        len(old_items),
        len(new_items),
        round(coverage, 4),
    )
    if pick_new:
        out = dict(old_result)
        out["line_items"] = new_items
        extra = out.setdefault("totals", {}).setdefault("extra", {})
        if isinstance(extra, dict):
            extra["extraction_method"] = (
                str(extra.get("extraction_method") or parser or "native")
                + "+native_resolver"
            )
            extra["native_resolver_picked"] = "new"
            extra["native_resolver_coverage"] = round(coverage, 4)
        return out

    # Keep old; attach resolver rows as candidates on the statement.
    if new_items:
        extra = old_result.setdefault("totals", {}).setdefault("extra", {})
        if isinstance(extra, dict):
            extra["native_resolver_candidates"] = new_items
            extra["native_resolver_picked"] = "old"
            extra["native_resolver_coverage"] = round(coverage, 4)
    return old_result


def run_native_pass_from_sheet(
    old_result: Dict[str, Any],
    rows: List[List[Any]],
    *,
    input_type: str = "spreadsheet",
    parser: str = "xls",
    request_id: str = "-",
) -> Dict[str, Any]:
    if stock_native_resolver_mode() == "off":
        return old_result
    from services.stock_native_tables import from_sheet, sheet_data_rows_to_tokens

    blocks = from_sheet(rows)
    if not blocks:
        logger.info(
            "NATIVE_RESOLVER_SHADOW request_id=%s input_type=%s parser=%s "
            "resolved=false errors=[\"NO_HEADER\"] rows_old=%s rows_new=0 "
            "matched=0 field_diffs={} old_valid_ratio=%s new_valid_ratio=0",
            request_id,
            input_type,
            parser,
            len(old_result.get("line_items") or []),
            round(_valid_ratio(old_result.get("line_items") or []), 4),
        )
        return old_result
    block = blocks[0]
    tokens = sheet_data_rows_to_tokens(block.get("data_rows") or [])
    return compare_and_maybe_apply(
        old_result,
        input_type=input_type,
        parser=parser,
        header_cells=block.get("header_cells") or [],
        token_rows=tokens,
        request_id=request_id,
    )


def run_native_pass_from_text(
    old_result: Dict[str, Any],
    lines: List[str],
    *,
    column_plan: Optional[Dict[str, Any]] = None,
    input_type: str = "text",
    parser: str = "txt",
    request_id: str = "-",
) -> Dict[str, Any]:
    if stock_native_resolver_mode() == "off":
        return old_result
    from services.stock_native_tables import from_fixed_width, from_text_header

    if column_plan:
        built = from_fixed_width(lines, column_plan)
    else:
        built = from_text_header(lines)
    return compare_and_maybe_apply(
        old_result,
        input_type=input_type,
        parser=parser,
        header_cells=built.get("header_cells") or [],
        token_rows=built.get("data_rows") or [],
        request_id=request_id,
    )


_NUM_TOKEN = re.compile(r"^-?\d[\d,]*(?:\.\d+)?$")
_AMOUNT_GRAND = re.compile(r"(?i)amount\s+grand\s+total")
_TOTAL_LABEL = re.compile(
    r"(?i)^(qty|amount|amt)\s+(grand\s+)?total\b"
)
_SKIP_CONTINUATION = re.compile(
    r"(?i)^(for\b|authorised\b|authorized\b|page\b|\d+\s*/\s*\d+$|"
    r"[\*\-#\s]*near\s+expiry|[\*\-#\s]*scheme\s+on\s+product)"
)


def _free_column_layout(columns: List[Dict[str, Any]]) -> bool:
    canons = {str(c.get("canonical") or "") for c in columns}
    return {
        "purchase_qty",
        "free_in_qty",
        "sales_qty",
        "free_out_qty",
        "closing_qty",
        "closing_value",
    } <= canons


def _expand_glued_numbers(tokens: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    from services.stock_native_tables import _join_split_decimal_tokens

    tokens = _join_split_decimal_tokens(list(tokens or []))
    out: List[Dict[str, Any]] = []
    for tok in tokens:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        parts = text.split()
        if (
            len(parts) == 2
            and _NUM_TOKEN.match(parts[0].replace(" ", ""))
            and _NUM_TOKEN.match(parts[1].replace(" ", ""))
        ):
            for part in parts:
                nxt = dict(tok)
                nxt["text"] = part
                nxt.pop("x", None)
                out.append(nxt)
        else:
            out.append(dict(tok))
    return out


def _align_token_indexes(
    tokens: List[Dict[str, Any]], width: int
) -> List[Dict[str, Any]]:
    if width <= 0 or len(tokens) != width:
        return tokens
    aligned: List[Dict[str, Any]] = []
    for idx, tok in enumerate(tokens):
        nxt = dict(tok)
        nxt.pop("x", None)
        nxt["col_index"] = idx
        aligned.append(nxt)
    return aligned


def _align_by_header_x(
    tokens: List[Dict[str, Any]], header_cells: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Use column order when each token's x sits on header column i.

    Trailing Rate / Amt cells are often blank. Nearest-centre assignment then
    spills the last printed qty into closing because an ignored Shortage column
    is not a band. Left-align only when x already agrees with column order.
    """
    width = len(header_cells)
    if not tokens or not width or len(tokens) > width:
        return tokens
    if len(tokens) == width:
        return _align_token_indexes(tokens, width)
    centers: List[Optional[float]] = []
    for cell in header_cells:
        raw = cell.get("x_center")
        if raw is None:
            return tokens
        centers.append(float(raw))
    if any(tok.get("x") is None for tok in tokens):
        return tokens
    for idx, tok in enumerate(tokens):
        x = float(tok.get("x"))
        nearest = min(range(width), key=lambda j: abs(float(centers[j]) - x))
        if nearest != idx:
            return tokens
    aligned: List[Dict[str, Any]] = []
    for idx, tok in enumerate(tokens):
        nxt = dict(tok)
        nxt.pop("x", None)
        nxt["col_index"] = idx
        aligned.append(nxt)
    return aligned


def _row_label(tokens: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    for tok in tokens:
        text = str(tok.get("text") or "").strip()
        if not text:
            continue
        if _NUM_TOKEN.match(text.replace(",", "")):
            break
        parts.append(text)
    return " ".join(parts).strip()


def _row_numbers(tokens: List[Dict[str, Any]]) -> List[str]:
    nums: List[str] = []
    for tok in tokens:
        text = str(tok.get("text") or "").strip().replace(",", "")
        if _NUM_TOKEN.match(text):
            nums.append(text)
    return nums


def items_from_free_column_rows(
    header_cells: List[Dict[str, Any]],
    data_rows: List[List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """Map word rows whose header has Purchase Free and Sales Free.

    Returns None when that column set is not printed. Does not invent qtys.
    """
    from services.stock_native_tables import is_software_price_ad_name, resolver_ready

    ready = resolver_ready(header_cells)
    columns = list(ready.get("columns") or [])
    if not ready.get("resolved") or not _free_column_layout(columns):
        return None
    width = len(header_cells)
    items: List[Dict[str, Any]] = []
    closing_total: Optional[float] = None
    for raw in data_rows or []:
        tokens = _expand_glued_numbers(list(raw or []))
        if not tokens:
            continue
        label = _row_label(tokens)
        numbers = _row_numbers(tokens)
        if is_software_price_ad_name(label):
            logger.info("STOCK_SOFTWARE_AD_SKIP name=%s", label[:80])
            continue
        if label and _TOTAL_LABEL.search(label):
            if _AMOUNT_GRAND.search(label) and numbers:
                from services.stock_header_resolver import parse_number

                closing_total = parse_number(numbers[-1])
            continue
        if not numbers:
            if (
                items
                and label
                and not _SKIP_CONTINUATION.search(label)
                and "opening" not in label.lower()
            ):
                prev = str(items[-1].get("product_name") or "").strip()
                items[-1]["product_name"] = (prev + " " + label).strip()
            continue
        # Keep token x when stamping col_index — dropping x makes particular/pack
        # join swallow PACK into product_name and shift OPENING→pack.
        if len(tokens) == width:
            aligned = []
            for idx, tok in enumerate(tokens):
                nxt = dict(tok)
                nxt["col_index"] = idx
                aligned.append(nxt)
        else:
            aligned = _align_by_header_x(tokens, header_cells)
        built = build_line_items_from_tokens(columns, [aligned])
        if not built:
            continue
        item = built[0]
        name = str(item.get("product_name") or "").strip()
        if is_software_price_ad_name(name):
            logger.info("STOCK_SOFTWARE_AD_SKIP name=%s", name[:80])
            continue
        if not name or _TOTAL_LABEL.search(name) or _is_total_row_name(name):
            logger.info("STOCK_PDF_WORDS_TOTAL_SKIP name=%s", name or label)
            continue
        items.append(item)
    if len(items) < 3:
        return None
    return {"line_items": items, "closing_value": closing_total}


_ISSUE_LAYOUT = frozenset(
    {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    }
)
_HEADER_TOKEN = re.compile(
    r"(?i)^(product|pack|packing|opening|receipt|issue|i/?free|sales|amount|"
    r"closing|division|qty|value|rate|stock|name)$"
)


def _join_wrapped_name(parts: List[str]) -> str:
    """Join a product name split across lines without inventing words.

    A broken token such as ``60TA`` + ``B)`` or ``20`` + ``0ML)`` is glued.
    Separate words stay separated.
    """
    out = ""
    for part in parts:
        piece = str(part or "").strip()
        if not piece:
            continue
        if not out:
            out = piece
            continue
        glue = False
        if piece in {")", ")"} or re.fullmatch(r"[A-Za-z]\)?", piece):
            glue = True
        elif out.endswith("(") or piece.startswith(")"):
            glue = True
        elif out[-1:].isdigit() and piece[:1].isdigit():
            glue = True
        elif "(" in out and out.count("(") > out.count(")") and piece.endswith(")"):
            glue = True
        out = out + piece if glue else out + " " + piece
    return re.sub(r"\s+", " ", out).strip()


def _qty_value_grid_skips_receipt_issue() -> bool:
    """STOCK_PDF_QTY_VALUE_SKIP_RECEIPT_ISSUE — default ON.

    OPENING STOCK/VALUE + RECEIVE QUANT/VALUE grids already cluster as
    complete rows. The wrapped-name Receipt/Issue reader would steal packing
    digits as opening_qty and glue a TOTAL footer onto the last product.
    """
    return os.getenv(
        "STOCK_PDF_QTY_VALUE_SKIP_RECEIPT_ISSUE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _issue_column_layout(columns: List[Dict[str, Any]]) -> bool:
    canons = {str(c.get("canonical") or "") for c in columns}
    if not (_ISSUE_LAYOUT <= canons):
        return False
    # Qty+value pair headers are not the wrapped-name Receipt/Issue layout.
    if _qty_value_grid_skips_receipt_issue() and {
        "opening_value",
        "purchase_value",
    } <= canons:
        logger.info("STOCK_PDF_WORDS_RECEIPT_ISSUE skip=qty_value_grid")
        return False
    # Require printed Receipt/Issue labels. Op.Qnt / Pur.Qnt / Sl.Qnt / Cl.Qnt
    # sheets share the same canons but must use resolved word columns instead.
    blob = " ".join(str(c.get("header_text") or "") for c in columns)
    if not re.search(r"\breceipt|\bissue\b", blob, re.I):
        logger.info(
            "STOCK_PDF_WORDS_RECEIPT_ISSUE skip=no_receipt_issue_header"
        )
        return False
    return True


def _page_rows_have_aligned_qty_value(page_results: List[Dict[str, Any]]) -> bool:
    """True when most clustered word rows already carry a full qty/value set."""
    from services.stock_header_resolver import parse_number

    rows: List[List[Dict[str, Any]]] = []
    for page in page_results or []:
        rows.extend(page.get("data_rows") or [])
    if len(rows) < 3:
        return False
    rich = 0
    for tokens in rows:
        nums = 0
        for tok in tokens:
            if not isinstance(tok, dict):
                continue
            if parse_number(str(tok.get("text") or "")) is not None:
                nums += 1
        if nums >= 6:
            rich += 1
    return rich >= max(3, int(0.6 * len(rows)))


def _band_for_x(x: float, bands: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not bands:
        return None
    centers = [
        (float(b.get("x0") or 0) + float(b.get("x1") or 0)) / 2.0 for b in bands
    ]
    idx = 0
    for i in range(len(centers) - 1):
        edge = (centers[i] + centers[i + 1]) / 2.0
        if x >= edge:
            idx = i + 1
        else:
            break
    return bands[idx]


def _leading_number(text: str) -> Optional[float]:
    from services.stock_header_resolver import parse_number

    raw = str(text or "").strip()
    number = parse_number(raw)
    if number is not None:
        return number
    match = re.match(r"^(-?\d[\d,]*(?:\.\d+)?)\b", raw)
    if not match:
        return None
    return parse_number(match.group(1))


def _line_band_texts(
    words: List[Dict[str, Any]], bands: List[Dict[str, Any]]
) -> Dict[str, List[str]]:
    grouped: Dict[str, List[str]] = {}
    ordered = sorted(words, key=lambda w: float(w.get("x0") or 0))
    for word in ordered:
        text = str(word.get("text") or "").strip()
        if not text:
            continue
        x = (float(word.get("x0") or 0) + float(word.get("x1") or 0)) / 2.0
        band = _band_for_x(x, bands)
        if not band:
            continue
        canon = str(band.get("canonical") or "")
        if not canon or canon == "ignore":
            continue
        grouped.setdefault(canon, []).append(text)
    return grouped


def items_from_receipt_issue_pages(
    pdf: Any, page_results: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Opening / Receipt / Issue / Sales Amount / Closing Amount word columns.

    Wrapped product names are joined from the product column. Division text
    is not part of the name. Printed negatives stay printed.
    """
    from services.stock_native_tables import resolver_ready

    bands: List[Dict[str, Any]] = []
    for page in page_results or []:
        header = page.get("header_cells") or []
        ready = resolver_ready(header)
        columns = list(ready.get("columns") or [])
        if not ready.get("resolved") or not _issue_column_layout(columns):
            continue
        by_idx = {int(c.get("col_index") or 0): c for c in columns}
        built: List[Dict[str, Any]] = []
        for cell in header:
            col = by_idx.get(int(cell.get("col_index") or 0))
            if not col or cell.get("x0") is None:
                continue
            built.append(
                {
                    "canonical": col.get("canonical"),
                    "x0": float(cell.get("x0") or 0),
                    "x1": float(cell.get("x1") or 0),
                }
            )
        if built:
            built.sort(key=lambda b: (b["x0"] + b["x1"]) / 2.0)
            bands = built
            break
    if not bands:
        return None

    lines: List[Dict[str, Any]] = []
    for page_index, page in enumerate(getattr(pdf, "pages", []) or []):
        try:
            words = page.extract_words(keep_blank_chars=False, use_text_flow=False) or []
        except Exception:
            words = []
        ordered = sorted(words, key=lambda w: (float(w.get("top") or 0), float(w.get("x0") or 0)))
        for word in ordered:
            top = float(word.get("top") or 0)
            if lines and abs(top - float(lines[-1]["top"])) <= 2.2:
                lines[-1]["words"].append(word)
            else:
                lines.append({"top": top, "page": page_index, "words": [word]})

    header_tops = []
    for line in lines:
        blob = " ".join(str(w.get("text") or "") for w in line["words"])
        if re.search(r"\bOpening\b", blob) and re.search(
            r"\b(?:Product|Name)\b", blob
        ):
            header_tops.append(float(line["top"]))

    anchors: List[Dict[str, Any]] = []
    for line in lines:
        grouped = _line_band_texts(line["words"], bands)
        opening_bits = grouped.get("opening_qty") or []
        opening = next(
            (n for n in (_leading_number(bit) for bit in opening_bits) if n is not None),
            None,
        )
        if opening is None:
            continue
        anchors.append({"top": float(line["top"]), "page": line["page"], "grouped": grouped, "opening": opening})

    if len(anchors) < 3:
        return None

    items: List[Dict[str, Any]] = []
    closing_total: Optional[float] = None
    sales_total: Optional[float] = None
    for index, anchor in enumerate(anchors):
        prev_top = (
            float(anchors[index - 1]["top"])
            if index and anchors[index - 1]["page"] == anchor["page"]
            else float(anchor["top"]) - 28.0
        )
        next_top = (
            float(anchors[index + 1]["top"])
            if index + 1 < len(anchors) and anchors[index + 1]["page"] == anchor["page"]
            else float(anchor["top"]) + 28.0
        )
        if index == 0 or anchors[index - 1]["page"] != anchor["page"]:
            page_headers = [t for t in header_tops if t < float(anchor["top"])]
            if page_headers:
                prev_top = max(page_headers)
        lo = (prev_top + float(anchor["top"])) / 2.0
        hi = (float(anchor["top"]) + next_top) / 2.0
        name_parts: List[str] = []
        pack_parts: List[str] = []
        for line in lines:
            if line["page"] != anchor["page"]:
                continue
            top = float(line["top"])
            if top < lo or top > hi:
                continue
            grouped = _line_band_texts(line["words"], bands)
            for text in grouped.get("product_name") or []:
                if _HEADER_TOKEN.match(text.strip()):
                    continue
                name_parts.append(text)
            for text in grouped.get("pack") or []:
                if _HEADER_TOKEN.match(text.strip()):
                    continue
                pack_parts.append(text)
        name = _join_wrapped_name(name_parts)
        pack = re.sub(r"\s+", " ", " ".join(pack_parts)).strip()
        grouped = anchor["grouped"]

        def _band_number(canon: str) -> Optional[float]:
            for bit in grouped.get(canon) or []:
                number = _leading_number(bit)
                if number is not None:
                    return number
            return None

        if (
            not re.search(r"[A-Za-z]", name)
            or _is_total_row_name(name)
            or _TOTAL_LABEL.search(name)
        ):
            closing_total = _band_number("closing_value")
            sales_total = _band_number("sales_value")
            logger.info("STOCK_PDF_WORDS_TOTAL_SKIP name=%s", name)
            continue
        item = _empty_line_item()
        item["product_name"] = name
        item["packing"] = pack or None
        item["opening_qty"] = anchor["opening"]
        item["receipts_qty"] = _band_number("purchase_qty")
        item["sales_qty"] = _band_number("sales_qty")
        item["sales_value"] = _band_number("sales_value")
        item["closing_qty"] = _band_number("closing_qty")
        item["closing_value"] = _band_number("closing_value")
        free_out = _band_number("free_out_qty")
        if free_out is not None:
            item["extra"]["free_out_qty"] = free_out
        items.append(item)
    if len(items) < 3:
        return None
    return {
        "line_items": items,
        "closing_value": closing_total,
        "sales_value": sales_total,
    }


_LMS_QTY_LAYOUT = frozenset(
    {
        "opening_qty",
        "purchase_qty",
        "lms",
        "sales_qty",
        "closing_qty",
    }
)
_DASH_CELL = {"-", "--", "—", "–"}


def _is_printed_dash_qty(text: Any) -> bool:
    """True when the cell is only dash glyphs (printed zero, including ——)."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return raw in _DASH_QTY_ZERO or bool(_PRINTED_DASH_QTY_RE.fullmatch(raw))


def _lms_qty_layout(columns: List[Dict[str, Any]]) -> bool:
    canons = {str(c.get("canonical") or "") for c in columns}
    if not _LMS_QTY_LAYOUT <= canons:
        return False
    if canons & {"free_in_qty", "free_out_qty"}:
        return False
    return True


def _lms_qty_value_guard_on() -> bool:
    return os.getenv("STOCK_PDF_WORDS_LMS_QTY_VALUE_GUARD", "true").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }


def _lms_whole_qty(number: float) -> bool:
    return number >= -0.001 and abs(number - int(number)) <= 0.001


def _lms_money_token(number: float, text: str) -> bool:
    raw = str(text or "").strip()
    if re.search(r",\d{3}", raw):
        return True
    if abs(number - int(number)) > 0.001 and abs(number) >= 1.0:
        return True
    return abs(number) >= 500.0


def _lms_rate_not_pack(text: str) -> bool:
    """True when the token left of Opening is a unit rate (87.62 / 160), not 75GM."""
    raw = str(text or "").strip()
    if not raw or re.search(r"[A-Za-z]", raw):
        return False
    from services.stock_header_resolver import parse_number

    number = parse_number(raw.replace(",", ""))
    if number is None:
        return False
    return abs(number) >= 1.0


def _lms_small_qty(number: float) -> bool:
    return _lms_whole_qty(number) and 0 <= abs(number) < 500.0


def _lms_band_x(bands: List[Dict[str, Any]], canon: str) -> Optional[float]:
    for band in bands:
        if str(band.get("canonical") or "") == canon:
            return float(band["x_center"])
    return None


def _lms_rightmost_small(
    side: List[Tuple[float, float]], left_x: float, right_x: float
) -> Optional[float]:
    cands = [
        (x, n) for x, n in side if left_x < x < right_x and _lms_small_qty(n)
    ]
    if not cands:
        return None
    return max(cands, key=lambda item: item[0])[1]


def _lms_steal_tot_from_ignore(
    nums: Dict[str, float],
    side: List[Tuple[float, float]],
    bands: List[Dict[str, Any]],
) -> None:
    """Pharmacy / Cl-city sit left of Tot Sales / Tot Closing and eat the tot qty.

    Re-slot the rightmost printed small qty in that ignore band onto the tot
    column; money already on the tot column moves to the paired value field.
    """
    if not side or not _lms_qty_value_guard_on():
        return
    sales_x = _lms_band_x(bands, "sales_qty") or _lms_band_x(bands, "sales_value")
    if sales_x is not None:
        prev_xs = [
            x
            for x in (
                _lms_band_x(bands, "purchase_qty"),
                _lms_band_x(bands, "lms"),
                _lms_band_x(bands, "opening_qty"),
            )
            if x is not None and x < sales_x
        ]
        prev_x = max(prev_xs) if prev_xs else 0.0
        sq = nums.get("sales_qty")
        sv = nums.get("sales_value")
        sq_missing = sq is None or abs(float(sq)) < 0.001
        sq_money = sq is not None and _lms_money_token(float(sq), str(sq))
        sv_money = sv is not None and _lms_money_token(float(sv), str(sv))
        if (sq_missing and sv_money) or sq_money:
            stolen = _lms_rightmost_small(side, prev_x, sales_x)
            if stolen is not None:
                if sq_money and "sales_value" not in nums:
                    nums["sales_value"] = float(sq)
                nums["sales_qty"] = stolen
                logger.info(
                    "STOCK_PDF_WORDS_LMS_IGNORE_STEAL sales_qty=%s "
                    "sales_value=%s",
                    stolen,
                    nums.get("sales_value"),
                )
    closing_x = _lms_band_x(bands, "closing_qty")
    if closing_x is not None:
        prev_xs = [
            x
            for x in (
                _lms_band_x(bands, "sales_value"),
                _lms_band_x(bands, "sales_qty"),
            )
            if x is not None and x < closing_x
        ]
        prev_x = max(prev_xs) if prev_xs else sales_x or 0.0
        cq = nums.get("closing_qty")
        cq_missing = cq is None
        cq_money = cq is not None and _lms_money_token(float(cq), str(cq))
        if cq_missing or cq_money:
            stolen = _lms_rightmost_small(side, prev_x, closing_x)
            if stolen is not None:
                if cq_money and "closing_value" not in nums:
                    nums["closing_value"] = float(cq)
                nums["closing_qty"] = stolen
                logger.info(
                    "STOCK_PDF_WORDS_LMS_IGNORE_STEAL closing_qty=%s "
                    "closing_value=%s",
                    stolen,
                    nums.get("closing_value"),
                )


_PACK_WORD = re.compile(r"(?i)^\d[\w.'/-]*[A-Za-z][\w.'/-]*$")


def _lms_split_pack_from_name(name: str, pack: Optional[str]) -> Tuple[str, Optional[str]]:
    if pack or not name:
        return name, pack
    parts = name.split()
    if len(parts) >= 2 and _PACK_WORD.match(parts[-1]):
        return " ".join(parts[:-1]), parts[-1]
    return name, pack


_NEAR_EXPIRY_DETAIL_ROW = re.compile(
    r"(?P<name>[A-Za-z][A-Za-z0-9 .&'()/-]{1,}?)\s+"
    r"(?P<pack>\d+\s*(?:['’]?S\.?|ML|GM\.?S?|GMS\.?|G|L|TAB|CAP)[A-Za-z0-9.'/-]*)\s+"
    r"(?P<batch>#?[A-Za-z0-9-]+)\s+"
    r"(?P<mrp>\d+\.\d{2})\s+"
    r"(?P<rate>\d+\.\d{2})"
    r"(?:\s+(?P<prate>\d+\.\d{2}))?\s+"
    r"(?P<stock>\d+)\s+"
    r"(?P<expiry>\d{1,2}/\d{1,2}/\d{2,4})\s*$",
    re.I,
)


def _norm_product_key(name: Any) -> str:
    raw = re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
    return raw


def parse_near_expiry_detail_section(text: str) -> List[Dict[str, Any]]:
    """Parse PRODUCT/PACK/BATCH/MRP/... rows under NEAR EXPIRY DETAIL."""
    if not text or not re.search(r"(?i)near\s+expir", text):
        return []
    chunk = re.split(r"(?i)near\s+expir(?:y)?\s+detail[^\n]*", text, maxsplit=1)
    if len(chunk) < 2:
        return []
    body = chunk[1]
    details: List[Dict[str, Any]] = []
    for raw in body.splitlines():
        line = re.sub(r"\s+", " ", (raw or "").strip())
        if not line:
            continue
        if re.search(r"(?i)^(product|pack|batch|mrp|rate|stock|expir)\b", line):
            continue
        if re.search(r"(?i)^page\b|prepared\s+by|computer\s+generated", line):
            break
        m = _NEAR_EXPIRY_DETAIL_ROW.match(line)
        if not m:
            continue
        from services.stock_header_resolver import parse_number

        stock_n = parse_number(m.group("stock"))
        details.append(
            {
                "product_name": re.sub(r"\s+", " ", m.group("name")).strip(),
                "packing": re.sub(r"\s+", " ", m.group("pack")).strip(),
                "batch": m.group("batch").strip(),
                "mrp": parse_number(m.group("mrp")),
                "rate": parse_number(m.group("rate")),
                "p_rate": parse_number(m.group("prate")) if m.group("prate") else None,
                "stock_qty": float(stock_n) if stock_n is not None else None,
                "expiry_date": m.group("expiry").strip(),
            }
        )
    return details


def _near_expiry_detail_record(row: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a near-expiry batch row for JSON consumers."""
    batch = row.get("batch") or row.get("batch_no")
    return {
        "product_name": row.get("product_name"),
        "packing": row.get("packing"),
        "batch_no": batch,
        "batch": batch,
        "mrp": row.get("mrp"),
        "rate": row.get("rate"),
        "p_rate": row.get("p_rate"),
        "stock_qty": row.get("stock_qty"),
        "expiry_date": row.get("expiry_date"),
    }


def annotate_near_expiry_discrepancies(
    items: List[Dict[str, Any]], details: List[Dict[str, Any]]
) -> None:
    """Attach batch details and promote NEAREXP when the detail table has stock.

    Main-grid NEAREXP can print '-' while NEAR EXPIRY DETAIL still lists batches
    (e.g. Pilex Forte Tab main 0, detail stock 3). Prefer the detail sum on the
    line item and keep the printed main qty under near_expiry_qty_main.
    """
    if not items or not details:
        return
    from collections import defaultdict

    sums: Dict[str, float] = defaultdict(float)
    batches: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in details:
        if not isinstance(row, dict):
            continue
        key = _norm_product_key(row.get("product_name"))
        qty = row.get("stock_qty")
        if key and qty is not None:
            sums[key] += float(qty)
        if key:
            batches[key].append(_near_expiry_detail_record(row))
    for item in items:
        if not isinstance(item, dict):
            continue
        extra = item.setdefault("extra", {})
        if not isinstance(extra, dict):
            continue
        key = _norm_product_key(item.get("product_name"))
        if not key:
            continue
        detail_sum = None
        matched_key = None
        if key in sums:
            detail_sum = sums[key]
            matched_key = key
        else:
            for dkey, dval in sums.items():
                if key in dkey or dkey in key:
                    detail_sum = dval
                    matched_key = dkey
                    break
        if matched_key and batches.get(matched_key):
            extra["near_expiry_batches"] = list(batches[matched_key])
        if detail_sum is None:
            continue
        extra["near_expiry_detail_qty"] = detail_sum
        main = extra.get("near_expiry_qty")
        try:
            main_f = float(main) if main is not None else None
        except (TypeError, ValueError):
            main_f = None
        # Detail table is authoritative when main is blank/zero or disagrees.
        if main_f is None or abs(main_f) < 0.001:
            if main_f is not None:
                extra["near_expiry_qty_main"] = main_f
            extra["near_expiry_qty"] = detail_sum
            if main_f is not None and abs(detail_sum - main_f) > 0.01:
                extra["near_expiry_qty_discrepancy"] = True
            logger.info(
                "STOCK_NEAR_EXPIRY_FROM_DETAIL product=%s main=%s detail=%s",
                item.get("product_name"),
                main_f,
                detail_sum,
            )
        elif abs(detail_sum - main_f) > 0.01:
            extra["near_expiry_qty_discrepancy"] = True
            extra["near_expiry_qty_main"] = main_f
            # Keep printed main qty, but expose detail sum for reconciliation.
            logger.info(
                "STOCK_NEAR_EXPIRY_DISCREPANCY product=%s main=%s detail=%s",
                item.get("product_name"),
                main_f,
                detail_sum,
            )


def _money_footer_from_text_before_near_expiry(text: str) -> Dict[str, Optional[float]]:
    """LMS / Sales / Closing money totals printed just above NEAR EXPIRY DETAIL."""
    out: Dict[str, Optional[float]] = {
        "lms_value": None,
        "sales_value": None,
        "closing_value": None,
    }
    if not text:
        return out
    # Neo Soft Closing Amt grids print per-line money decimals — not LMS footers.
    if re.search(r"Stock\s+Statement\s+Report", text, re.I) and re.search(
        r"Closing\s*Amt|Closing\s*\n\s*Amt", text, re.I
    ):
        return out
    if not (
        re.search(r"(?i)near\s+expir(?:y)?\s+detail", text)
        or _is_stacked_lms_nearexp_layout(text)
    ):
        return out
    head = re.split(r"(?i)near\s+expir(?:y)?\s+detail", text, maxsplit=1)[0]
    from services.stock_header_resolver import parse_number

    amounts: List[float] = []
    for ln in head.splitlines():
        raw = (ln or "").strip().replace(",", "")
        if re.fullmatch(r"-?\d+\.\d{2}", raw):
            number = parse_number(raw)
            if number is not None and abs(number) >= 1.0:
                amounts.append(float(number))
    if len(amounts) >= 3:
        out["lms_value"] = amounts[-3]
        out["sales_value"] = amounts[-2]
        out["closing_value"] = amounts[-1]
    elif len(amounts) == 2:
        out["sales_value"] = amounts[-2]
        out["closing_value"] = amounts[-1]
    elif len(amounts) == 1:
        out["closing_value"] = amounts[-1]
    return out


def _is_stacked_lms_nearexp_layout(text: str) -> bool:
    """STOCK STATEMENT with OPENING/PURCHASE/LMS/SALES/CLOSING(/NEAREXP)."""
    if not text:
        return False
    head = "\n".join(ln for ln in text.splitlines()[:40] if ln.strip())
    if not re.search(r"(?i)\bopening\b", head):
        return False
    if not re.search(r"(?i)\bpurchase\b", head):
        return False
    if not re.search(r"(?i)\blms\b", head):
        return False
    if not re.search(r"(?i)\bsales\b", head):
        return False
    if not re.search(r"(?i)\bclosing\b", head):
        return False
    return True


def _stacked_lms_qty_token(text: str) -> Optional[float]:
    raw = (text or "").strip().replace(",", "")
    if _is_printed_dash_qty(raw) or raw == "":
        return 0.0
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", raw):
        return None
    from services.stock_header_resolver import parse_number

    return parse_number(raw)


def items_from_stacked_lms_nearexp_text(text: str) -> Optional[Dict[str, Any]]:
    """Fallback when words miss columns: stacked name/pack + 5–6 qty lines.

    Handles StockHDZ-style Himalaya Zeal STOCK STATEMENT pages where each
    field prints on its own line under OPENING/PURCHASE/LMS/SALES/CLOSING/NEAREXP.
    """
    if not _is_stacked_lms_nearexp_layout(text):
        return None
    from services.stock_header_resolver import parse_number

    body = re.split(r"(?i)near\s+expir(?:y)?\s+detail", text, maxsplit=1)[0]
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    # Skip letterhead until PRODUCT header.
    start = 0
    for i, ln in enumerate(lines):
        if re.fullmatch(r"(?i)product", ln) or re.search(
            r"(?i)^product\b.*\bopening\b", ln
        ):
            start = i + 1
            # Consume following header tokens (OPENING, PURCHASE, LMS, ...).
            while start < len(lines) and re.fullmatch(
                r"(?i)product|opening|purchase|lms|sales|closing|nearexp|"
                r"near\s*exp(?:iry)?",
                lines[start],
            ):
                start += 1
            break
    items: List[Dict[str, Any]] = []
    i = start
    pack_re = re.compile(
        r"(?i)^\d[\w.'/-]*[A-Za-z][\w.'/-]*$|"
        r"^\d+\s*(?:['’]?S\.?|ML|GM|GMS?|G|L)\b|"
        # Bare pack counts like "100" / "60" (not a movement qty line).
        r"^\d{1,4}$"
    )
    while i < len(lines):
        ln = lines[i]
        if re.fullmatch(r"-?\d+\.\d{2}", ln.replace(",", "")):
            break
        if not re.search(r"[A-Za-z]{3,}", ln):
            i += 1
            continue
        if re.search(r"(?i)^(product|opening|purchase|lms|sales|closing)\b", ln):
            i += 1
            continue
        name = re.sub(r"\s+", " ", ln).strip()
        pack = None
        j = i + 1
        if j < len(lines) and pack_re.match(lines[j]):
            # Bare digits are packing only when enough qty lines follow.
            if re.fullmatch(r"\d{1,4}", lines[j]):
                look = []
                k = j + 1
                while k < len(lines) and len(look) < 6:
                    q = _stacked_lms_qty_token(lines[k])
                    if q is None:
                        break
                    look.append(q)
                    k += 1
                if len(look) >= 5:
                    pack = lines[j]
                    j += 1
            else:
                pack = lines[j]
                j += 1
        qtys: List[float] = []
        while j < len(lines) and len(qtys) < 6:
            q = _stacked_lms_qty_token(lines[j])
            if q is None:
                break
            qtys.append(float(q))
            j += 1
        # opening, purchase, lms, sales, closing [, nearexp]
        if len(qtys) < 5:
            i += 1
            continue
        if _is_total_row_name(name):
            i = j
            continue
        item = _empty_line_item()
        item["product_name"] = name
        item["packing"] = pack
        item["opening_qty"] = qtys[0]
        item["receipts_qty"] = qtys[1]
        item["lms"] = qtys[2]
        item["extra"]["lms"] = qtys[2]
        item["extra"]["lms_qty"] = qtys[2]
        item["sales_qty"] = qtys[3]
        item["closing_qty"] = qtys[4]
        item["sales_value"] = None
        item["closing_value"] = None
        if len(qtys) >= 6:
            item["extra"]["near_expiry_qty"] = qtys[5]
            item["extra"]["exp_damage"] = qtys[5]
        items.append(item)
        i = j
    if len(items) < 3:
        return None
    money = _money_footer_from_text_before_near_expiry(text)
    logger.info(
        "STOCK_PDF_STACKED_LMS_NEAREXP items=%s lms_value=%s sales_value=%s "
        "closing_value=%s",
        len(items),
        money.get("lms_value"),
        money.get("sales_value"),
        money.get("closing_value"),
    )
    out: Dict[str, Any] = {
        "line_items": items,
        "sales_value": money.get("sales_value"),
        "closing_value": money.get("closing_value"),
        "lms_value": money.get("lms_value"),
        "letterhead_is_stockist_only": True,
        "qty_only": True,
    }
    if money.get("lms_value") is not None:
        out["footer_totals"] = {
            "lms_value": money.get("lms_value"),
            "sales_value": money.get("sales_value"),
            "closing_value": money.get("closing_value"),
            "last_month_sales_value": money.get("lms_value"),
        }
    return out


def items_from_lms_qty_rows(
    header_cells: List[Dict[str, Any]],
    data_rows: List[List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """PRODUCT / OPENING / PURCHASE / LMS / SALES / CLOSING, qty only.

    LMS is last-month sales and stays out of sales_qty. The unlabeled pack
    sits left of the opening header. A row of money with no product name is
    the statement total. Qty-only layouts must not invent sales_value /
    closing_value from quantities — leave those null when no money column.
    """
    from services.stock_header_resolver import parse_number
    from services.stock_native_tables import resolver_ready

    ready = resolver_ready(header_cells)
    columns = list(ready.get("columns") or [])
    if not ready.get("resolved") or not _lms_qty_layout(columns):
        return None
    by_idx = {int(c.get("col_index") or 0): c for c in columns}
    bands: List[Dict[str, Any]] = []
    for cell in header_cells:
        col = by_idx.get(int(cell.get("col_index") or 0))
        if not col or cell.get("x_center") is None:
            continue
        bands.append(
            {
                "canonical": str(col.get("canonical") or ""),
                "x_center": float(cell.get("x_center") or 0),
                "x0": float(cell.get("x0") or 0),
                "x1": float(cell.get("x1") or 0),
            }
        )
    opening = next((b for b in bands if b["canonical"] == "opening_qty"), None)
    if not opening or float(opening["x_center"]) <= 0:
        return None
    width = ((float(opening["x0"]) + float(opening["x1"])) / 2.0) / float(
        opening["x_center"]
    )
    open_left = float(opening["x0"]) / width if width else float(opening["x_center"])

    def _nearest(x: float) -> Dict[str, Any]:
        return min(bands, key=lambda b: abs(float(b["x_center"]) - x))

    qty_canons = {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "closing_qty",
        "lms",
        "expiry_damage_qty",
    }
    value_canons = {
        "sales_value",
        "closing_value",
        "opening_value",
        "purchase_value",
        "rate",
    }
    qty_to_value = {
        "sales_qty": "sales_value",
        "closing_qty": "closing_value",
        "opening_qty": "opening_value",
        "purchase_qty": "purchase_value",
    }
    items: List[Dict[str, Any]] = []
    sales_total: Optional[float] = None
    closing_total: Optional[float] = None
    lms_total: Optional[float] = None
    # Printed footer money band before NEAR EXPIRY DETAIL:
    #   LMS value / Sales value / Closing value  (e.g. 250325.29 x2 + 179233.42)
    money_footer: List[float] = []
    past_money_footer = False
    for raw in data_rows or []:
        tokens = [t for t in (raw or []) if str(t.get("text") or "").strip()]
        if not tokens:
            continue
        texts = [str(t.get("text") or "").strip() for t in tokens]
        blob = " ".join(texts)
        # BATCH/MRP near-expiry detail shares the page — never treat as products.
        if re.search(r"(?i)near\s*expir", blob):
            break
        if re.search(r"(?i)^\s*batch\b|\bmrp\b|\bp\.?\s*rate\b", blob) and not re.search(
            r"(?i)\bopening\b|\blms\b", blob
        ):
            break
        if past_money_footer and any(re.search(r"[A-Za-z]", text) for text in texts):
            # Product-looking rows after the money footer are near-expiry detail.
            break
        if not any(re.search(r"[A-Za-z]", text) for text in texts):
            for tok in tokens:
                text = str(tok.get("text") or "").strip().replace(",", "")
                if tok.get("x") is None or not re.fullmatch(r"-?\d+\.\d+", text):
                    continue
                number = parse_number(text)
                if number is None:
                    continue
                if abs(number - int(number)) > 0.001 and abs(number) >= 1.0:
                    money_footer.append(float(number))
                    past_money_footer = True
                canon = str(_nearest(float(tok["x"])).get("canonical") or "")
                if canon in {"sales_qty", "sales_value", "lms"}:
                    if canon == "lms" and lms_total is None:
                        lms_total = number
                    elif canon != "lms":
                        sales_total = number
                elif canon in {"closing_qty", "closing_value"}:
                    closing_total = number
            continue
        # Detail rows often carry an expiry date token (dd/mm/yyyy).
        if any(re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", t) for t in texts):
            continue
        left: List[Tuple[float, str]] = []
        nums: Dict[str, float] = {}
        side: List[Tuple[float, float]] = []
        for tok in tokens:
            text = str(tok.get("text") or "").strip()
            if tok.get("x") is None:
                continue
            xf = float(tok["x"])
            if xf < open_left - 0.01:
                left.append((xf, text))
                continue
            canon = str(_nearest(xf).get("canonical") or "")
            if canon not in qty_canons and canon not in value_canons:
                if not _is_printed_dash_qty(text):
                    number = parse_number(text.replace(",", ""))
                    if number is not None:
                        side.append((xf, float(number)))
                continue
            if _is_printed_dash_qty(text):
                if canon in qty_canons and canon not in nums:
                    nums[canon] = 0.0
                continue
            number = parse_number(text.replace(",", ""))
            if number is None:
                continue
            if canon in value_canons:
                nums[canon] = number
                continue
            existing = nums.get(canon)
            # Qty column: Sales Value / Stock Value sit right of Tot Sales /
            # Tot Closing. Keep the first printed whole qty; later tokens are value.
            if _lms_qty_value_guard_on() and (
                existing is not None or _lms_money_token(number, text)
            ):
                if existing is None and _lms_whole_qty(number) and not re.search(
                    r",\d{3}", str(text or "")
                ):
                    nums[canon] = number
                    continue
                paired = qty_to_value.get(canon)
                if paired and paired not in nums:
                    nums[paired] = number
                    logger.info(
                        "STOCK_PDF_WORDS_LMS_QTY_VALUE_GUARD canon=%s "
                        "qty=%s value=%s",
                        canon,
                        existing,
                        number,
                    )
                continue
            nums[canon] = number
        _lms_steal_tot_from_ignore(nums, side, bands)
        if "opening_qty" not in nums or not left:
            continue
        left.sort()
        rate_from_pack = None
        if len(left) >= 2:
            pack = left[-1][1]
            name_parts = left[:-1]
            if _lms_qty_value_guard_on() and _lms_rate_not_pack(pack):
                rate_from_pack = pack
                if len(left) >= 3:
                    pack = left[-2][1]
                    name_parts = left[:-2]
                else:
                    pack = None
            name = " ".join(part for _, part in name_parts)
        else:
            pack = None
            name = left[0][1]
        name = re.sub(r"\s+", " ", name).strip()
        name, pack = _lms_split_pack_from_name(name, pack)
        if not re.search(r"[A-Za-z]{3,}", name):
            continue
        if re.search(r"(?i)^(sales\s+amount|stock\s+value|last\s+period)\b", name):
            continue
        if _is_total_row_name(name):
            logger.info("STOCK_PDF_WORDS_TOTAL_SKIP name=%s", name)
            continue
        item = _empty_line_item()
        item["product_name"] = name
        item["packing"] = pack
        item["opening_qty"] = nums.get("opening_qty")
        item["receipts_qty"] = nums.get("purchase_qty")
        item["sales_qty"] = nums.get("sales_qty")
        # Qty-only grid: never invent money from sales/closing qty.
        item["sales_value"] = nums.get("sales_value")
        item["closing_qty"] = nums.get("closing_qty")
        item["closing_value"] = nums.get("closing_value")
        if "lms" in nums:
            lms_n = nums["lms"]
            item["lms"] = lms_n
            item["extra"]["lms"] = lms_n
            item["extra"]["lms_qty"] = lms_n
        near_n = nums.get("expiry_damage_qty")
        if near_n is not None:
            item["extra"]["near_expiry_qty"] = near_n
            item["extra"]["exp_damage"] = near_n
        rate_n = nums.get("rate")
        if rate_n is None and rate_from_pack is not None:
            rate_n = parse_number(str(rate_from_pack).replace(",", ""))
        if rate_n is not None:
            item["extra"]["unit_rate"] = rate_n
        items.append(item)
    if len(items) < 3:
        return None
    # Prefer the three printed money footers (LMS / Sales / Closing values).
    if len(money_footer) >= 3:
        lms_total = money_footer[-3]
        sales_total = money_footer[-2]
        closing_total = money_footer[-1]
    elif len(money_footer) == 2:
        sales_total = money_footer[-2]
        closing_total = money_footer[-1]
    elif len(money_footer) == 1 and closing_total is None:
        closing_total = money_footer[0]
    logger.info(
        "STOCK_PDF_WORDS_LMS_QTY items=%s lms_value=%s sales_value=%s "
        "closing_value=%s",
        len(items),
        lms_total,
        sales_total,
        closing_total,
    )
    out: Dict[str, Any] = {
        "line_items": items,
        "closing_value": closing_total,
        "sales_value": sales_total,
        "letterhead_is_stockist_only": True,
        "qty_only": True,
    }
    if lms_total is not None:
        out["lms_value"] = lms_total
        out["footer_totals"] = {
            "lms_value": lms_total,
            "sales_value": sales_total,
            "closing_value": closing_total,
            "last_month_sales_value": lms_total,
        }
    return out


_OPEN_RCVD_LAYOUT = frozenset(
    {
        "opening_qty",
        "purchase_qty",
        "free_in_qty",
        "sales_qty",
        "free_out_qty",
        "closing_qty",
    }
)
_PACK_TAIL = re.compile(r"(?i)^(?P<name>.*?)\s+(?P<pack>\d+\s*X\s*\S+)\s*$")
_SKIP_WORD_LINE = re.compile(
    r"(?i)^(generated\b|page\b|company\b|from\b|sale\s+and\s+stock|phone\b|stock\s+value|code$)"
)


def _open_rcvd_layout(columns: List[Dict[str, Any]]) -> bool:
    canons = {str(c.get("canonical") or "") for c in columns}
    if not _OPEN_RCVD_LAYOUT <= canons:
        return False
    if canons & {"closing_value", "sales_value", "lms"}:
        return False
    return True


def _header_bands(header_cells: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    from services.stock_native_tables import resolver_ready

    ready = resolver_ready(header_cells)
    columns = list(ready.get("columns") or [])
    if not ready.get("resolved"):
        return []
    by_idx = {int(c.get("col_index") or 0): c for c in columns}
    bands: List[Dict[str, Any]] = []
    for cell in header_cells:
        col = by_idx.get(int(cell.get("col_index") or 0))
        if not col or cell.get("x0") is None:
            continue
        bands.append(
            {
                "canonical": str(col.get("canonical") or ""),
                "header": str(cell.get("text") or ""),
                "x0": float(cell.get("x0") or 0),
                "x1": float(cell.get("x1") or 0),
            }
        )
    return bands


def _band_at(x: float, bands: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not bands:
        return None
    inside = [b for b in bands if float(b["x0"]) - 2.0 <= x <= float(b["x1"]) + 2.0]
    pool = inside or bands

    def _center(band: Dict[str, Any]) -> float:
        return (float(band["x0"]) + float(band["x1"])) / 2.0

    return min(pool, key=lambda b: abs(_center(b) - x))


def _value_summary_from_pages(
    page_results: List[Dict[str, Any]],
) -> Dict[str, Optional[float]]:
    """Opening / receive / sold / closing value block on a summary page."""
    summary: Dict[str, Optional[float]] = {}
    for page in page_results or []:
        header = page.get("header_cells") or []
        blob = " ".join(str(c.get("text") or "") for c in header).lower()
        if "opening" not in blob or "closing" not in blob or "value" not in blob:
            continue
        bands = []
        for cell in header:
            text = str(cell.get("text") or "")
            if cell.get("x_center") is None:
                continue
            bands.append(
                {
                    "header": text.lower(),
                    "x_center": float(cell.get("x_center") or 0),
                    "x0": float(cell.get("x0") or 0),
                    "x1": float(cell.get("x1") or 0),
                }
            )
        if not bands:
            continue
        width = 0.0
        for band in bands:
            xc = float(band["x_center"] or 0)
            if xc:
                width = ((float(band["x0"]) + float(band["x1"])) / 2.0) / xc
                break
        chosen: Dict[str, Tuple[float, float, str]] = {}
        for row in page.get("data_rows") or []:
            for tok in row:
                raw = str(tok.get("text") or "").strip()
                if tok.get("x") is None:
                    continue
                number = _leading_number(raw)
                if number is None:
                    continue
                xf = float(tok["x"])
                abs_x = xf * width if width else xf
                inside = [
                    b
                    for b in bands
                    if float(b["x0"]) - 3.0 <= abs_x <= float(b["x1"]) + 3.0
                ]
                pool = inside or bands
                band = min(
                    pool,
                    key=lambda b: abs(
                        ((float(b["x0"]) + float(b["x1"])) / 2.0) - abs_x
                    ),
                )
                header = str(band["header"])
                if "opening" in header:
                    key = "opening_value"
                elif "receive" in header or "rcvd" in header:
                    key = "receipts_value"
                elif "sold" in header or header.startswith("sale"):
                    key = "sales_value" if "ret" not in header and "rtn" not in header else "sale_return_value"
                elif "prch" in header or "purchase" in header:
                    key = "purchase_return_value"
                elif "expir" in header:
                    key = "expiry_value"
                elif "closing" in header or "clos" in header:
                    key = "closing_value"
                else:
                    continue
                dist = abs(float(band["x_center"]) - xf)
                prev = chosen.get(key)
                prefer = "ptr" in raw.lower()
                if prev is None or prefer or (dist < prev[0] and "ptr" not in prev[2].lower()):
                    chosen[key] = (dist, number, raw)
        for key, (_dist, number, _raw) in chosen.items():
            summary[key] = number
        if summary.get("closing_value") is not None:
            break
    return summary


def items_from_open_rcvd_sold_pages(
    pdf: Any, page_results: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """HSN / product / Open / Rcvd / Free / Sold / Clos qty columns.

    Total Rcvd and Total Sold are subtotals and are not copied into a second
    qty. An empty qty cell stays missing. HSN is the product code.
    """
    bands: List[Dict[str, Any]] = []
    qty_pages = set()
    for index, page in enumerate(page_results or []):
        header = page.get("header_cells") or []
        built = _header_bands(header)
        canons = [b["canonical"] for b in built]
        if not _open_rcvd_layout([{"canonical": c} for c in canons]):
            continue
        if not bands:
            bands = built
        qty_pages.add(index)
    if not bands:
        return None
    opening = next((b for b in bands if b["canonical"] == "opening_qty"), None)
    if not opening:
        return None
    open_left = float(opening["x0"])
    qty_canons = {
        "opening_qty": "opening_qty",
        "purchase_qty": "receipts_qty",
        "sales_qty": "sales_qty",
        "closing_qty": "closing_qty",
    }
    extra_canons = {
        "free_in_qty": "free_in_qty",
        "free_out_qty": "free_out_qty",
        "sales_return_qty": "sale_return",
        "purchase_return_qty": "purchase_return",
        "expiry_damage_qty": "exp_damage",
    }

    lines: List[Dict[str, Any]] = []
    for page_index, page in enumerate(getattr(pdf, "pages", []) or []):
        if page_index not in qty_pages:
            continue
        try:
            words = page.extract_words(x_tolerance=1, y_tolerance=2, keep_blank_chars=False) or []
        except Exception:
            words = []
        ordered = sorted(words, key=lambda w: (float(w.get("top") or 0), float(w.get("x0") or 0)))
        for word in ordered:
            top = float(word.get("top") or 0)
            if lines and lines[-1]["page"] == page_index and abs(top - float(lines[-1]["top"])) <= 2.2:
                lines[-1]["words"].append(word)
            else:
                lines.append({"top": top, "page": page_index, "words": [word]})

    items: List[Dict[str, Any]] = []
    pending_parts: List[str] = []

    def _finish() -> None:
        if not items or not pending_parts:
            return
        text = re.sub(r"\s+", " ", " ".join(pending_parts)).strip()
        pending_parts.clear()
        match = _PACK_TAIL.match(text)
        if match and re.search(r"[A-Za-z]{3,}", match.group("name") or ""):
            items[-1]["product_name"] = re.sub(r"\s+", " ", match.group("name")).strip()
            items[-1]["packing"] = re.sub(r"\s+", " ", match.group("pack")).strip()
        else:
            items[-1]["product_name"] = text

    for line in lines:
        words = line["words"]
        blob = " ".join(str(w.get("text") or "") for w in words).strip()
        if not blob or _SKIP_WORD_LINE.match(blob):
            continue
        if re.search(r"(?i)\b(openqty|productname|closqty|hsn)\b", blob):
            continue
        hsn = next(
            (
                str(w.get("text") or "").strip()
                for w in words
                if re.fullmatch(r"\d{6,8}", str(w.get("text") or "").strip())
                and float(w.get("x0") or 0) < open_left
            ),
            None,
        )
        name_bits: List[str] = []
        nums: Dict[str, float] = {}
        extras: Dict[str, float] = {}
        for word in words:
            text = str(word.get("text") or "").strip()
            if not text or text == hsn:
                continue
            x = (float(word.get("x0") or 0) + float(word.get("x1") or 0)) / 2.0
            if x < open_left:
                name_bits.append(text)
                continue
            band = _band_at(x, bands)
            if not band:
                continue
            canon = str(band.get("canonical") or "")
            number = _leading_number(text)
            if number is None:
                continue
            if canon in qty_canons:
                nums[qty_canons[canon]] = number
            elif canon in extra_canons:
                extras[extra_canons[canon]] = number
        if hsn and (name_bits or nums):
            _finish()
            item = _empty_line_item()
            item["product_code"] = hsn
            item["opening_qty"] = nums.get("opening_qty")
            item["receipts_qty"] = nums.get("receipts_qty")
            item["sales_qty"] = nums.get("sales_qty")
            item["closing_qty"] = nums.get("closing_qty")
            for key, value in extras.items():
                item["extra"][key] = value
            items.append(item)
            pending_parts = name_bits
            continue
        if items and name_bits and not nums:
            pending_parts.extend(name_bits)
    _finish()
    items = [
        i
        for i in items
        if re.search(r"[A-Za-z]{3,}", str(i.get("product_name") or ""))
        and not _is_total_row_name(i.get("product_name"))
    ]
    if len(items) < 3:
        return None
    summary = _value_summary_from_pages(page_results)
    logger.info(
        "STOCK_PDF_WORDS_OPEN_RCVD items=%s sales_value=%s closing_value=%s",
        len(items),
        summary.get("sales_value"),
        summary.get("closing_value"),
    )
    return {
        "line_items": items,
        "sales_value": summary.get("sales_value"),
        "closing_value": summary.get("closing_value"),
        "value_summary": summary,
        "letterhead_is_stockist_only": True,
    }


def _grouped_qty_value_enabled() -> bool:
    return os.getenv("STOCK_PDF_GROUP_QTY_VALUE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


_OPENING_INWARDS_OUTWARDS_CLOSING_FAMILY = "opening_inwards_outwards_closing"


def is_opening_inwards_outwards_closing_layout(text: Any) -> bool:
    """Tally Stock Category Summary chrome — layout family, not a stockist name.

    Particulars | Opening Balance | Inwards | Outwards | Closing Balance with
    Quantity/Rate/Value children. Used to prefer pdf_group_qty_value and to
    keep Gemini from replacing that native read.
    """
    blob = str(text or "")
    if not blob.strip():
        return False
    low = blob.lower()
    if re.search(r"stock\s+category\s+summary", low):
        return True
    has_opening = bool(re.search(r"\bopening\s+balance\b", low))
    has_closing = bool(re.search(r"\bclosing\s+balance\b", low))
    has_in = bool(re.search(r"\binwards?\b", low))
    has_out = bool(re.search(r"\boutwards?\b", low))
    has_qrv = bool(
        re.search(r"\bquantity\b", low)
        and re.search(r"\brate\b", low)
        and re.search(r"\bvalue\b", low)
    )
    return has_opening and has_closing and has_in and has_out and has_qrv


def _drop_grouped_banner_item(item: Dict[str, Any]) -> bool:
    name = str(item.get("product_name") or "").strip()
    if not name:
        return True
    from services.stock_native_tables import is_software_price_ad_name

    if is_software_price_ad_name(name):
        return True
    if re.match(r"^(?:GRAND\s+)?TOTAL\b", name, re.I):
        return True
    # Page carry / bring-forward rows — not SKUs.
    if re.match(
        r"(?i)^(?:carried\s+over|brought\s+forward|c/?o\b|b/?f\b)",
        name,
    ):
        return True
    if re.search(
        r"stock\s+statement|stock\s+category\s+summary|^\s*date\b|^\s*page\b|"
        r"wellness\s+company|"
        r"\bopening\b.*\bpurchase\b|\bqty\b.*\bvalue\b",
        name,
        re.I,
    ):
        return True
    return False


def _group_qty_value_stub_cleanup_enabled() -> bool:
    """STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP — drop rate-less zero stubs.

    Product|Rate|Opening…Closing sheets list idle SKUs as ``NAME 0.00`` with the
    lone money parked in Closing value and no Rate. Same-name empties also
    duplicate a later movement row (e.g. CLARINA FACE WASH). Default ON.
    Kill switch: STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP=false.
    """
    return os.getenv(
        "STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _group_item_movement_score(item: Dict[str, Any]) -> int:
    """How many printed movement slots a row carries (prefer richer duplicate)."""
    score = 0
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    for key in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "opening_value",
        "sales_value",
        "closing_value",
    ):
        if item.get(key) not in (None, ""):
            score += 1
    if item.get("receipts_value") not in (None, "") or extra.get(
        "receipts_value"
    ) not in (None, ""):
        score += 1
    if extra.get("unit_rate") not in (None, ""):
        score += 1
    return score


def _is_rate_less_zero_stub(item: Dict[str, Any]) -> bool:
    """True for idle ``NAME 0.00`` stubs — not blank Tally catalog lines.

    Covers rate-less ``NAME 0.00`` and ``NAME rate 0.00`` when every qty/value
    is a printed zero. All-None rows (Stock Category Summary products with no
    movement) are real catalog lines and must stay.
    """
    if not isinstance(item, dict):
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    has_printed_zero = False
    for key in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
        val = item.get(key)
        if val in (0, 0.0):
            has_printed_zero = True
        elif val not in (None, ""):
            return False
    for key in ("opening_value", "receipts_value", "sales_value", "closing_value"):
        val = item.get(key)
        if val in (None, ""):
            val = extra.get(key) if isinstance(extra, dict) else None
        if val in (0, 0.0):
            has_printed_zero = True
        elif val not in (None, ""):
            return False
    return has_printed_zero


def _cleanup_group_qty_value_stubs(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop rate-less zero stubs and keep the richer same-name duplicate."""
    if not _group_qty_value_stub_cleanup_enabled():
        return items
    # Prefer the richest row per normalized product name.
    best_by_name: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _norm_name(item.get("product_name"))
        if not key:
            continue
        if key not in best_by_name:
            best_by_name[key] = item
            order.append(key)
            continue
        prev = best_by_name[key]
        if _group_item_movement_score(item) > _group_item_movement_score(prev):
            logger.info(
                "STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP action=prefer_richer "
                "name=%s",
                str(item.get("product_name") or "")[:40],
            )
            best_by_name[key] = item
        else:
            logger.info(
                "STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP action=drop_duplicate "
                "name=%s",
                str(item.get("product_name") or "")[:40],
            )
    cleaned: List[Dict[str, Any]] = []
    dropped = 0
    for key in order:
        item = best_by_name[key]
        if _is_rate_less_zero_stub(item):
            dropped += 1
            logger.info(
                "STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP action=drop_stub name=%s",
                str(item.get("product_name") or "")[:40],
            )
            continue
        cleaned.append(item)
    if dropped or len(cleaned) != len(items):
        logger.info(
            "STOCK_PDF_GROUP_QTY_VALUE_STUB_CLEANUP before=%s after=%s dropped=%s",
            len(items),
            len(cleaned),
            len(items) - len(cleaned),
        )
    return cleaned


def parse_grouped_qty_value_pdf(
    file_bytes: bytes, filename: str
) -> Optional[Dict[str, Any]]:
    """Product | Rate | Opening/Purchase/Sales/Free/Closing Qty+value by word x.

    The group label sits above a Qty/value pair. Reading the group row alone
    shifts Rate into opening_qty. Returns None unless that two-row header is present.
    """
    import io

    if not _grouped_qty_value_enabled():
        return None
    try:
        import pdfplumber
    except Exception:
        return None
    from services.sales_statement_extractor import empty_result
    from services.stock_native_tables import from_pdf_words

    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            if not pdf.pages:
                return None
            built = from_pdf_words(pdf)
            peek = ""
            full_text = ""
            for _pg in pdf.pages:
                _pt = _pg.extract_text() or ""
                full_text += _pt + "\n"
            peek = (pdf.pages[0].extract_text() or "") if pdf.pages else ""
    except Exception as exc:
        logger.info(
            "STOCK_PDF_GROUP_QTY_VALUE file=%s status=skipped error=%s",
            filename,
            type(exc).__name__,
        )
        return None
    pages = built.get("page_results") or []
    if not any(p.get("group_qty_value_header") for p in pages):
        return None
    items = [
        item
        for item in build_items_from_pdf_page_results(pages)
        if isinstance(item, dict) and not _drop_grouped_banner_item(item)
    ]
    deduped: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if item.get("receipts_value") in (None, "") and extra.get("receipts_value") not in (
            None,
            "",
        ):
            item["receipts_value"] = extra.get("receipts_value")
        key = (
            _norm_name(item.get("product_name")),
            item.get("opening_qty"),
            item.get("receipts_qty"),
            item.get("sales_qty"),
            item.get("closing_qty"),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    deduped = _cleanup_group_qty_value_stubs(deduped)
    # Ensure purchase money is always on the top-level receipts_value field.
    for item in deduped:
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if item.get("receipts_value") in (None, "") and extra.get(
            "receipts_value"
        ) not in (None, ""):
            item["receipts_value"] = extra.get("receipts_value")
        elif item.get("receipts_value") in (None, "") and extra.get(
            "purchase_value"
        ) not in (None, ""):
            item["receipts_value"] = extra.get("purchase_value")
            extra["receipts_value"] = item["receipts_value"]
    if len(deduped) < 3:
        logger.info(
            "STOCK_PDF_GROUP_QTY_VALUE file=%s status=too_few items=%s",
            filename,
            len(deduped),
        )
        return None
    result = empty_result(filename, "pdf")
    result["line_items"] = deduped
    if re.search(r"stock\s+category\s+summary", peek, re.I):
        result["report_title"] = "Stock Category Summary"
    else:
        result["report_title"] = "Stock Statement"
    lines = [ln.strip() for ln in peek.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    if first and re.search(r"[A-Za-z]", first) and not re.search(
        r"stock\s+(?:statement|category)", first, re.I
    ):
        result["stockist_name"] = first
    # Address block: lines after stockist name until company / report title.
    addr_parts: List[str] = []
    for ln in lines[1:8]:
        if re.search(
            r"(?i)stock\s+(?:statement|category)|^page\b|"
            r"\d{1,2}[-/][A-Za-z]{3}[-/]\d{2,4}\s+to\s+",
            ln,
        ):
            break
        if re.search(r"(?i)^e-?mail\b|^phone\b|^tel\b|^gstin\b", ln):
            continue
        if re.fullmatch(r"[A-Z0-9][A-Z0-9 .&-]{0,12}", ln) and len(ln) <= 12:
            # Short all-caps company / division code (e.g. HIM).
            if not result.get("company_name"):
                result["company_name"] = ln
            break
        if re.search(r"[A-Za-z]", ln):
            addr_parts.append(ln)
    if addr_parts and not result.get("stockist_address"):
        result["stockist_address"] = ", ".join(addr_parts)
    company = re.search(
        r"((?:[A-Z][A-Z&. ]{2,})\s+COMPANY(?:\s+[A-Z][A-Z]+)?)",
        peek,
    )
    if company and not result.get("company_name"):
        result["company_name"] = re.sub(r"\s+", " ", company.group(1)).strip()
    period = re.search(
        r"(?:From|Duration)\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s+"
        r"(?:To|to)\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})",
        peek,
        re.I,
    )
    if period:
        def _iso(day: str, month: str, year: str) -> str:
            yr = year if len(year) == 4 else ("20" + year)
            return f"{yr}-{int(month):02d}-{int(day):02d}"

        result["period_from"] = _iso(period.group(1), period.group(2), period.group(3))
        result["period_to"] = _iso(period.group(4), period.group(5), period.group(6))
    else:
        # Tally: 1-Sep-26 to 30-Sep-26
        mon_period = re.search(
            r"(\d{1,2})[- ]([A-Za-z]{3})[- ](\d{2,4})\s+to\s+"
            r"(\d{1,2})[- ]([A-Za-z]{3})[- ](\d{2,4})",
            peek,
            re.I,
        )
        if mon_period:
            months = {
                "jan": 1,
                "feb": 2,
                "mar": 3,
                "apr": 4,
                "may": 5,
                "jun": 6,
                "jul": 7,
                "aug": 8,
                "sep": 9,
                "oct": 10,
                "nov": 11,
                "dec": 12,
            }

            def _iso_mon(day: str, mon: str, year: str) -> Optional[str]:
                mi = months.get(mon[:3].lower())
                if not mi:
                    return None
                yr = year if len(year) == 4 else ("20" + year)
                return f"{yr}-{mi:02d}-{int(day):02d}"

            pf = _iso_mon(
                mon_period.group(1), mon_period.group(2), mon_period.group(3)
            )
            pt = _iso_mon(
                mon_period.group(4), mon_period.group(5), mon_period.group(6)
            )
            if pf and pt:
                result["period_from"] = pf
                result["period_to"] = pt
    footer = _footer_totals_from_page_results(pages)
    totals = result.setdefault("totals", {})
    if footer:
        for key, val in footer.items():
            if val is not None:
                totals[key] = val
        totals.setdefault("extra", {})["total_row_source"] = "printed_footer"
        logger.info(
            "STOCK_PDF_GROUP_QTY_VALUE footer_totals keys=%s",
            sorted(footer.keys()),
        )
    extra = totals.setdefault("extra", {})
    extra["extraction_method"] = "pdf_group_qty_value"
    extra["statement_count"] = 1
    if is_opening_inwards_outwards_closing_layout(peek):
        extra["layout_family"] = _OPENING_INWARDS_OUTWARDS_CLOSING_FAMILY
        extra["layout"] = _OPENING_INWARDS_OUTWARDS_CLOSING_FAMILY
        # FIX 8 — Opening/Inwards/Outwards/Closing footer remap
        if totals.get("sales_value") in (None, 0, 0.0, ""):
            _MONEY_RE = re.compile(
                r"(?<!\d)(\d{1,3}(?:,\d{2,3})*\.\d{1,2})(?!\d)"
            )
            gt_match = re.search(
                r"(?i)grand\s+total\s*:?\s*(.*)",
                full_text,
                re.DOTALL,
            )
            if gt_match:
                gt_line = gt_match.group(1).split("\n")[0]
                amounts = [
                    float(m.replace(",", ""))
                    for m in _MONEY_RE.findall(gt_line)
                ]
                if len(amounts) >= 8:
                    # 8 amounts = 4 pairs of (qty, value)
                    totals["opening_value"] = amounts[1]
                    totals["receipts_value"] = amounts[3]
                    totals["sales_value"] = amounts[5]
                    totals["closing_value"] = amounts[7]
                elif len(amounts) >= 4:
                    # 4 amounts = just values
                    totals["opening_value"] = amounts[0]
                    totals["receipts_value"] = amounts[1]
                    totals["sales_value"] = amounts[2]
                    totals["closing_value"] = amounts[3]
                if totals.get("sales_value") is not None:
                    logger.info(
                        "STOCK_OIWC_FOOTER_REMAP file=%s opening=%s "
                        "receipts=%s sales=%s closing=%s",
                        filename,
                        totals.get("opening_value"),
                        totals.get("receipts_value"),
                        totals.get("sales_value"),
                        totals.get("closing_value"),
                    )
    logger.info(
        "STOCK_PDF_GROUP_QTY_VALUE file=%s items=%s period=%s..%s layout=%s",
        filename,
        len(deduped),
        result.get("period_from"),
        result.get("period_to"),
        extra.get("layout_family") or "-",
    )
    return result


def _resolved_movement_columns_enabled() -> bool:
    """Op/Pur/Sl/Cl word columns without a sales-return header (default ON)."""
    return os.getenv(
        "STOCK_PDF_RESOLVED_MOVEMENT_COLUMNS", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _count_moved_items(items: Optional[List[Dict[str, Any]]]) -> int:
    """Rows with printed opening or closing — not later-page summary tables."""
    n = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("opening_qty") not in (None, "") or item.get(
            "closing_qty"
        ) not in (None, ""):
            n += 1
    return n


_TRAILING_PACK_RE = re.compile(
    r"(?i)^(?P<name>.+?)\s+(?P<pack>"
    r"\d+(?:\.\d+)?\s*(?:['’`;]\s*)?S\.?"
    r"|\d+(?:\.\d+)?\s*(?:ML|MG|GM|GRM|GR|KG|G|M|TAB|TABS|CAP|CAPS|TABLET)s?\.?"
    r"|\d+\s*[xX]\s*\d+"
    r"|UNITS?"
    r")$"
)
# Glued / parenthetical packs when Packing cell is empty:
# "…SPRAY100 ML", "…OR6S", "…CHO(10S" / "…(200ML)".
_GLUED_OR_PAREN_PACK_UNIT = (
    r"\d+(?:\.\d+)?\s*(?:['’`;]\s*)?S|"
    r"\d+(?:\.\d+)?\s*(?:ML|MG|GM|GRM|GR|KG|G|M)"
)
_GLUED_OR_PAREN_PACK_RE = re.compile(
    rf"(?i)^(?:"
    rf"(?P<head_paren>.+?)\(\s*(?P<pack_paren>{_GLUED_OR_PAREN_PACK_UNIT})\s*\)?"
    rf"|(?P<head_glue>.+?[A-Za-z])(?P<pack_glue>{_GLUED_OR_PAREN_PACK_UNIT})"
    rf")\s*$"
)
# "LIV.52 SYP,100ML" / "… GHEE 200ML" / "… TAB 30S" when Packing already holds
# the same size (often truncated: 100M / 30'S).
_DUP_PACK_IN_NAME_RE = re.compile(
    r"(?i)^(?P<head>.+?)(?:[,\s]+)(?P<num>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>['’`;]?S|ML|MG|GM|GRM|GR|KG|G|M)\.?$"
)
# "BONNISAN LIQ(200ML)" when Packing already holds 200M.
_PAREN_PACK_IN_NAME_RE = re.compile(
    r"(?i)^(?P<head>.+?)\(\s*(?P<num>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>['’`;]?S|ML|MG|GM|GRM|KG|G|M)\s*\)$"
)
# "GEL60ML" / "SYP-100ML" / "PASTE-50G" glued onto the last word.
_GLUED_PACK_SUFFIX_RE = re.compile(
    r"(?i)^(?P<head>.*?)(?P<num>\d+(?:\.\d+)?)(?P<unit>['’`;]?S|ML|MG|GM|GRM|GR|KG|G|M)$"
)


def _normalize_pack_unit(unit: Any) -> str:
    return re.sub(r"['’`´;]", "", str(unit or "").strip()).upper()


def _pack_num_unit(pack: Any) -> Optional[Tuple[str, str]]:
    raw = re.sub(r"\s+", "", str(pack or "").strip())
    raw = re.sub(r"['’`´;]", "", raw)
    raw = raw.rstrip(".,;:")
    match = re.fullmatch(
        r"(?i)(\d+(?:\.\d+)?)(ML|MG|GM|GRM|KG|G|M|S)", raw
    )
    if not match:
        return None
    return match.group(1), match.group(2).upper()


def _pack_units_equivalent(a: str, b: str) -> bool:
    ua, ub = _normalize_pack_unit(a), _normalize_pack_unit(b)
    if not ua or not ub:
        return False
    if ua == ub:
        return True
    # Truncated Pack column: 100M for 100ML / 100GM, 200M for 200ML.
    return {ua, ub} in (
        {"M", "ML"},
        {"M", "GM"},
        {"M", "G"},
        {"G", "GM"},
        {"G", "GR"},
        {"G", "GRM"},
        {"GR", "GM"},
        {"GR", "GRM"},
        {"GM", "GRM"},
    )


def _finish_peeled_product_name(name: str) -> str:
    """Collapse spaces and drop a dangling hyphen left by SYP-100ML peels."""
    cleaned = re.sub(r"\s+", " ", str(name or "").strip())
    cleaned = re.sub(r"[-–—]+\s*$", "", cleaned).strip()
    return cleaned


def _peel_duplicate_pack_from_name(item: Dict[str, Any]) -> bool:
    """Drop a volume already present in packing from the trailing product_name."""
    pack = str(item.get("packing") or "").strip()
    parsed_pack = _pack_num_unit(pack)
    if not parsed_pack:
        return False
    pack_num, pack_unit = parsed_pack
    name = str(item.get("product_name") or "").replace("`", "'").replace("´", "'")
    name = name.strip()
    if not name:
        return False

    def _apply_head(head: str, reason: str) -> bool:
        peeled = _finish_peeled_product_name(head)
        if peeled and re.search(r"[A-Za-z]", peeled):
            item["product_name"] = peeled
            logger.info(
                "STOCK_PDF_RIGHT_ALIGN_QTY %s name=%s pack=%s",
                reason,
                item["product_name"],
                pack,
            )
            return True
        return False

    # Parenthetical volume: "BONNISAN LIQ(200ML)".
    match = _PAREN_PACK_IN_NAME_RE.match(name)
    if match and match.group("num") == pack_num and _pack_units_equivalent(
        match.group("unit"), pack_unit
    ):
        if _apply_head(match.group("head"), "peel_paren_pack"):
            return True

    # Spaced / comma volume: "LIV.52 SYP,100ML" or "… TAB 30S".
    match = _DUP_PACK_IN_NAME_RE.match(name)
    if match and match.group("num") == pack_num and _pack_units_equivalent(
        match.group("unit"), pack_unit
    ):
        if _apply_head(match.group("head"), "peel_dup_pack"):
            return True

    # Glued suffix on last token: "… GEL60ML" / "SYP-100ML" / "PASTE-50G".
    parts = name.split()
    if not parts:
        return False
    last = parts[-1]
    glued = _GLUED_PACK_SUFFIX_RE.match(last)
    if (
        glued
        and glued.group("num") == pack_num
        and _pack_units_equivalent(glued.group("unit"), pack_unit)
    ):
        stem = str(glued.group("head") or "").strip()
        if stem and re.search(r"[A-Za-z]", stem):
            parts[-1] = stem
        else:
            parts = parts[:-1]
        if _apply_head(" ".join(parts), "peel_glued_pack"):
            return True
    return False


def _recover_pack_from_row_tokens(
    item: Dict[str, Any],
    tokens: List[Dict[str, Any]],
    columns: List[Dict[str, Any]],
) -> None:
    """When Packing is empty, recover a unit-pack token from the row words.

    Dual pack prints (200G + 200GM) can land outside the Packing band and get
    dropped as ambiguous; the printed size must still fill ``packing``.
    """
    if not isinstance(item, dict):
        return
    if str(item.get("packing") or "").strip():
        return
    if not any(str(c.get("canonical") or "") == "pack" for c in columns or []):
        return
    from services.stock_header_resolver import _unit_pack_token, parse_number

    used_nums = set()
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
        raw = item.get(key)
        if raw in (None, ""):
            continue
        try:
            used_nums.add(f"{float(raw):.4f}")
        except (TypeError, ValueError):
            used_nums.add(str(raw).strip())
    packs: List[str] = []
    for tok in tokens or []:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        if not text or not _unit_pack_token(text):
            continue
        num = parse_number(text)
        if num is not None:
            try:
                if f"{float(num):.4f}" in used_nums:
                    continue
            except (TypeError, ValueError):
                pass
        packs.append(text)
    if not packs:
        return
    # Prefer the longer / more specific pack token (200GM over 200G).
    packs.sort(key=lambda p: (len(p), p), reverse=True)
    item["packing"] = packs[0]
    logger.info(
        "STOCK_PDF_WORDS_PACK_TOKEN_RECOVER pack=%s name=%s",
        packs[0],
        str(item.get("product_name") or "")[:40],
    )


def _peel_trailing_pack_into_packing(
    item: Dict[str, Any], columns: List[Dict[str, Any]]
) -> None:
    """Move a pack size glued onto the product name when Packing is empty."""
    from services.stock_native_tables import _right_align_qty_enabled

    if not _right_align_qty_enabled():
        return
    if not any(str(c.get("canonical") or "") == "pack" for c in columns or []):
        return
    if item.get("packing"):
        _peel_duplicate_pack_from_name(item)
        return
    name = str(item.get("product_name") or "").replace("`", "'").replace("´", "'")
    match = _TRAILING_PACK_RE.match(name.strip())
    pack = None
    head = None
    if match:
        head = match.group("name")
        pack = match.group("pack")
    else:
        glued = _GLUED_OR_PAREN_PACK_RE.match(name.strip())
        if glued:
            head = glued.group("head_paren") or glued.group("head_glue")
            pack = glued.group("pack_paren") or glued.group("pack_glue")
    if not head or not pack:
        return
    peeled = _finish_peeled_product_name(head)
    if not peeled or not re.search(r"[A-Za-z]", peeled):
        return
    item["product_name"] = peeled
    item["packing"] = re.sub(r"\s+", " ", str(pack)).strip().replace("`", "'")
    logger.info(
        "STOCK_PDF_RIGHT_ALIGN_QTY peel_pack name=%s pack=%s",
        item["product_name"],
        item["packing"],
    )
    _peel_duplicate_pack_from_name(item)


_LABELED_VALUE_FOOTERS = (
    (re.compile(r"(?i)^open(?:ing)?\s+stock\s+value$"), "opening_value"),
    (re.compile(r"(?i)^opening\s+value$"), "opening_value"),
    (re.compile(r"(?i)^opening\s+(?:vailue|val\s*ue)$"), "opening_value"),
    (re.compile(r"(?i)^purchase\s+value$"), "receipts_value"),
    (re.compile(r"(?i)^pur\.?\s*\+?\s*sr\s*(?:value|val\s*ue)$"), "receipts_value"),
    (re.compile(r"(?i)^sale\s+value$"), "sales_value"),
    (re.compile(r"(?i)^sale\s*\+?\s*pr\s*(?:value|val\s*ue)$"), "sales_value"),
    (re.compile(r"(?i)^sales\s+value\s+on\s+prate$"), "sales_value"),
    (re.compile(r"(?i)^closing\s+stock\s+value$"), "closing_value"),
    (re.compile(r"(?i)^closing\s+value$"), "closing_value"),
)
# LstSL / Open / Recd sheets print "Last Month Sales / Open. Value / …" footers.
# Same labels as vision `_LSTSL_FOOTER_LABEL_NAME`; never product rows.
# Printed lines often carry two labels (Last Month Sales + Open. Value) or
# Closing Value plus Order/Pend chrome — peel every label+amount pair.
_LSTSL_LABELED_VALUE_FOOTERS = (
    (re.compile(r"(?i)^last\s*month\s*sales?$"), "last_month_sales_value"),
    (re.compile(r"(?i)^open\.?\s*value$"), "opening_value"),
    (re.compile(r"(?i)^opening\s*(?:stock\s*)?value$"), "opening_value"),
    (re.compile(r"(?i)^receipt\s*value$"), "receipts_value"),
    (re.compile(r"(?i)^sales\s+value\s+on\s+prate$"), "sales_value"),
    (re.compile(r"(?i)^sales?\s*(?:stock\s*)?value$"), "sales_value"),
    (re.compile(r"(?i)^closing\s*(?:stock\s*)?value$"), "closing_value"),
)
_SKIP_VALUE_FOOTER_RE = re.compile(
    r"(?i)^(?:\((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\)\s+)?"
    r"(?:open(?:ing)?\s+stock\s+value|opening\s+value|"
    r"opening\s+(?:vailue|val\s*ue)|purchase\s+value|"
    r"pur\.?\s*\+?\s*sr\s*(?:value|val\s*ue)|"
    r"sale\s+value|sale\s*\+?\s*pr\s*(?:value|val\s*ue)|"
    r"sales\s+value\s+on\s+prate|closing\s+(?:stock\s+)?value|"
    r"sale\s+return\s+value|purchase\s+return\s+value|st\s+value|"
    r"avg\.?\s*\.?sal\.?\s*\.?val|act\.?\s*\.?sal\.?\s*\.?val|"
    r"(?:op|pur|sal|cl)\.?\s*\.?val|"
    r"goods\s+received\s+inv\.?\s*no)\.?$"
)
# Prefix match (vision-style): "Closing Value * - Near Expiry" is still a footer.
_SKIP_LSTSL_VALUE_FOOTER_RE = re.compile(
    r"(?i)^(?:last\s*month\s*sales?|open\.?\s*value|"
    r"opening\s*(?:stock\s*)?value|opening\s+(?:vailue|val\s*ue)|receipt\s*value|"
    r"pur\.?\s*\+?\s*sr\s*(?:value|val\s*ue)|"
    r"sales\s+value\s+on\s+prate|sale\s*\+?\s*pr\s*(?:value|val\s*ue)|"
    r"sales?\s*(?:stock\s*)?value|closing\s*(?:stock\s*)?value|"
    r"order\s*value|"
    r"avg\.?\s*\.?sal\.?\s*\.?val|act\.?\s*\.?sal\.?\s*\.?val|"
    r"(?:op|pur|sal|cl)\.?\s*\.?val|"
    r"goods\s+received\s+inv\.?\s*no)\b"
)
_LSTSL_FOOTER_PAIR_RE = re.compile(
    r"(?ix)"
    r"(last\s*month\s*sales?|open\.?\s*value|opening\s*(?:stock\s*)?value|"
    r"opening\s+(?:vailue|val\s*ue)|"
    r"receipt\s*value|pur\.?\s*\+?\s*sr\s*(?:value|val\s*ue)|"
    r"sales\s+value\s+on\s+prate|sale\s*\+?\s*pr\s*(?:value|val\s*ue)|"
    r"sales?\s*(?:stock\s*)?value|closing\s*(?:stock\s*)?value|"
    r"order\s*value|pend\.?\s*value)"
    r"\s*"
    r"([+-]?[0-9][0-9,]*(?:\.\d+)?)"
)
_LSTSL_FOOTER_IGNORE_KEYS = frozenset({"order_value", "pend_value"})


def _pdf_words_lstsl_value_footers_enabled() -> bool:
    """STOCK_PDF_WORDS_LSTSL_VALUE_FOOTERS — peel LstSL money footers.

    Default ON. Kill switch STOCK_PDF_WORDS_LSTSL_VALUE_FOOTERS=false.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_LSTSL_VALUE_FOOTERS", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _is_labeled_value_footer_name(name: Any) -> bool:
    """True for printed Sale/Closing/Open value footer labels (not SKUs)."""
    label = re.sub(r"\s+", " ", str(name or "")).strip()
    if not label:
        return False
    if _SKIP_VALUE_FOOTER_RE.match(label):
        return True
    return bool(
        _pdf_words_lstsl_value_footers_enabled()
        and _SKIP_LSTSL_VALUE_FOOTER_RE.match(label)
    )


def _labeled_value_footer_patterns() -> Tuple[
    Tuple[re.Pattern[str], str], ...
]:
    patterns = list(_LABELED_VALUE_FOOTERS)
    if _pdf_words_lstsl_value_footers_enabled():
        patterns.extend(_LSTSL_LABELED_VALUE_FOOTERS)
    return tuple(patterns)


def _footer_label_to_key(label: str) -> Optional[str]:
    """Map a printed footer label to totals key; Order/Pend are ignore-only."""
    cleaned = re.sub(r"\s+", " ", str(label or "")).strip()
    if not cleaned:
        return None
    if re.fullmatch(r"(?i)order\s*value", cleaned):
        return "order_value"
    if re.fullmatch(r"(?i)pend\.?\s*value", cleaned):
        return "pend_value"
    for pattern, key in _labeled_value_footer_patterns():
        if pattern.match(cleaned):
            return key
    return None


def _row_value_footer_parts(
    tokens: List[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[float]]:
    """Label and the single printed amount on a value-footer row."""
    from services.stock_header_resolver import parse_number

    parts: List[str] = []
    number: Optional[float] = None
    for tok in tokens or []:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        if not text:
            continue
        parsed = parse_number(text)
        if parsed is not None and re.fullmatch(
            r"-?\d+(?:\.\d+)?", text.replace(",", "")
        ):
            if number is not None:
                return None, None
            number = float(parsed)
            continue
        parts.append(text)
    if not parts:
        return None, None
    label = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return label, number


def _extract_labeled_value_footer_pairs(
    tokens: List[Dict[str, Any]],
) -> Tuple[bool, Dict[str, float]]:
    """Peel one or more label+amount pairs from an LstSL money footer row.

    Returns (is_footer_row, totals_fragment). Dual-label lines and Closing Value
    rows that also print Order/Pend chrome are dropped when only footer chrome
    remains after the pairs.
    """
    from services.stock_header_resolver import parse_number

    if not _pdf_words_lstsl_value_footers_enabled():
        return False, {}
    parts: List[str] = []
    for tok in tokens or []:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "").strip()
        if text:
            parts.append(text)
    if not parts:
        return False, {}
    blob = re.sub(r"\s+", " ", " ".join(parts)).strip()
    matches = list(_LSTSL_FOOTER_PAIR_RE.finditer(blob))
    if not matches:
        return False, {}
    found: Dict[str, float] = {}
    saw_footer = False
    for match in matches:
        key = _footer_label_to_key(match.group(1))
        amount = parse_number(match.group(2))
        if key is None or amount is None:
            continue
        saw_footer = True
        if key in _LSTSL_FOOTER_IGNORE_KEYS:
            continue
        found[key] = float(amount)
    if not saw_footer:
        return False, {}
    residual = _LSTSL_FOOTER_PAIR_RE.sub(" ", blob)
    residual = re.sub(r"[\[\]()|:]", " ", residual)
    residual = re.sub(
        r"(?i)\b(?:order|pend|value|sales|month|last|open|opening|"
        r"receipt|closing)\b",
        " ",
        residual,
    )
    residual = re.sub(r"[0-9,.\+\-]+", " ", residual)
    residual = re.sub(r"\s+", " ", residual).strip()
    if residual:
        return False, {}
    return True, found


def _split_labeled_value_footers(
    page_results: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
    """Drop printed Sale/Closing/Open value rows and keep their amounts."""
    totals: Dict[str, float] = {}
    cleaned: List[Dict[str, Any]] = []
    patterns = _labeled_value_footer_patterns()
    for page in page_results or []:
        kept: List[List[Dict[str, Any]]] = []
        for row in page.get("data_rows") or []:
            is_multi, multi_totals = _extract_labeled_value_footer_pairs(row)
            if is_multi:
                for key, number in multi_totals.items():
                    totals[key] = float(number)
                    logger.info(
                        "STOCK_PDF_WORDS_VALUE_FOOTER field=%s value=%s",
                        key,
                        number,
                    )
                continue
            label, number = _row_value_footer_parts(row)
            if label and number is not None and _is_labeled_value_footer_name(label):
                stored = False
                for pattern, key in patterns:
                    if pattern.match(label):
                        totals[key] = float(number)
                        logger.info(
                            "STOCK_PDF_WORDS_VALUE_FOOTER field=%s value=%s",
                            key,
                            number,
                        )
                        stored = True
                        break
                if not stored:
                    logger.info(
                        "STOCK_PDF_WORDS_VALUE_FOOTER skip label=%s", label
                    )
                continue
            kept.append(row)
        page_copy = dict(page)
        page_copy["data_rows"] = kept
        cleaned.append(page_copy)
    return cleaned, totals


def _company_from_division_banner(name: Any) -> Optional[str]:
    """Manufacturer line such as 'HIMALAYA ZEAL DIVISION (078)'."""
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    if not re.search(r"\bDIVISION\b", raw, re.I):
        return None
    cleaned = re.sub(r"\(\s*\d+\s*\)", "", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")
    if not cleaned or re.search(r"\d", cleaned) or len(cleaned) > 60:
        return None
    return cleaned


def _resolved_qty_only_columns_enabled() -> bool:
    """Op/Pur/Sale/Bal (or Cl) qty columns with no value headers.

    Default OFF. Stock & Sale Report style sheets print only qty columns and a
    money footer under those bands; requiring closing_value skipped the native
    word path and fell into OCR/Gemini with shifted Total Qty → sales.
    """
    return os.getenv(
        "STOCK_PDF_RESOLVED_QTY_ONLY_COLUMNS", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}




def _qty_column_footer_values_enabled() -> bool:
    """Map money-only footer rows under qty headers into totals (default OFF)."""
    return os.getenv(
        "STOCK_PDF_QTY_COLUMN_FOOTER_VALUES", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}




def _qty_column_footer_values_from_pages(
    page_results: List[Dict[str, Any]],
) -> Dict[str, Optional[float]]:
    """Report-level money printed under Op/Pur/Sale/Bal qty column centres.

    Qty-only Stock & Sale sheets often put opening/purchase/sales/closing value
    totals on a nameless row aligned to the qty headers. Never invents amounts;
    only reads printed numbers and maps by x-centre.
    """
    from services.stock_header_resolver import parse_number
    from services.stock_native_tables import resolver_ready

    summary: Dict[str, Optional[float]] = {}
    if not _qty_column_footer_values_enabled():
        return summary

    qty_to_value = {
        "opening_qty": "opening_value",
        "purchase_qty": "purchase_value",
        "sales_qty": "sales_value",
        "closing_qty": "closing_value",
    }
    for page in page_results or []:
        ready = resolver_ready(page.get("header_cells") or [])
        if not ready.get("resolved"):
            continue
        columns = [
            c
            for c in (ready.get("columns") or [])
            if isinstance(c, dict)
            and str(c.get("canonical") or "") in qty_to_value
            and c.get("x_center") is not None
        ]
        if len(columns) < 3:
            continue
        # Words path stores normalised 0..1 centres on both headers and tokens.
        bands: List[Tuple[str, float]] = []
        for col in columns:
            canon = str(col.get("canonical") or "")
            try:
                xf = float(col.get("x_center"))
            except (TypeError, ValueError):
                continue
            bands.append((canon, xf))
        if len(bands) < 3:
            continue
        # Median pitch across qty bands → tolerance for footer money x.
        ordered_xc = sorted(b[1] for b in bands)
        gaps = [
            ordered_xc[i + 1] - ordered_xc[i]
            for i in range(len(ordered_xc) - 1)
            if ordered_xc[i + 1] > ordered_xc[i]
        ]
        pitch = sorted(gaps)[len(gaps) // 2] if gaps else 0.08
        tol = max(0.04, 0.55 * pitch)

        for row in page.get("data_rows") or []:
            tokens = [t for t in row if isinstance(t, dict)]
            if not tokens:
                continue
            texts = [str(t.get("text") or "").strip() for t in tokens]
            if any(re.search(r"[A-Za-z]", t) for t in texts):
                continue
            nums: List[Tuple[float, float]] = []
            for tok in tokens:
                raw = str(tok.get("text") or "").strip()
                number = parse_number(raw)
                if number is None or tok.get("x") is None:
                    continue
                # Money footers are decimal (or large) amounts, not small ints.
                if "." not in raw and abs(float(number)) < 1000:
                    continue
                try:
                    xf = float(tok["x"])
                except (TypeError, ValueError):
                    continue
                nums.append((xf, float(number)))
            if len(nums) < 3:
                continue
            chosen: Dict[str, Tuple[float, float]] = {}
            for xf, number in nums:
                band = min(bands, key=lambda b: abs(b[1] - xf))
                dist = abs(band[1] - xf)
                if dist > tol:
                    continue
                value_key = qty_to_value[band[0]]
                prev = chosen.get(value_key)
                if prev is None or dist < prev[0]:
                    chosen[value_key] = (dist, number)
            if len(chosen) < 3:
                continue
            for key, (_dist, number) in chosen.items():
                summary[key] = number
            logger.info(
                "STOCK_PDF_QTY_COLUMN_FOOTER_VALUES keys=%s",
                sorted(summary.keys()),
            )
            return summary
    return summary




def _parse_op_s_lms_sal_q_printed_totals(
    text: str,
) -> Optional[Dict[str, float]]:
    """Read Sal Val / Stk.Valu footer totals from Stock and Sale Report (Period).

    Footer lines look like:
      1545  256  0  473  429  1372  57255.66 202811.6
    LMS is not receipts. Only the trailing decimal money pair is returned.
    """
    if not text or not re.search(r"\bLMS\b", text, re.I):
        return None
    if not re.search(r"\bsal\.?\s*q\b", text, re.I):
        return None
    from services.stock_header_resolver import parse_number

    for ln in reversed(text.splitlines()):
        if not re.search(r"\d+\.\d+", ln):
            continue
        if re.search(r"[A-Za-z]{3,}", ln) and not re.search(
            r"total|value|stk|sal", ln, re.I
        ):
            continue
        # Prefer full decimals (57255.66) before short \d{1,3} chunks.
        raw_nums = re.findall(
            r"-?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|-?\d+\.\d{1,2}|-?\d+",
            ln,
        )
        money: List[float] = []
        for raw in raw_nums:
            number = parse_number(raw)
            if number is None:
                continue
            if "." in raw or abs(float(number)) >= 1000:
                money.append(float(number))
        if len(money) < 2:
            continue
        sales_v, closing_v = money[-2], money[-1]
        if closing_v < sales_v:
            continue
        return {"sales_value": sales_v, "closing_value": closing_v}
    return None




def _items_from_resolved_word_columns(
    page_results: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Use header-resolved word columns when the specialised word builders miss.

    Requires opening, purchase, sales, and closing together so a partial header
    does not replace a later parser. Sales-return is optional (many pipe-ruled
    Op.Qnt/Pur.Qnt/Sl.Qnt/Cl.Qnt sheets omit it). Qty-only Op/Pur/Sale/Bal is
    optional behind STOCK_PDF_RESOLVED_QTY_ONLY_COLUMNS.
    """
    from services.stock_native_tables import resolver_ready

    needed_with_return = {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "sales_return_qty",
        "closing_qty",
        "closing_value",
    }
    needed_movement = {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "closing_qty",
        "closing_value",
    }
    needed_qty_only = {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "closing_qty",
    }
    cleaned_pages, labeled_totals = _split_labeled_value_footers(page_results)
    ready_pages = []
    qty_only = False
    for page in cleaned_pages:
        ready = resolver_ready(page.get("header_cells") or [])
        if not ready.get("resolved"):
            continue
        canons = {
            str(c.get("canonical") or "") for c in (ready.get("columns") or [])
        }
        has_value = bool(canons & {"closing_value", "sales_value", "opening_value"})
        if needed_with_return <= canons or (
            _resolved_movement_columns_enabled() and needed_movement <= canons
        ):
            ready_pages.append(page)
            if needed_with_return <= canons:
                logger.info(
                    "STOCK_PDF_WORDS_RESOLVED_COLUMNS match=with_sales_return"
                )
            else:
                logger.info(
                    "STOCK_PDF_WORDS_RESOLVED_COLUMNS match=op_pur_sl_cl"
                )
        elif (
            _resolved_movement_columns_enabled()
            and needed_qty_only <= canons
            and not has_value
        ):
            ready_pages.append(page)
            qty_only = True
            logger.info("STOCK_PDF_WORDS_RESOLVED_COLUMNS match=qty_only")
    if not ready_pages:
        return None
    items = build_items_from_pdf_page_results(ready_pages)
    kept: List[Dict[str, Any]] = []
    division_company: Optional[str] = None
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("product_name") or "").strip()
        if not name or _is_total_row_name(name) or _is_sheet_total_name(name):
            continue
        division = _company_from_division_banner(name)
        if division:
            division_company = division
            logger.info(
                "STOCK_PDF_WORDS_DIVISION_COMPANY company=%s", division
            )
            continue
        if _is_labeled_value_footer_name(name):
            logger.info(
                "STOCK_PDF_WORDS_VALUE_FOOTER product_skip name=%s", name[:60]
            )
            continue
        if re.match(
            r"(?i)^[\*\-#\s]*(?:near\s+expiry|scheme\s+on\s+product)\b",
            name,
        ):
            logger.info("STOCK_PDF_WORDS_LEGEND_SKIP name=%s", name[:60])
            continue
        from services.stock_native_tables import is_software_price_ad_name

        _has_movement = any(
            item.get(k) not in (None, "")
            for k in ("opening_qty", "sales_qty", "closing_qty")
        )
        if name.startswith("[") or is_software_price_ad_name(name) or re.search(
            r"software by|end of report|stock qt|total amount|total quantity|"
            r"company\s*total|value\s*->|qnt\s*->|"
            r"prepared\s+by|computer\s+generated|does\s+not\s+require\s+stamp|"
            r"\bDSTK\b|days\s+stock\s+on|\bCIN\s*No\b|\bPAN\s*No\b|\bGSTIN\b|"
            r"UAM/UDYAM|UDYAM-|\bARKAY\s+MEDICOS\b|"
            r"^manufacturer\s*(?:name\s*)?:|"
            r"^report\s*date\b|^page\s+\d+\s+of\s+\d+\b|"
            r"document\s*footer|footer\s*text",
            name,
            re.I,
        ):
            continue
        # Bare company banner (HIMALAYA / ZEAL) — not "HIMALAYA- 60306 AACTARIL…".
        if not _has_movement and re.match(r"^(?:himalaya|zeal)\s*-?\s*$", name, re.I):
            continue
        if re.fullmatch(r"[\d][\d,.\s]*", name) and not _has_movement:
            logger.info("STOCK_PDF_WORDS_AMOUNT_NAME_SKIP name=%s", name[:40])
            continue
        if _is_section_banner_item(item):
            logger.info("STOCK_PDF_WORDS_SECTION_SKIP name=%s", name[:60])
            continue
        # Company / division banners have a name but no movement numbers.
        # Keep printed zero-stock SKUs that still have a packing column.
        # Printed 0 is a real qty — do not treat all-zero product rows as banners.
        # Overlapped OCR (product + Document Footer) yields mixed-case junk
        # like "SHADTAoVAcRuIm SeYnP t" with foot/text fragments in packing.
        pack_blob = str(item.get("packing") or "")
        if re.search(r"(?i)\b(?:footer|f\s*o\s*o\s*t|t\s*e\s*x\s*t)\b", pack_blob):
            logger.info(
                "STOCK_PDF_WORDS_RESOLVED_COLUMNS drop_footer_pack name=%r pack=%r",
                name[:60],
                pack_blob[:40],
            )
            continue
        if re.search(r"[a-z][A-Z]|[A-Z]{2,}[a-z]{2,}[A-Z]", name) and re.search(
            r"(?i)o\s*v\s*a|a\s*c\s*r|f\s*o\s*o\s*t|seyn",
            name,
        ):
            logger.info(
                "STOCK_PDF_WORDS_RESOLVED_COLUMNS drop_garbled_name name=%r",
                name[:60],
            )
            continue
        # Himalaya/Zeal prefix name with no movement is a section banner (anuja).
        if not _has_movement and re.search(r"^himalaya\b|^zeal\b", name, re.I):
            continue
        # Bare company banner (HIMALAYA / ZEAL) — not "HIMALAYA- 60306 AACTARIL…".
        if re.match(r"^(?:himalaya|zeal)\s*-?\s*$", name, re.I):
            continue
        # Bare company banner (HIMALAYA / ZEAL) — not "HIMALAYA- 60306 AACTARIL…".
        if not _has_movement and re.match(r"^(?:himalaya|zeal)\s*-?\s*$", name, re.I):
            continue
        if re.fullmatch(r"[\d][\d,.\s]*", name) and not _has_movement:
            logger.info("STOCK_PDF_WORDS_AMOUNT_NAME_SKIP name=%s", name[:40])
            continue
        if _is_section_banner_item(item):
            logger.info("STOCK_PDF_WORDS_SECTION_SKIP name=%s", name[:60])
            continue
        # Company / division banners have a name but no movement numbers.
        # Keep printed zero-stock SKUs that still have a packing column.
        # Printed 0 is a real qty — do not treat all-zero product rows as banners.
        qty_vals = [
            item.get("opening_qty"),
            item.get("receipts_qty"),
            item.get("sales_qty"),
            item.get("closing_qty"),
        ]
        qty_blank = all(v in (None, "") for v in qty_vals)
        qty_all_zero = all(v in (None, "", 0, 0.0) for v in qty_vals)
        pack_raw = str(item.get("packing") or "").strip()
        # Misaligned first-column "0" under a brand banner is not a pack size.
        if pack_raw in {"0", "0.0", "0.00"} and _BRAND_SECTION_PREFIX_RE.match(name):
            item["packing"] = None
            pack_raw = ""
        # Brand/division line alone (no qtys). Track as active company section.
        if _BRAND_SECTION_PREFIX_RE.match(name):
            if qty_blank or (
                qty_all_zero
                and not _SECTION_PACK_WORD.search(name)
                and not pack_raw
            ):
                if _is_brand_section_pending_name(name) or (
                    2 <= len(name.split()) <= 4 and not re.search(r"\d", name)
                ):
                    division_company = name
                logger.info(
                    "STOCK_PDF_WORDS_BRAND_BANNER_SKIP name=%s company=%s",
                    name[:60],
                    (division_company or "")[:60],
                )
                continue
            if _brand_section_pending_skip_enabled():
                # Only peel "HIMALAYA ZENITH " / "HIMALYA DRUG " (brand + line).
                stripped = re.sub(
                    r"(?i)^hima(?:laya|lya)\s+\S+\s+",
                    "",
                    name,
                    count=1,
                ).strip()
                if (
                    stripped
                    and stripped.lower() != name.lower()
                    and re.search(r"[A-Za-z]", stripped)
                    and (
                        _SECTION_PACK_WORD.search(stripped)
                        or len(stripped.split()) >= 2
                    )
                ):
                    logger.info(
                        "STOCK_PDF_WORDS_BRAND_PREFIX_STRIP from=%s to=%s",
                        name[:60],
                        stripped[:60],
                    )
                    item["product_name"] = stripped
                    name = stripped
        if division_company and not str(item.get("company_name") or "").strip():
            item["company_name"] = division_company
            extra_co = item.setdefault("extra", {})
            if isinstance(extra_co, dict):
                extra_co["company_name"] = division_company
        if qty_blank:
            extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            pack_txt = str(item.get("packing") or "").strip()
            has_pack = bool(pack_txt) and pack_txt not in {"0", "0.0", "0.00", "-"}
            name_has_pack = bool(
                _SECTION_PACK_WORD.search(name) or _SECTION_PACK_GLUED.search(name)
            )
            name_tokens = len(re.findall(r"[A-Za-z0-9]+", name))
            # Zero-movement Particular(+Packing) SKUs stay; bare chrome does not.
            if (
                not has_pack
                and not name_has_pack
                and name_tokens < 3
                and all(
                    extra.get(k) in (None, "", 0, 0.0)
                    for k in (
                        "opening_value",
                        "receipts_value",
                        "sales_value",
                        "closing_value",
                    )
                )
                and item.get("closing_value") in (None, "", 0, 0.0)
            ):
                continue
        kept.append(item)
    if len(kept) < 3:
        return None
    logger.info("STOCK_PDF_WORDS_RESOLVED_COLUMNS rows=%s qty_only=%s", len(kept), qty_only)
    parsed: Dict[str, Any] = {
        "line_items": kept,
        "prefer_letterhead_stockist": True,
    }
    if qty_only:
        parsed["qty_only"] = True
    if division_company:
        parsed["company_name"] = division_company
    footer = _footer_totals_from_page_results(ready_pages)
    if labeled_totals:
        footer = dict(footer or {})
        footer.update(labeled_totals)
    if footer:
        parsed["footer_totals"] = footer
    return parsed


def _pdf_words_letterhead_meta_enabled() -> bool:
    """STOCK_PDF_WORDS_LETTERHEAD_META — banner company + printed address.

    Default ON. Kill switch STOCK_PDF_WORDS_LETTERHEAD_META=false.
    """
    return os.getenv("STOCK_PDF_WORDS_LETTERHEAD_META", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _op_qty_pur_sale_bal_meta_enabled() -> bool:
    """STOCK_PDF_WORDS_OP_QTY_PUR_SALE_BAL_META — default ON (kill switch).

    Tags Op.Qty|Pur.Qty|Sale.Qty|Bal qty grids and fills Seller/Manufacturer
    chrome so reconciliation can soft-skip known printed Bal gaps.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_OP_QTY_PUR_SALE_BAL_META", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _stockist_looks_like_qty_headers(name: Any) -> bool:
    """True when Op/Pur/Sale/Bal column chrome was parked as stockist_name."""
    s = re.sub(r"\s+", " ", str(name or "").strip())
    if not s:
        return False
    hits = 0
    for pat in (
        r"\bItem\s+Name\b",
        r"\bOp\.?\s*Qty\b",
        r"\bPur\.?\s*Qty\b",
        r"\bSale\.?\s*Qty\b",
        r"\bBal\.?\s*Qty\b",
        r"\bTotal\s+Qty\b",
        r"\bPack(?:ing)?\b",
    ):
        if re.search(pat, s, re.I):
            hits += 1
    return hits >= 2


def _letterhead_digits_are_fy_only(line: str) -> bool:
    """True when the only multi-digit runs are a FY/year paren like (2024-2025)."""
    s = str(line or "")
    without_fy = _LETTERHEAD_FY_RE.sub("", s)
    return not bool(re.search(r"\d{2,}", without_fy))


def _opening_received_issued_header_summary_enabled() -> bool:
    """STOCK_PDF_OPENING_RECEIVED_ISSUED_SUMMARY — labeled header money.

    Opening/Received/Issued/Closing sheets print Opening Value / Purchase /
    Sales / Closing Value / Sales Value On prate above the grid. Default ON.
    Kill switch: STOCK_PDF_OPENING_RECEIVED_ISSUED_SUMMARY=false.
    """
    return os.getenv(
        "STOCK_PDF_OPENING_RECEIVED_ISSUED_SUMMARY", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_OPENING_RECEIVED_ISSUED_HEADER_RE = re.compile(
    r"(?is)"
    r"(?:\bitem\s*name\b.+\bpack\b.+\bopening\b.+\breceived\b.+\bissued\b"
    r".+\bclosing\b)"
    r"|(?:\bopening\s+value\b.+\bclosing\s+value\b)"
    r"|(?:\bsales\s+value\s+on\s+prate\b)"
)

_OPENING_RECEIVED_ISSUED_PAIR_RE = re.compile(
    r"(?ix)"
    r"(?P<label>"
    r"opening\s+value|"
    r"closing\s+value|"
    r"sales\s+value\s+on\s+prate|"
    r"purchase\s+value|"
    r"purchase(?!\s+return)|"
    r"sales?(?!\s+value|\s+return)"
    r")"
    r"\s*[:=\-]?\s*"
    r"(?P<amount>[+-]?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|[+-]?\d+\.\d{2})"
)


def _pdf_text_from_bytes(file_bytes: Optional[bytes], max_pages: int = 3) -> str:
    if not file_bytes:
        return ""
    # Refuse non-PDF bytes — fitz can mis-read XLSX/ZIP streams as numeric junk
    # and falsely trigger LMS / Values footer detectors.
    if not bytes(file_bytes[:5]).startswith(b"%PDF"):
        return ""
    try:
        import fitz

        doc = fitz.open(stream=file_bytes, filetype="pdf")
        parts: List[str] = []
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            parts.append(page.get_text("text") or "")
        doc.close()
        return "\n".join(parts)
    except Exception:
        return ""


# Indian / western money tokens printed on stock statement footers.
# Indian grouping is last-3 then pairs of 2: 2,50,813 / 1,23,571 / 12,34,567.
_INDIAN_MONEY = r"\d{1,3}(?:,\d{2})*,\d{3}"
_FOOTER_MONEY_TOKEN = re.compile(
    r"(?<![\d.])("
    + _INDIAN_MONEY
    + r"|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"  # Western: 250,813.00
    + r"|\d+\.\d{2}"  # Plain decimal: 250325.29
    + r"|\d{4,}"  # Bare whole rupees: 250813
    + r")(?![\d.])"
)

# Same-line: Values: … 2,50,813 1,23,571 … — or stacked one-amount-per-line
# (Gmail/Data Spec Opg/Inw/Out/Clg forwards).
_VALUES_FOOTER_BLOCK = re.compile(
    r"(?is)\bValues?\b\s*(?::\s*[^\n]*)?\s*"
    r"("
    r"(?:[ \t]*"
    + _INDIAN_MONEY
    + r"[ \t]*\n){3}[ \t]*"
    + _INDIAN_MONEY
    + r"|"
    r"(?:[^\n]*\n){0,3}?"
    r"[^\n]*"
    + _INDIAN_MONEY
    + r"\s+"
    + _INDIAN_MONEY
    + r"[^\n]*"
    r")",
)

# "Total Values is based on PRate" / "Total Values" with western decimals
# under Opening|Inward|Sales|[Other]|Closing (qty-only grids).
_TOTAL_VALUES_PRATE_BLOCK = re.compile(
    r"(?is)\bTotal\s+Values?\b(?:\s+is\s+based\s+on\s+\w+)?"
    r"[^\n]*\n?"
    r"([^\n]*(?:\d+\.\d{2}|\d{1,3}(?:,\d{2})*,\d{3})[^\n]*)"
)

# Lone money amount printed below the Total Values / footnote band.
_STANDALONE_FOOTER_MONEY = re.compile(
    r"(?m)^\s*("
    + _INDIAN_MONEY
    + r"|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"
    + r"|\d+\.\d{2}"
    + r")\s*$"
)


def _parse_footer_money_token(raw: str) -> Optional[float]:
    text = str(raw or "").strip().replace("\u00a0", " ")
    if not text:
        return None
    from services.stock_header_resolver import parse_number

    number = parse_number(text.replace(",", ""))
    if number is None:
        return None
    # Footer aggregates are never tiny placeholder digits.
    if abs(float(number)) < 1.0:
        return None
    return float(number)


def _extract_standalone_footer_amounts(
    blob: str, *, after_pos: int = 0
) -> List[Dict[str, Any]]:
    """Preserve unlabeled money printed below a Total Values / footer band.

    Never guesses meaning — stores amount + raw location only.
    """
    found: List[Dict[str, Any]] = []
    if not blob or after_pos < 0:
        return found
    tail = blob[after_pos:]
    # Skip the Total Values money line itself; keep later lone amounts.
    lines = tail.splitlines()
    saw_total_values = False
    for idx, ln in enumerate(lines):
        if re.search(r"(?i)\btotal\s+values?\b", ln):
            saw_total_values = True
            continue
        if not saw_total_values and after_pos == 0:
            continue
        m = _STANDALONE_FOOTER_MONEY.match(ln)
        if not m:
            continue
        # Skip footnote / section headers that happen to be numeric-only.
        number = _parse_footer_money_token(m.group(1))
        if number is None:
            continue
        # Skip tiny placeholders; keep real rupee footers.
        if abs(number) < 100.0:
            continue
        raw_label = None
        if idx > 0:
            prev = lines[idx - 1].strip()
            if prev and re.search(r"[A-Za-z]", prev) and not re.search(
                r"(?i)\btotal\s+values?\b", prev
            ):
                raw_label = prev[:120]
        found.append(
            {
                "amount": float(number),
                "raw_label": raw_label,
                "source_location": "below_total_values_row",
                "raw_text": m.group(1),
            }
        )
    return found


def extract_universal_stock_footer_financials(text: str) -> Dict[str, Any]:
    """Universal stock-statement footer money band (layout-family, not stockist).

    Recognises:
    - ``Values: …`` / ``Values`` followed by 4 money amounts
      (Opening / Inward / Outward-Sales / Closing) — Zandra Opg/Inw/Out/Clg
    - ``Total Values is based on PRate`` with 4–5 money amounts under
      Opening / Inward / Sales / [Other] / Closing
    - Labeled Opening/Purchase/Sales/Closing value footers
    - Three unlabeled decimals above NEAR EXPIRY DETAIL (LMS/Sales/Closing)

    Returns only printed amounts. Never invents zeros.
    """
    out: Dict[str, Any] = {
        "opening_value": None,
        "inward_value": None,
        "receipts_value": None,
        "sales_value": None,
        "outward_value": None,
        "other_value": None,
        "closing_value": None,
        "lms_value": None,
        "source": None,
        "detected_columns": [],
        "raw_amounts": [],
        "standalone_amounts": [],
    }
    if not (text or "").strip():
        return out
    blob = str(text)

    def _amounts_from_chunk(chunk: str, *, keep_zero: bool = False) -> List[float]:
        amounts: List[float] = []
        for tok in _FOOTER_MONEY_TOKEN.findall(chunk):
            number = _parse_footer_money_token(tok)
            if number is not None:
                amounts.append(number)
                continue
            if keep_zero:
                try:
                    raw = float(str(tok).replace(",", ""))
                except (TypeError, ValueError):
                    continue
                if abs(raw) < 0.0005:
                    amounts.append(0.0)
        return amounts

    # 0) Total Values is based on PRate — Opening/Inward/Sales/[Other]/Closing.
    for match in _TOTAL_VALUES_PRATE_BLOCK.finditer(blob):
        chunk = match.group(0)
        # Prefer amounts on the Total Values line itself so a lone amount on
        # the next line (e.g. 157618.62) is not pulled into the money band.
        label_line = chunk.splitlines()[0] if chunk else chunk
        amounts = _amounts_from_chunk(label_line, keep_zero=True)
        if len(amounts) < 4:
            amounts = _amounts_from_chunk(chunk, keep_zero=True)
        if len(amounts) < 4:
            continue
        # Prefer last 5 (with Other) else last 4 — only from the Values line.
        band = amounts[-5:] if len(amounts) >= 5 else amounts[-4:]
        if len(band) == 5:
            out["opening_value"] = band[0]
            out["inward_value"] = band[1]
            out["receipts_value"] = band[1]
            out["sales_value"] = band[2]
            out["outward_value"] = band[2]
            out["other_value"] = band[3]
            out["closing_value"] = band[4]
            out["detected_columns"] = [
                "opening_value",
                "inward_value",
                "sales_value",
                "other_value",
                "closing_value",
            ]
        else:
            out["opening_value"] = band[0]
            out["inward_value"] = band[1]
            out["receipts_value"] = band[1]
            out["sales_value"] = band[2]
            out["outward_value"] = band[2]
            out["closing_value"] = band[3]
            out["detected_columns"] = [
                "opening_value",
                "inward_value",
                "sales_value",
                "closing_value",
            ]
        out["raw_amounts"] = list(band)
        out["source"] = "total_values_prate_money_band"
        out["standalone_amounts"] = _extract_standalone_footer_amounts(
            blob, after_pos=match.start() + len(label_line)
        )
        logger.info(
            "STOCK_FOOTER_FINANCIALS source=total_values_prate opening=%s "
            "inward=%s sales=%s other=%s closing=%s standalone=%s",
            out.get("opening_value"),
            out.get("inward_value"),
            out.get("sales_value"),
            out.get("other_value"),
            out.get("closing_value"),
            len(out.get("standalone_amounts") or []),
        )
        return out

    # 1) Values: … 2,50,813 1,23,571 1,54,994 2,32,294 (same line or stacked).
    values_label = re.compile(r"(?im)^\s*Values?\b\s*(?::[^\n]*)?")
    for label_m in values_label.finditer(blob):
        # Window covers same-line remainder + up to ~8 following lines.
        window = blob[label_m.end() : label_m.end() + 500]
        amounts = _amounts_from_chunk(window)
        if len(amounts) < 4:
            # Fall back to legacy block regex (same-line multi-amount).
            block_m = _VALUES_FOOTER_BLOCK.search(blob, label_m.start())
            if block_m:
                amounts = _amounts_from_chunk(block_m.group(0))
        if len(amounts) < 4:
            continue
        # First four after this Values label = Opening/Inward/Outward/Closing.
        four = amounts[:4]
        out["opening_value"] = four[0]
        out["inward_value"] = four[1]
        out["receipts_value"] = four[1]
        out["outward_value"] = four[2]
        out["sales_value"] = four[2]
        out["closing_value"] = four[3]
        out["raw_amounts"] = four
        out["source"] = "values_four_money_band"
        out["detected_columns"] = [
            "opening_value",
            "inward_value",
            "outward_value",
            "closing_value",
        ]
        out["standalone_amounts"] = _extract_standalone_footer_amounts(
            blob, after_pos=label_m.end()
        )
        logger.info(
            "STOCK_FOOTER_FINANCIALS source=values_four opening=%s inward=%s "
            "outward=%s closing=%s",
            four[0],
            four[1],
            four[2],
            four[3],
        )
        return out

    # 2) Labeled Opening/Purchase/Sales/Closing value lines.
    try:
        from services.sales_statement_extractor import _parse_labeled_stock_value_footer

        labeled = _parse_labeled_stock_value_footer(blob) or {}
    except Exception:
        labeled = {}
    if labeled:
        if labeled.get("opening_value") is not None:
            out["opening_value"] = float(labeled["opening_value"])
        if labeled.get("purchase_value") is not None:
            out["inward_value"] = float(labeled["purchase_value"])
            out["receipts_value"] = float(labeled["purchase_value"])
        if labeled.get("sales_value") is not None:
            out["sales_value"] = float(labeled["sales_value"])
            out["outward_value"] = float(labeled["sales_value"])
        if labeled.get("closing_value") is not None:
            out["closing_value"] = float(labeled["closing_value"])
        cols = [k for k, v in out.items() if v is not None and k.endswith("_value")]
        if cols:
            out["source"] = "labeled_stock_value_footer"
            out["detected_columns"] = cols
            out["raw_amounts"] = [
                out.get("opening_value"),
                out.get("inward_value"),
                out.get("sales_value"),
                out.get("closing_value"),
            ]
            return out

    # 3) LMS / Sales / Closing money above NEAR EXPIRY DETAIL.
    money = _money_footer_from_text_before_near_expiry(blob)
    if any(money.get(k) is not None for k in money):
        if money.get("lms_value") is not None:
            out["lms_value"] = money["lms_value"]
        if money.get("sales_value") is not None:
            out["sales_value"] = money["sales_value"]
            out["outward_value"] = money["sales_value"]
        if money.get("closing_value") is not None:
            out["closing_value"] = money["closing_value"]
        out["source"] = "lms_nearexp_money_footer"
        out["detected_columns"] = [
            k
            for k in ("lms_value", "sales_value", "closing_value")
            if out.get(k) is not None
        ]
        out["raw_amounts"] = [
            out.get("lms_value"),
            out.get("sales_value"),
            out.get("closing_value"),
        ]
        return out

    return out


def _image_footer_ocr_text(file_bytes: Optional[bytes]) -> str:
    """OCR the bottom band of a stock-statement image (jpg/png/webp).

    Used when Vision already mapped qty rows but Total Values / standalone
    money only appear in the footer chrome. Never invents amounts.
    """
    if not file_bytes:
        return ""
    head = file_bytes[:16]
    is_image = (
        head.startswith(b"\xff\xd8\xff")  # JPEG
        or head.startswith(b"\x89PNG\r\n\x1a\n")  # PNG
        or head[:4] == b"RIFF"  # WEBP container
        or head[:4] in {b"GIF8", b"II*\x00", b"MM\x00*"}
    )
    if not is_image:
        return ""
    try:
        from services.sales_statement_extractor import _ocr_image_footer_text

        # Slightly taller band so Total Values + standalone amount both fit.
        text = _ocr_image_footer_text(file_bytes, top_ratio=0.62) or ""
        if text.strip():
            logger.info(
                "STOCK_FOOTER_FINANCIALS source=image_footer_ocr chars=%s",
                len(text),
            )
        return text
    except Exception:
        logger.info("STOCK_FOOTER_FINANCIALS image_footer_ocr_failed")
        return ""


def _footer_financials_from_vision_total_rows(
    result: Dict[str, Any],
) -> Dict[str, Any]:
    """Build footer money from peeled vision TOTAL / Total Values rows.

    Remaps money parked in qty slots. Never invents — only copies mapped cells.
    """
    out: Dict[str, Any] = {
        "opening_value": None,
        "inward_value": None,
        "receipts_value": None,
        "sales_value": None,
        "outward_value": None,
        "other_value": None,
        "closing_value": None,
        "lms_value": None,
        "source": None,
        "detected_columns": [],
        "raw_amounts": [],
        "standalone_amounts": [],
    }
    if not isinstance(result, dict):
        return out
    extra = ((result.get("totals") or {}).get("extra") or {})
    rows = extra.get("vision_table_total_rows") or []
    if not isinstance(rows, list) or not rows:
        return out
    try:
        from services.stock_vision_table import _remap_total_values_money_parked_in_qty
    except Exception:
        return out

    named = [
        r
        for r in rows
        if isinstance(r, dict)
        and re.search(r"TOTAL|VALUES?", str(r.get("product_name") or ""), re.I)
    ]
    grand = [
        r
        for r in named
        if re.search(r"(?i)grand\s+total", str(r.get("product_name") or ""))
    ]
    printed = grand[-1] if grand else (named[-1] if named else None)
    if not isinstance(printed, dict):
        return out
    _remap_total_values_money_parked_in_qty(printed)

    def _num(key: str) -> Optional[float]:
        raw = printed.get(key)
        if raw is None and isinstance(printed.get("extra"), dict):
            raw = printed["extra"].get(key)
        try:
            return float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None

    opening = _num("opening_value")
    inward = _num("receipts_value")
    if inward is None and isinstance(printed.get("extra"), dict):
        try:
            pv = printed["extra"].get("purchase_value")
            inward = float(pv) if pv not in (None, "") else None
        except (TypeError, ValueError):
            inward = None
    sales = _num("sales_value")
    closing = _num("closing_value")
    other = None
    if isinstance(printed.get("extra"), dict):
        try:
            ov = printed["extra"].get("other_value")
            other = float(ov) if ov not in (None, "") else None
        except (TypeError, ValueError):
            other = None

    if sales is None and closing is None and opening is None:
        return out

    # Reject last-SKU peel that copied a product opening_value into totals
    # (e.g. TRIPHALA opening 11201.30 promoted to --Total-->> sales/opening).
    flags = []
    if isinstance(printed.get("extra"), dict):
        flags = list(printed["extra"].get("flags") or [])
    absorbed = "PACK_RATE_TOTAL_ABSORBED_PEEL" in flags or (
        "PACK_RATE_TOTAL_ABSORBED_MERGE" in flags
    )
    sales_mirrors_open = (
        opening is not None
        and sales is not None
        and abs(float(sales) - float(opening)) <= 0.05
    )
    no_movement_money = (closing is None or abs(float(closing or 0)) < 0.005) and (
        inward is None or abs(float(inward)) < 0.005
    )
    if absorbed and opening is not None and no_movement_money and (
        sales is None or sales_mirrors_open
    ):
        logger.info(
            "STOCK_FOOTER_FINANCIALS reject_absorbed_product_opening "
            "opening=%s sales=%s name=%r",
            opening,
            sales,
            str(printed.get("product_name") or "")[:40],
        )
        return out

    out["opening_value"] = opening
    out["inward_value"] = inward
    out["receipts_value"] = inward
    out["sales_value"] = sales
    out["outward_value"] = sales
    out["other_value"] = other
    out["closing_value"] = closing
    out["source"] = "vision_total_values_row"
    cols = []
    for key, val in (
        ("opening_value", opening),
        ("inward_value", inward),
        ("sales_value", sales),
        ("other_value", other),
        ("closing_value", closing),
    ):
        if val is not None:
            cols.append(key)
    out["detected_columns"] = cols
    out["raw_amounts"] = [opening, inward, sales, other, closing]
    # Standalone amounts already parked by a prior OCR pass.
    prior = extra.get("standalone_printed_amounts")
    if isinstance(prior, list) and prior:
        out["standalone_amounts"] = list(prior)
    logger.info(
        "STOCK_FOOTER_FINANCIALS source=vision_total_values_row opening=%s "
        "inward=%s sales=%s closing=%s",
        opening,
        inward,
        sales,
        closing,
    )
    return out


def _is_company_detail_op_closing_result(result: Dict[str, Any]) -> bool:
    """True for Company [Detail] OP+CLOSING parses with derived opening-closing sales."""
    if not isinstance(result, dict):
        return False
    extra = ((result.get("totals") or {}).get("extra") or {})
    if not isinstance(extra, dict):
        return False
    return (
        str(extra.get("extraction_method") or "") == "company_detail_op_closing_pdf"
        or str(extra.get("layout") or "") == "company_detail_op_closing"
    )


def apply_universal_stock_footer_financials(
    result: Dict[str, Any],
    *,
    file_bytes: Optional[bytes] = None,
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Fill missing aggregate money from printed footers; never invent zeros.

    Product-level sales_value/closing_value stay null on qty-only sheets.
    Aggregate totals are preserved under totals.* and totals.extra.*.
    """
    if not isinstance(result, dict):
        return result
    if result.get("multi_statement") and isinstance(result.get("statements"), list):
        result["statements"] = [
            apply_universal_stock_footer_financials(
                stmt, file_bytes=file_bytes, text=text
            )
            if isinstance(stmt, dict)
            else stmt
            for stmt in result["statements"]
        ]
        return result

    extra0 = ((result.get("totals") or {}).get("extra") or {})
    # Spreadsheet OP/PI/CLQty Total Value footers are already label-mapped
    # (OPVal/PIVal/SI Value/CLValue). Do not re-parse parked text into
    # unrelated aliases like outward_value or swap opening↔closing.
    if (
        str(extra0.get("extraction_method") or "") == "stock_sales_op_pi_clqty"
        or str(extra0.get("total_value_row_source") or "") == "xls_op_pi_clqty_total_value"
        or str(extra0.get("footer_financial_source") or "") == "xls_op_pi_clqty_total_value"
        # MediVision Sep/Aug Sa val Totals already mapped Sa val → sales,
        # Cl val → closing; LMS/NEAR-EXPIRY money peel would swap them.
        or str(extra0.get("total_row_source") or "") == "medivision_totals_footer"
        or str(extra0.get("total_row_source") or "") == "lms_nearexp_money_footer"
        or str(extra0.get("total_row_source") or "") == "printed_total"
        or str(extra0.get("extraction_method") or "")
        == "medivision_op_purc_sep_aug_sa_val"
        or str(extra0.get("extraction_method") or "")
        in {
            "pdf_words_lms_qty",
            "pdf_stacked_lms_nearexp",
            "marg_closing_mexp_photo",
        }
        or str(extra0.get("extraction_method") or "")
        == "stock_statement_purchase_free_shortage"
        or str(extra0.get("layout") or "")
        == "stock_statement_purchase_free_shortage"
    ):
        _mirror_line_value_sums_from_totals(result)
        _t = result.get("totals") if isinstance(result.get("totals"), dict) else {}
        _e = _t.get("extra") if isinstance(_t.get("extra"), dict) else {}
        _sv = _t.get("sales_value")
        if _sv in (None, "", 0, 0.0):
            _items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
            _lsv = sum(
                float(i.get("sales_value") or 0)
                for i in _items
                if isinstance(i, dict) and i.get("sales_value") not in (None, "", 0, 0.0)
            )
            if _lsv > 0:
                _t["sales_value"] = _lsv
                _e["sales_value_source"] = "line_item_sum_fallback"
                logger.info("STOCK_FOOTER_SALES_FALLBACK mapped_method line_sum=%s", _lsv)
        return result
    # Group Wise Recevied/Issue Value already has printed line + company money.
    _is_qty_only_free_columns = (
        extra0.get("qty_only")
        and str(extra0.get("extraction_method") or "")
        in {"pdf_words_free_columns", "pdf_words_lms_qty_free_columns"}
    )
    if (
        str(extra0.get("layout") or "") == "group_wise_received_issue_value"
        or str(extra0.get("extraction_method") or "")
        == "group_wise_received_issue_value"
        or (extra0.get("no_purchase_value") and not _is_qty_only_free_columns)
    ):
        _mirror_line_value_sums_from_totals(result)
        return result
    if _is_company_detail_op_closing_result(result):
        _mirror_line_value_sums_from_totals(result)
        return result
    if (
        str(extra0.get("extraction_method") or "")
        in {"swil_opbal_lastpurc_pdf", "swil_tax_pack_dump_near"}
        and extra0.get("has_printed_sales_value")
        and str(extra0.get("total_value_row_source") or "") == "footer_total_as_value"
    ):
        _mirror_line_value_sums_from_totals(result)
        _t = result.get("totals") if isinstance(result.get("totals"), dict) else {}
        _e = _t.get("extra") if isinstance(_t.get("extra"), dict) else {}
        _sv = _t.get("sales_value")
        if _sv in (None, "", 0, 0.0):
            _items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
            _lsv = sum(
                float(i.get("sales_value") or 0)
                for i in _items
                if isinstance(i, dict) and i.get("sales_value") not in (None, "", 0, 0.0)
            )
            if _lsv > 0:
                _t["sales_value"] = _lsv
                _e["sales_value_source"] = "line_item_sum_fallback"
                logger.info("STOCK_FOOTER_SALES_FALLBACK group_wise line_sum=%s", _lsv)
        return result
    # Op.Bal Dump/Near qty-only: no real money footer — keep secondary ISSUE
    # mirror on sales_value / line_sales_value_sum; skip OCR money peel.
    if (
        str(extra0.get("layout") or "") == "opbal_issue_closing"
        or str(extra0.get("opbal_layout") or "")
        in {
            "issue_closing_dump",
            "issue_closing_near",
            "issue_expiry_closing",
            "issue_shortage_expiry_closing",
        }
        or str(extra0.get("extraction_method") or "")
        in {
            "swilerp_page_split_vision",
            "swilerp_opbal_ocr_pages",
            "opbal_issue_closing_parser",
            "opbal_issue_closing_photo",
        }
        or str(extra0.get("total_row_format") or "").startswith("opbal_")
    ) and not extra0.get("money_footer_remapped") and (
        extra0.get("qty_only")
        or extra0.get("no_sales_value")
        or not extra0.get("has_printed_sales_value")
    ) and not (
        # A value-scale TOTAL row was already promoted to printed money
        # (ISSUE -> sales_value, CLOSING -> closing_value): keep it.
        extra0.get("has_printed_sales_value")
        and str(extra0.get("total_value_row_source") or "") == "footer_total_as_value"
    ) and not _is_qty_only_free_columns:
        totals0 = result.get("totals") if isinstance(result.get("totals"), dict) else {}
        if isinstance(totals0, dict):
            # Before clearing, check if line items have sales_value we can sum.
            _items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
            _line_sv_sum = sum(
                float(i.get("sales_value") or 0)
                for i in _items
                if isinstance(i, dict) and i.get("sales_value") not in (None, "", 0, 0.0)
            )
            if _line_sv_sum > 0:
                totals0["sales_value"] = _line_sv_sum
                extra0["sales_value_source"] = "line_item_sum_fallback"
                logger.info(
                    "STOCK_FOOTER_SALES_FALLBACK qty_only line_sum=%s items=%d",
                    _line_sv_sum,
                    sum(1 for i in _items if i.get("sales_value") not in (None, "", 0, 0.0)),
                )
            else:
                totals0["sales_value"] = None
            totals0["closing_value"] = None
            extra0["line_sales_value_sum"] = None
            extra0["line_closing_value_sum"] = None
        return result

    blob = str(text or "").strip()
    if not blob:
        blob = _pdf_text_from_bytes(file_bytes, max_pages=8)
    if not blob:
        # Also accept OCR/page text already parked on the result.
        for key in ("ocr_text", "page_text", "footer_text", "content_text"):
            val = extra0.get(key)
            if isinstance(val, str) and val.strip():
                blob = val
                break
    if not blob.strip() and file_bytes:
        # Image uploads: OCR the bottom band for Total Values / standalone money.
        blob = _image_footer_ocr_text(file_bytes)

    footer = extract_universal_stock_footer_financials(blob) if blob.strip() else {}
    if not footer.get("source"):
        # Fall back to already-mapped vision TOTAL / Total Values rows.
        footer = _footer_financials_from_vision_total_rows(result)
    if not footer.get("source"):
        # Totals may already hold printed money — still mirror UI sums.
        _mirror_line_value_sums_from_totals(result)
        # Fallback: compute totals.sales_value from line items when no footer found.
        _t = result.get("totals") if isinstance(result.get("totals"), dict) else {}
        _e = _t.get("extra") if isinstance(_t.get("extra"), dict) else {}
        _sv = _t.get("sales_value")
        if _sv in (None, "", 0, 0.0):
            _items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
            _line_sv_sum = sum(
                float(i.get("sales_value") or 0)
                for i in _items
                if isinstance(i, dict) and i.get("sales_value") not in (None, "", 0, 0.0)
            )
            if _line_sv_sum > 0:
                _t["sales_value"] = _line_sv_sum
                _e["sales_value_source"] = "line_item_sum_fallback"
                logger.info(
                    "STOCK_FOOTER_SALES_FALLBACK no_footer line_sum=%s items=%d",
                    _line_sv_sum,
                    sum(1 for i in _items if i.get("sales_value") not in (None, "", 0, 0.0)),
                )
        return result

    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        totals = {}
        result["totals"] = totals
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra

    def _missing(val: Any) -> bool:
        return val in (None, "")

    # Aggregate financials — fill only when currently missing (don't wipe good money).
    # Also replace bogus qty-sum sales_value (whole number ≈ sum(sales_qty)).
    try:
        sales_qty_sum = sum(
            float(i.get("sales_qty") or 0)
            for i in (result.get("line_items") or [])
            if isinstance(i, dict)
        )
    except (TypeError, ValueError):
        sales_qty_sum = 0.0
    try:
        cur_sales = (
            float(totals["sales_value"])
            if not _missing(totals.get("sales_value"))
            else None
        )
    except (TypeError, ValueError):
        cur_sales = None
    sales_is_qty_sum = (
        cur_sales is not None
        and sales_qty_sum > 0
        and abs(cur_sales - sales_qty_sum) < 0.51
    )
    # Tiny line_item_sum / opening-steal placeholder must not block a printed
    # Value in Rs. sales total (SSA purchase grids).
    sales_is_line_sum_placeholder = False
    try:
        footer_sales = (
            float(footer["sales_value"])
            if footer.get("sales_value") is not None
            else None
        )
    except (TypeError, ValueError):
        footer_sales = None
    if (
        cur_sales is not None
        and footer_sales is not None
        and footer_sales > 0
        and cur_sales > 0
        and footer_sales > max(cur_sales * 5.0, cur_sales + 1000.0)
        and str(extra.get("sales_value_source") or "")
        in {"", "line_item_sum", "None"}
    ):
        sales_is_line_sum_placeholder = True
    if str(extra.get("sales_value_source") or "") == "line_item_sum":
        sales_is_line_sum_placeholder = True

    # Detect column-shift: initial parser assigned lms_value to sales_value.
    # The universal footer (lms_nearexp_money_footer) distinguishes lms from sales;
    # trust it when the current totals.sales_value matches footer.lms_value.
    sales_is_lms_confused = False
    try:
        footer_lms = (
            float(footer["lms_value"])
            if footer.get("lms_value") is not None
            else None
        )
    except (TypeError, ValueError):
        footer_lms = None
    if (
        cur_sales is not None
        and footer_lms is not None
        and footer_sales is not None
        and abs(cur_sales - footer_lms) < 1.0
        and abs(footer_sales - footer_lms) > 1.0
    ):
        sales_is_lms_confused = True

    def _zero_placeholder(cur: Any, printed: Any) -> bool:
        # A 0.0 left by a qty-only grid is not printed money when the footer
        # prints a real (non-zero) amount.
        try:
            return (
                cur not in (None, "")
                and abs(float(cur)) < 0.005
                and printed not in (None, "")
                and abs(float(printed)) >= 1.0
            )
        except (TypeError, ValueError):
            return False

    try:
        footer_open = (
            float(footer["opening_value"])
            if footer.get("opening_value") is not None
            else None
        )
    except (TypeError, ValueError):
        footer_open = None
    sales_is_opening_steal = bool(
        footer.get("source") in {"values_four_money_band", "total_values_prate_money_band"}
        and cur_sales is not None
        and footer_open is not None
        and footer_sales is not None
        and abs(footer_open - footer_sales) > 1.0
        and abs(cur_sales - footer_open) < 1.0
        and str(extra.get("sales_value_source") or "")
        in {"", "None", "line_item_sum", "total_value_footer", "rate_column_total_value"}
    )

    if footer.get("sales_value") is not None and (
        _missing(totals.get("sales_value"))
        or sales_is_qty_sum
        or sales_is_opening_steal
        or _zero_placeholder(totals.get("sales_value"), footer.get("sales_value"))
        or sales_is_line_sum_placeholder
        or sales_is_lms_confused
    ):
        totals["sales_value"] = float(footer["sales_value"])
        extra["sales_value_source"] = str(
            footer.get("source") or "universal_stock_footer_financials"
        )
    if footer.get("sales_value") is not None:
        # Always stamp when footer printed sales money — even if totals already
        # held the value from Vision TOTAL promote (qty-only Sale* grids).
        extra["has_printed_sales_value"] = True
        if _missing(extra.get("sales_value")):
            extra["sales_value"] = float(footer["sales_value"])
    # When sales was lms-confused, closing is also shifted (holds footer's
    # sales_value instead of closing_value).
    closing_is_lms_shifted = False
    if sales_is_lms_confused and footer.get("closing_value") is not None:
        try:
            cur_closing = (
                float(totals["closing_value"])
                if not _missing(totals.get("closing_value"))
                else None
            )
        except (TypeError, ValueError):
            cur_closing = None
        if (
            cur_closing is not None
            and footer_sales is not None
            and abs(cur_closing - footer_sales) < 1.0
        ):
            closing_is_lms_shifted = True
    if footer.get("closing_value") is not None and (
        _missing(totals.get("closing_value"))
        or _zero_placeholder(totals.get("closing_value"), footer.get("closing_value"))
        or closing_is_lms_shifted
    ):
        totals["closing_value"] = float(footer["closing_value"])
        extra["closing_value_source"] = str(
            footer.get("source") or "universal_stock_footer_financials"
        )
    if footer.get("closing_value") is not None and _missing(extra.get("closing_value")):
        extra["closing_value"] = float(footer["closing_value"])
    if footer.get("opening_value") is not None:
        if _missing(totals.get("opening_value")):
            totals["opening_value"] = float(footer["opening_value"])
        if _missing(extra.get("opening_value")):
            extra["opening_value"] = float(footer["opening_value"])
    if footer.get("inward_value") is not None:
        if _missing(totals.get("receipts_value")):
            totals["receipts_value"] = float(footer["inward_value"])
        extra["inward_value"] = float(footer["inward_value"])
        if _missing(extra.get("receipts_value")):
            extra["receipts_value"] = float(footer["inward_value"])
        if _missing(extra.get("purchase_value")):
            extra["purchase_value"] = float(footer["inward_value"])
    if footer.get("outward_value") is not None:
        extra["outward_value"] = float(footer["outward_value"])
    if footer.get("other_value") is not None:
        extra["other_value"] = float(footer["other_value"])
    if footer.get("lms_value") is not None:
        extra["lms_value"] = float(footer["lms_value"])
        totals["lms_value"] = float(footer["lms_value"])

    extra["footer_financials"] = {
        k: footer.get(k)
        for k in (
            "opening_value",
            "inward_value",
            "outward_value",
            "other_value",
            "sales_value",
            "closing_value",
            "lms_value",
            "source",
            "detected_columns",
            "raw_amounts",
            "standalone_amounts",
        )
    }
    if footer.get("standalone_amounts"):
        extra["standalone_printed_amounts"] = list(footer["standalone_amounts"])
    extra["footer_financial_source"] = footer.get("source")
    extra["footer_detected_columns"] = list(footer.get("detected_columns") or [])
    # Completeness vs detected source columns (aggregate only).
    missing_cols: List[str] = []
    for col in footer.get("detected_columns") or []:
        if col == "opening_value" and _missing(totals.get("opening_value")) and _missing(
            extra.get("opening_value")
        ):
            missing_cols.append(col)
        elif col in {"inward_value", "receipts_value"} and _missing(
            extra.get("inward_value")
        ):
            missing_cols.append(col)
        elif col in {"outward_value", "sales_value"} and _missing(totals.get("sales_value")):
            missing_cols.append(col)
        elif col == "other_value" and _missing(extra.get("other_value")):
            missing_cols.append(col)
        elif col == "closing_value" and _missing(totals.get("closing_value")):
            missing_cols.append(col)
        elif col == "lms_value" and _missing(extra.get("lms_value")):
            missing_cols.append(col)
    extra["footer_financial_missing_columns"] = missing_cols
    extra["footer_financial_complete"] = not missing_cols
    # Never clobber a more specific statement total_row_source (e.g.
    # free_return_total_value / xls_grand_total) with a generic footer tag.
    if footer.get("source") and not extra.get("total_row_source"):
        extra["total_row_source"] = str(footer["source"])

    # Qty-only product grids: keep line money null (never coerce unknown → 0).
    _qty_only_sources = {
        "values_four_money_band",
        "total_values_prate_money_band",
    }
    if extra.get("qty_only") or footer.get("source") in _qty_only_sources:
        extra["qty_only"] = True
        # Keep printed statement VALUE footer (VALUE in 1,000s / TOTAL VALUE).
        if not extra.get("has_printed_sales_value"):
            extra["no_sales_value"] = True
            extra["no_closing_value"] = True
        else:
            # Footer captured real money totals — clear qty_only so the portal
            # uses the extracted sales_value instead of falling back to rate×qty.
            extra["qty_only"] = False
            extra["product_rows_qty_only"] = True
        for it in result.get("line_items") or []:
            if not isinstance(it, dict):
                continue
            for key in ("opening_value", "receipts_value", "sales_value", "closing_value"):
                val = it.get(key)
                if val in (0, 0.0):
                    it[key] = None
                elif val not in (None, ""):
                    try:
                        number = float(val)
                    except (TypeError, ValueError):
                        it[key] = None
                        continue
                    sq = it.get("sales_qty")
                    cq = it.get("closing_qty")
                    if key == "sales_value" and sq is not None:
                        try:
                            if abs(number - float(sq)) < 0.001:
                                it[key] = None
                        except (TypeError, ValueError):
                            pass
                    if key == "closing_value" and cq is not None:
                        try:
                            if abs(number - float(cq)) < 0.001:
                                it[key] = None
                        except (TypeError, ValueError):
                            pass

    # UI reads line_*_value_sum — mirror printed footer money when lines are qty-only.
    _mirror_line_value_sums_from_totals(result)

    # Fallback: compute totals.sales_value from line items when footer didn't yield one.
    if _missing(totals.get("sales_value")) or totals.get("sales_value") in (0, 0.0):
        items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
        if _line_has_nonzero_money(items, "sales_value"):
            line_sv_sum = sum(
                float(i.get("sales_value") or 0)
                for i in items
                if isinstance(i, dict) and i.get("sales_value") not in (None, "", 0, 0.0)
            )
            if line_sv_sum > 0:
                totals["sales_value"] = line_sv_sum
                extra["sales_value_source"] = "line_item_sum_fallback"
                logger.info(
                    "STOCK_FOOTER_SALES_FALLBACK line_sum=%s items_with_value=%d",
                    line_sv_sum,
                    sum(1 for i in items if i.get("sales_value") not in (None, "", 0, 0.0)),
                )

    logger.info(
        "STOCK_FOOTER_FINANCIALS_APPLIED source=%s opening=%s inward=%s sales=%s "
        "closing=%s complete=%s",
        footer.get("source"),
        totals.get("opening_value") or extra.get("opening_value"),
        extra.get("inward_value"),
        totals.get("sales_value"),
        totals.get("closing_value"),
        extra.get("footer_financial_complete"),
    )
    return result


def _line_has_nonzero_money(items: List[Dict[str, Any]], key: str) -> bool:
    """True when any product row carries a non-zero printed money cell.

    Vision qty-only grids often stamp sales_value/closing_value as 0.0 for
    missing columns — that must not block mirroring printed footer totals
    into line_*_value_sum for the UI.
    """
    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw = item.get(key)
        if raw in (None, ""):
            continue
        try:
            if abs(float(raw)) >= 0.005:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _mirror_line_value_sums_from_totals(result: Dict[str, Any]) -> None:
    """When product rows have no money, mirror totals.* into line_*_value_sum for UI.

    Never invents amounts — only copies already-printed aggregate totals.
    Overwrites stale 0.0 line sums left by qty-only Vision rows.
    """
    if not isinstance(result, dict):
        return
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    has_sv = _line_has_nonzero_money(items, "sales_value")
    has_cv = _line_has_nonzero_money(items, "closing_value")
    if not has_sv and not _stvr_missing(totals.get("sales_value")):
        try:
            sv = float(totals["sales_value"])
            extra["line_sales_value_sum"] = sv
            extra["line_sales_value_sum_source"] = str(
                extra.get("sales_value_source")
                or extra.get("footer_financial_source")
                or "totals_sales_value"
            )
            logger.info(
                "STOCK_LINE_VALUE_SUM_MIRROR field=sales_value value=%s source=%s",
                sv,
                extra["line_sales_value_sum_source"],
            )
        except (TypeError, ValueError):
            pass
    if not has_cv and not _stvr_missing(totals.get("closing_value")):
        try:
            cv = float(totals["closing_value"])
            extra["line_closing_value_sum"] = cv
            extra["line_closing_value_sum_source"] = str(
                extra.get("closing_value_source")
                or extra.get("footer_financial_source")
                or "totals_closing_value"
            )
            logger.info(
                "STOCK_LINE_VALUE_SUM_MIRROR field=closing_value value=%s source=%s",
                cv,
                extra["line_closing_value_sum_source"],
            )
        except (TypeError, ValueError):
            pass


def force_total_value_into_line_sales_sum(result: Dict[str, Any]) -> Dict[str, Any]:
    """Strict rule: ISSUE/SALE qty present → last TOTAL VALUE money → line_sales_value_sum.

    Layout-family (Opening|Purchase|SaleReturn|…|Sale/ISSUE|Closing + TOTAL QTY /
    TOTAL VALUE, or any sheet that already peeled TOTAL VALUE). Never invents;
    never leaves null / unavailable_no_line_values when printed money exists.
    """
    if not isinstance(result, dict):
        return result
    if result.get("multi_statement") and isinstance(result.get("statements"), list):
        result["statements"] = [
            force_total_value_into_line_sales_sum(stmt)
            if isinstance(stmt, dict)
            else stmt
            for stmt in result["statements"]
        ]
        return result

    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return result

    # SwilERP Retrn qty-only: Sales Qty Total is already mirrored as sales_value.
    # Never remap Surplus/Shortage/Opening footer digits via TOTAL VALUE peel.
    _method0 = str(extra.get("extraction_method") or "")
    _layout0 = str(extra.get("layout") or "")
    if (
        _method0 == "swilerp_retrn_sales_stock"
        or _layout0 == "swilerp_retrn_sales_stock"
        or str(extra.get("total_row_format") or "").startswith("swilerp_retrn")
        or _is_company_detail_op_closing_result(result)
    ):
        return result

    def _as_f(v: Any) -> Optional[float]:
        try:
            if v in (None, ""):
                return None
            return float(v)
        except (TypeError, ValueError):
            return None

    sales_qty = _as_f(totals.get("sales_qty"))
    if sales_qty is None:
        sales_qty = _as_f(extra.get("sales_qty"))
    # ISSUE/SALE qty must be present (printed footer or line-derived).
    # A bare 0.0 from an absent qty footer is not a printed total — prefer lines.
    line_sq = 0.0
    for it in result.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        q = _as_f(it.get("sales_qty"))
        if q is not None:
            line_sq += q
    if (sales_qty is None or abs(float(sales_qty)) < 0.001) and line_sq > 0.001:
        sales_qty = line_sq
        totals["sales_qty"] = float(line_sq)
        extra["sales_qty"] = float(line_sq)
        extra["sales_qty_source"] = extra.get("sales_qty_source") or "line_sales_qty_sum"
        logger.info(
            "STOCK_FORCE_TOTAL_VALUE_LINE_SALES_QTY_FROM_LINES sales_qty=%s",
            line_sq,
        )
    if sales_qty is None:
        return result

    # Prefer already-recovered totals.sales_value when money-like and ≠ ISSUE qty.
    sv = _as_f(totals.get("sales_value"))
    if sv is not None and (
        not _stvr_money_like(sv) or abs(sv - float(sales_qty)) < 0.01
    ):
        # ISSUE qty parked as sales_value — not money.
        if not extra.get("has_printed_sales_value") and not str(
            extra.get("total_value_row_source") or ""
        ):
            sv = None
        elif abs(sv - float(sales_qty)) < 0.01 and not _stvr_money_like(sv):
            sv = None

    # Peel last TOTAL VALUE / Total Value row when sales_value still empty.
    if sv is None or not _stvr_money_like(sv):
        val_row = None
        for row in extra.get("vision_table_total_rows") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("product_name") or "")
            if re.search(r"(?i)\btotal\s*(?:value|values|amount|amt)\b", name):
                val_row = row
        if val_row is None:
            for row in result.get("line_items") or []:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("product_name") or "")
                if re.search(r"(?i)^\s*total\s*(?:value|values)\b", name):
                    val_row = row
        if isinstance(val_row, dict):
            rex = val_row.get("extra") if isinstance(val_row.get("extra"), dict) else {}
            for raw in (
                val_row.get("sales_value"),
                rex.get("sales_value"),
                val_row.get("sales_qty"),
                rex.get("sales_qty"),
            ):
                num = _as_f(raw)
                if (
                    num is not None
                    and _stvr_money_like(num)
                    and abs(num - float(sales_qty)) > 0.51
                ):
                    sv = float(num)
                    break

    if sv is None or not _stvr_money_like(sv):
        return result

    # Never ISSUE qty as money.
    if abs(float(sv) - float(sales_qty)) < 0.01:
        return result

    # Mid-list / absorbed false TOTAL (Pack|Rate peel or truncated Vision):
    # when line items already sum to much more money than the candidate footer,
    # keep the line sum — never replace it with the smaller mid-total.
    line_sv_sum = 0.0
    line_sv_n = 0
    for it in result.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        num = _as_f(it.get("sales_value"))
        if num is None:
            continue
        line_sv_sum += float(num)
        line_sv_n += 1
    if (
        line_sv_n >= 3
        and line_sv_sum > 1.0
        and float(sv) + 0.51 < 0.5 * line_sv_sum
    ):
        logger.info(
            "STOCK_FORCE_TOTAL_VALUE_REJECT_MID_FOOTER "
            "footer=%s line_sum=%s n=%s",
            sv,
            round(line_sv_sum, 2),
            line_sv_n,
        )
        sv = float(line_sv_sum)
        extra["sales_value_source"] = "line_sales_value_sum"
        extra["total_value_row_source"] = "line_sales_value_sum_mid_footer_rejected"

    # Capture before we stamp has_printed_sales_value below.
    already_printed_footer = bool(extra.get("has_printed_sales_value")) or (
        "printed" in str(extra.get("total_row_source") or "").lower()
        or str(extra.get("total_row_source") or "").startswith("main_stock")
    )
    totals["sales_value"] = float(sv)
    extra["has_printed_sales_value"] = True
    # Preserve product-row money sum for gap detection, but when a printed
    # TOTAL VALUE footer is already on totals, line_sales_value_sum must keep
    # that footer money — partial line sums must not replace it.
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    if _line_has_nonzero_money(items, "sales_value"):
        try:
            product_sv = round(
                sum(float(i.get("sales_value") or 0) for i in items), 2
            )
        except (TypeError, ValueError):
            product_sv = None
        if product_sv is not None:
            extra["product_line_sales_value_sum"] = product_sv
        if already_printed_footer and (
            product_sv is None or abs(float(sv) - float(product_sv)) > 0.51
        ):
            extra["line_sales_value_sum"] = float(sv)
            extra["line_sales_value_sum_source"] = "total_value_footer"
        elif product_sv is not None:
            extra["line_sales_value_sum"] = product_sv
            extra["line_sales_value_sum_source"] = "product_line_items"
        else:
            extra["line_sales_value_sum"] = float(sv)
            extra["line_sales_value_sum_source"] = "total_value_footer"
    else:
        extra["line_sales_value_sum"] = float(sv)
        extra["line_sales_value_sum_source"] = str(
            extra.get("sales_value_source")
            or extra.get("total_value_row_source")
            or "total_value_footer"
        )
    if not str(extra.get("sales_value_source") or "").strip():
        extra["sales_value_source"] = "total_value_footer"
    if not str(extra.get("line_sales_value_sum_source") or "").strip():
        extra["line_sales_value_sum_source"] = str(
            extra.get("sales_value_source")
            or extra.get("total_value_row_source")
            or "total_value_footer"
        )
    # Drop stale unavailable marker.
    if extra.get("line_sales_value_sum_source") == "unavailable_no_line_values":
        extra["line_sales_value_sum_source"] = "total_value_footer"
    # Keep nested USQV validation in sync so Postman search does not show null.
    usqv = extra.get("universal_sales_qty_value_fallback")
    if isinstance(usqv, dict):
        val = usqv.get("validation")
        if isinstance(val, dict):
            val["line_sales_value_sum"] = float(sv)
            val["totals_sales_value"] = float(sv)
            printed_sv = _as_f(val.get("printed_sales_value"))
            if printed_sv is not None:
                val["sales_value_mismatch"] = abs(printed_sv - float(sv)) > 0.51
            val["unresolved"] = bool(
                val.get("sales_qty_mismatch") or val.get("sales_value_mismatch")
            )
    logger.info(
        "STOCK_FORCE_TOTAL_VALUE_LINE_SALES_SUM sales_qty=%s "
        "line_sales_value_sum=%s source=%s",
        sales_qty,
        sv,
        extra.get("line_sales_value_sum_source"),
    )
    return result


# ---------------------------------------------------------------------------
# Sales Total Value Recovery Fallback (layout-family, not stockist-named)
# ---------------------------------------------------------------------------

_SALES_TOTAL_LABEL_RE = re.compile(
    r"(?ix)^\s*(?:[-–—_=.*]{0,4}\s*)?"
    r"(?:(?:firm|company|division|page|sub)\s+)?"
    r"(?:"
    r"total\s+values?(?:\s+is\s+based\s+on\s+\w+)?"
    r"|grand\s+totals?(?:\s+value|\s+amt|\s+amount)?"
    r"|net\s+sales?(?:\s+value)?"
    r"|total\s+sales?(?:\s+value)?"
    r"|sales?\s+totals?(?:\s+value)?"
    r"|g\.?\s*totals?"
    # Division / section money bands: "Total (HM3)" with amounts on later lines.
    r"|totals?\s*\([^)]{0,32}\)"
    r")"
    # ")" from Total (HM3) is non-word; allow end/space/digit after label.
    r"(?:\b|(?=\s|$)|(?=[\d\-]))"
)

_SALES_TOTAL_QTY_LABEL_RE = re.compile(
    r"(?ix)^\s*(?:total\s+(?:quantity|qty|qnt)|quantity\s+total)\b"
)


def _sales_total_value_recovery_enabled() -> bool:
    """STOCK_SALES_TOTAL_VALUE_RECOVERY — recover missing/rejected sales totals.

    Default ON. Kill switch: false.
    """
    return os.getenv("STOCK_SALES_TOTAL_VALUE_RECOVERY", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _stvr_as_float(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _stvr_money_like(value: Any) -> bool:
    """True for printed money (decimals or large whole rupees), not small qty."""
    num = _stvr_as_float(value)
    if num is None or abs(num) < 1.0:
        return False
    if abs(num - round(num)) > 0.001:
        return True
    return abs(num) >= 100.0


def _stvr_ssa_qty_footer_blocks_shift(
    result: Dict[str, Any], totals_sales_qty: Any
) -> bool:
    """True when totals.sales_qty is a printed SSA sales-qty footer, not rupees."""
    if not isinstance(result, dict):
        return False
    num = _stvr_as_float(totals_sales_qty)
    if num is None:
        return False
    if abs(num - round(num)) > 0.001:
        return False
    title = str(result.get("report_title") or "")
    extra = {}
    totals = result.get("totals")
    if isinstance(totals, dict):
        extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    if not (
        re.search(r"STOCK\s*&\s*SALES\s+ANALYSIS", title, re.I)
        or extra.get("qty_only")
        or str(extra.get("extraction_method") or "") in {
            "stock_sales_analysis_geometry",
            "stock_sales_analysis",
            "ssa_sales_free_columns",
        }
        or extra.get("total_row_source") == "printed_footer"
    ):
        return False
    return True


def _stvr_has_decimal_money(amounts: List[float]) -> bool:
    """True when at least one amount has a non-zero paisa fraction (rupees)."""
    for amount in amounts or []:
        try:
            if abs(float(amount) - round(float(amount))) > 0.001:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _stvr_label_claims_money(label: str) -> bool:
    """TOTAL VALUE / GRAND TOTAL AMT / NET SALES — not bare qty GRAND TOTAL."""
    key = str(label or "")
    if not key.strip():
        return False
    return bool(
        re.search(
            r"(?i)\b(?:total\s+values?(?:\s+is\s+based\s+on\s+\w+)?|"
            r"value\s+total|grand\s+totals?\s*(?:value|amt|amount)"
            r"|net\s+sales?|total\s+sales?\s*(?:value|amt|amount)?"
            r"|sales?\s+totals?\s*(?:value|amt|amount)?|(?:rs\.?|inr)\b)",
            key,
        )
        or re.search(r"(?i)\b(?:value|amt|amount|prate)\b", key)
    )


def _stvr_headers_have_value_column(header_cells: List[Any]) -> bool:
    for cell in header_cells or []:
        text = str(cell or "").replace("\n", " ").strip()
        if re.search(r"(?i)\b(?:value|amt|amount|rs\.?)\b", text):
            # Closing Balance / Opening Balance are qty headers, not money.
            if re.search(r"(?i)\bbalance\b", text) and not re.search(
                r"(?i)\b(?:value|amt|amount)\b", text
            ):
                continue
            if re.search(
                r"(?i)\b(?:qty|quantity|qnt|balance)\b", text
            ) and not re.search(r"(?i)\b(?:value|amt|amount)\b", text):
                continue
            return True
    return False


def _stvr_candidate_is_qty_footer(
    label: str,
    amounts: List[float],
    *,
    has_value_header: bool = False,
) -> bool:
    """Reject TOTAL QUANTITY / bare GRAND TOTAL qty bands as sales/closing value."""
    if _SALES_TOTAL_QTY_LABEL_RE.match(str(label or "")):
        return True
    if re.search(r"(?i)\b(?:total|grand)\s+(?:quantity|qty|qnt)\b", str(label or "")):
        return True
    # Closing Balance / Issue Qty style labels are never money.
    if re.search(
        r"(?i)\b(?:closing\s+balance|opening\s+balance|issue\s+qty|"
        r"total\s+qty|quantity\s+total)\b",
        str(label or ""),
    ):
        return True
    if _stvr_label_claims_money(label):
        return False
    if has_value_header and _stvr_has_decimal_money(amounts):
        return False
    if has_value_header and any(_stvr_money_like(a) for a in amounts or []):
        # Explicit Value/Amt column + money-shaped cell under TOTAL VALUE family.
        # Bare GRAND TOTAL on a qty+value grid with decimals is handled above;
        # whole-only under Value headers can still be rupees (8516 / 20900).
        if _stvr_label_claims_money(label) or re.search(
            r"(?i)\b(?:total\s+value|grand\s+totals?\s*(?:value|amt)?)\b",
            str(label or ""),
        ):
            return False
    # Bare GRAND TOTAL / TOTAL SALES with whole-number-only cells = qty footer
    # (e.g. Total Qty 50200 + Issue 10453 misread as sales/closing value).
    if not _stvr_has_decimal_money(amounts):
        if not has_value_header:
            return True
        if not _stvr_label_claims_money(label) and re.search(
            r"(?i)^\s*(?:grand\s+)?totals?\b", str(label or "")
        ):
            return True
    return False


def _stvr_missing(value: Any) -> bool:
    return value in (None, "")


def _stvr_parse_numbers(cells: List[Any]) -> List[float]:
    out: List[float] = []
    for cell in cells:
        text = str(cell or "").strip().replace("\u00a0", " ").replace(",", "")
        if not text or re.fullmatch(r"[-–—]+", text):
            continue
        num = _parse_footer_money_token(text)
        if num is None:
            # Allow small zeros / whole qtys that sit beside money on TOTAL VALUE.
            try:
                raw = float(text)
            except (TypeError, ValueError):
                continue
            if abs(raw) < 0.0005:
                out.append(0.0)
            continue
        out.append(float(num))
    return out


def _stvr_label_priority(label: str) -> int:
    key = re.sub(r"[^a-z0-9]+", "", str(label or "").lower())
    if "grandtotal" in key and any(tok in key for tok in ("value", "amt", "amount")):
        return 4
    if "grandtotal" in key:
        # Bare GRAND TOTAL is often a qty band — rank below explicit VALUE rows.
        return 2
    if "netsales" in key or "salestotal" in key or "totalsales" in key:
        return 3
    if "totalvalue" in key:
        return 3
    if key.startswith("total") or "total" in key:
        return 1
    return 0


def _stvr_pick_sales_closing_from_amounts(
    amounts: List[float],
    *,
    sale_idx: Optional[int] = None,
    close_idx: Optional[int] = None,
    require_money: bool = True,
) -> Tuple[Optional[float], Optional[float]]:
    """Map TOTAL VALUE numeric cells to sales/closing using header indices when known."""
    if not amounts:
        return None, None
    sales: Optional[float] = None
    closing: Optional[float] = None

    def _accept(cand: float) -> bool:
        if require_money:
            return _stvr_money_like(cand)
        return abs(cand) >= 1.0 or _stvr_money_like(cand)

    if sale_idx is not None and 0 <= sale_idx < len(amounts):
        cand = amounts[sale_idx]
        if _accept(cand):
            sales = float(cand)
    if close_idx is not None and 0 <= close_idx < len(amounts):
        cand = amounts[close_idx]
        if _accept(cand):
            closing = float(cand)
    if sales is not None and closing is not None:
        return sales, closing
    # No / partial header geometry: prefer last two money-like amounts.
    # Keep any header-resolved side and only fill the missing one.
    money = [a for a in amounts if _stvr_money_like(a)]
    if len(money) >= 2:
        sales_cand = float(money[-2])
        closing_cand = float(money[-1])
        # Sale|Free|Return|Others|Closing money footers print signed Others
        # immediately before Closing. money[-2] must not become sales_value.
        if len(money) >= 3 and sales_cand < 0:
            mid = [float(a) for a in money[:-2]]
            picked: Optional[float] = None
            if mid:
                positives_mid = [a for a in mid if a > 0]
                # PyMuPDF often splits TOTAL so the band already starts at
                # Sale|Free|Return (no Opening/Purchase). Sale dwarfs Free.
                if (
                    len(positives_mid) >= 2
                    and len(mid) <= 4
                    and positives_mid[0]
                    >= max(positives_mid[1] * 5.0, positives_mid[1] + 100.0)
                ):
                    picked = float(positives_mid[0])
                elif len(mid) >= 3:
                    # Drop opening + purchase; Sale is first outward money.
                    band = mid[2:]
                    positives = [a for a in band if a > 0]
                    if positives:
                        picked = float(positives[0])
                elif len(mid) >= 2:
                    band = mid[1:]
                    positives = [a for a in band if a > 0]
                    if positives:
                        picked = float(positives[0])
                else:
                    positives = [a for a in mid if a > 0]
                    if positives:
                        picked = float(positives[0])
            if picked is not None:
                sales_cand = picked
        if sales is None:
            sales = sales_cand
        if closing is None:
            closing = closing_cand
        return sales, closing
    if len(money) == 1:
        if sales is None:
            sales = float(money[0])
        return sales, closing
    # Never fall back to raw whole qty cells as rupees.
    if require_money:
        return sales, closing
    if len(amounts) >= 2:
        if sales is None:
            sales = float(amounts[-2])
        if closing is None:
            closing = float(amounts[-1])
        return sales, closing
    if len(amounts) == 1:
        if sales is None:
            sales = float(amounts[0])
        return sales, closing
    return sales, closing


def _stvr_header_is_sale_free_or_return(text: str) -> bool:
    """True for Sale Free / Approx Sale Free / Sale Return — not primary Sale."""
    key = str(text or "").replace("\n", " ").strip()
    if not key:
        return False
    if re.search(
        r"(?i)\bsales?\s*(?:free|fre)\b|\bapprox(?:imate)?\s*sales?\s*free\b|"
        r"\bp\s*sales?\s*free\b|\bsfree\b",
        key,
    ):
        return True
    if re.search(
        r"(?i)\bsales?\s*ret|\bsales?\s*rtn|\bsale\s*retu|\bsaleret\b|"
        r"\breturn\b|\bretrn\b",
        key,
    ):
        return True
    return False


def _stvr_header_is_primary_sale(text: str) -> bool:
    """Primary Sale / Sale* / Sale Qty / Sale Value — not Free/Return."""
    key = str(text or "").replace("\n", " ").strip()
    if not key or _stvr_header_is_sale_free_or_return(key):
        return False
    return bool(
        re.search(
            r"(?i)^(?:sale|sales)(?:\s*\*)?(?:\s*(?:qty|quantity|value|amt|ap\w*))?$|"
            r"\bsale\s*quantity\b|\bsales?\s*qty\b|"
            r"\bsales?\s*(?:value|amt|amount)\b|"
            r"\bissue\s*(?:qty|value|amt|amount)?\b",
            key,
        )
    )


def _stvr_coalesce_header_tokens(header_cells: List[Any]) -> List[str]:
    """Rejoin space-split Sale/Purchase Free|Return phrases into header cells.

    OCR/text paths often flatten ``Sale * | Sale Free | Sale Return`` into
    ``Sale * Sale Free Sale Return`` tokens; counting each word as a numeric
    column shifts sale_idx onto Sale Return money.
    """
    tokens = [
        str(cell or "").replace("\n", " ").strip()
        for cell in (header_cells or [])
        if str(cell or "").replace("\n", " ").strip()
    ]
    if not tokens:
        return []
    out: List[str] = []
    i = 0
    while i < len(tokens):
        cur = tokens[i]
        low = cur.lower()
        nxt = tokens[i + 1].lower() if i + 1 < len(tokens) else ""
        nxt2 = tokens[i + 2].lower() if i + 2 < len(tokens) else ""
        if low == "item" and nxt == "name":
            out.append(f"{cur} {tokens[i + 1]}")
            i += 2
            continue
        if low in {"purchase", "pur", "purc", "purch"} and nxt in {
            "free",
            "fre",
            "return",
            "ret",
            "re",
            "retu",
            "rtn",
        }:
            out.append(f"{cur} {tokens[i + 1]}")
            i += 2
            continue
        if low.startswith("appro") and nxt in {"sale", "sales"} and nxt2 in {
            "free",
            "fre",
        }:
            out.append(f"{cur} {tokens[i + 1]} {tokens[i + 2]}")
            i += 3
            continue
        if low in {"p", "p."} and nxt in {"sale", "sales"} and nxt2 in {
            "free",
            "fre",
        }:
            out.append(f"{cur} {tokens[i + 1]} {tokens[i + 2]}")
            i += 3
            continue
        if low in {"sale", "sales"} and nxt in {"*", "∗", "x"}:
            chunk = f"{cur} *"
            i += 2
            if i < len(tokens) and re.match(r"(?i)^ap\w*$", tokens[i]):
                chunk = f"{chunk} {tokens[i]}"
                i += 1
            out.append(chunk)
            continue
        if low in {"sale", "sales"} and nxt in {
            "free",
            "fre",
            "return",
            "ret",
            "retu",
            "rtn",
            "retrn",
        }:
            out.append(f"{cur} {tokens[i + 1]}")
            i += 2
            continue
        out.append(cur)
        i += 1
    return out


def _stvr_header_sale_close_indices(header_cells: List[Any]) -> Tuple[Optional[int], Optional[int]]:
    """Numeric-column indices for SALE / CLOSING *value* when present, else qty.

    Qty-chrome Sale|…|Others|Closing grids print money only on TOTAL under the
    qty headers. When Free/Return/Others sit between Sale and Closing, use those
    qty indices so recovery does not treat Others as sales_value.
    """
    sale_idx: Optional[int] = None
    close_idx: Optional[int] = None
    sale_qty_idx: Optional[int] = None
    close_qty_idx: Optional[int] = None
    has_mid_movement = False
    num_i = 0
    # Op.Bal | Receipt | [LastPurc Date] | Total | Issue | [Expiry] | Closing |
    # [Dump] | [Near]: every one of these cells prints a figure on TOTAL, so
    # Issue / Closing are located by position among them (the generic regex
    # below skips Op.Bal and Total and would shift both indices).
    _opbal_cols = [
        re.sub(r"[^a-z]", "", str(c or "").lower())
        for c in (header_cells or [])
    ]
    _opbal_cols = [
        c
        for c in _opbal_cols
        if c
        in {
            "opbal",
            "receipt",
            "total",
            "issue",
            "expiry",
            "closing",
            "dump",
            "near",
            "nearexpiry",
        }
    ]
    if (
        {"opbal", "receipt", "total", "issue", "closing"} <= set(_opbal_cols)
        and _opbal_cols.index("issue") < _opbal_cols.index("closing")
    ):
        return _opbal_cols.index("issue"), _opbal_cols.index("closing")
    for cell in _stvr_coalesce_header_tokens(header_cells):
        text = str(cell or "").replace("\n", " ").strip()
        if not text:
            continue
        # Skip pure product/name headers — they are not numeric columns.
        compact = re.sub(r"[^a-z0-9]+", "", text.lower())
        if compact in {
            "product",
            "productdescription",
            "productname",
            "item",
            "itemdescription",
            "particulars",
            "particular",
            "name",
        }:
            continue
        looks_numeric_col = bool(
            re.search(
                r"(?i)qty|quantity|stock|value|amt|amount|sale|sales|closing|"
                r"open|purchase|receive|receipt|issue|rate|free|return|balance|"
                r"others?|\badj\b",
                text,
            )
        )
        if not looks_numeric_col:
            continue
        is_value_col = bool(re.search(r"(?i)\b(?:value|amt|amount)\b", text))
        is_qty_col = bool(
            re.search(r"(?i)\b(?:qty|quantity|qnt|balance)\b", text)
        ) and not is_value_col
        if re.search(r"(?i)^others?\b|\badj(?:ustment)?\b", text) or (
            _stvr_header_is_sale_free_or_return(text)
            and sale_qty_idx is not None
            and close_qty_idx is None
        ):
            has_mid_movement = True
        if _stvr_header_is_primary_sale(text):
            if is_value_col and sale_idx is None:
                sale_idx = num_i
            elif is_qty_col and sale_qty_idx is None:
                sale_qty_idx = num_i
            elif sale_qty_idx is None and sale_idx is None:
                sale_qty_idx = num_i
        if re.search(
            r"^(?:closing|close|cl|bal)(?:\s*(?:qty|quantity|stock|value|amt|balance))?$|"
            r"\bclosing\s*stock\b|\bcl\.?\s*stk\b|\bclosing\s*value\b|"
            r"\bclosing\s*balance\b|\bclosing\s*(?:amt|amount)\b",
            text,
            re.I,
        ):
            if is_value_col and close_idx is None:
                close_idx = num_i
            elif is_qty_col and close_qty_idx is None:
                close_qty_idx = num_i
            elif close_qty_idx is None and close_idx is None:
                close_qty_idx = num_i
        num_i += 1
    # Prefer Value/Amt columns when the sheet prints them. Qty indices alone
    # stay off unless Free/Return/Others sit between Sale and Closing — those
    # TOTAL rows print money under qty chrome and money[-2] hits Others.
    if sale_idx is None and has_mid_movement:
        sale_idx = sale_qty_idx
    if close_idx is None and has_mid_movement:
        close_idx = close_qty_idx
    return sale_idx, close_idx


_STVR_INVOICE_LINE_RE = re.compile(
    r"(?ix)"
    # Goods Received Inv.No. chrome: "5016111759 ->> 12/09, D/1203 ->> 26/09"
    r"\d{7,}\s*(?:->>|->|>>|>)"
    r"|\b(?:inv\.?\s*no|invoice)\b"
)


_STVR_OP_STK_VAL_PAIR_RE = re.compile(
    r"(?ix)"
    r"\b(act\.?\s*sal\.?\s*val\.?|(?<!avg\.)(?<!act\.)sal\.?\s*val\.?|"
    r"cl\.?\s*val\.?|op\.?\s*val\.?|pur\.?\s*val\.?)"
    r"\s*[:\-–—]?\s*"
    r"([0-9][0-9,]*(?:\.\d+)?)"
)


def _stvr_labeled_op_stk_val_footer(text: str) -> Dict[str, Any]:
    """Peel Op.Val / Act.Sal.Val / CL.Val style Total Value bands.

    Used when PyMuPDF splits ``Total Value :`` from its labeled amounts so the
    unlabeled invoice strip must not win. Never invents. Does not consume
    generic ``Sales value`` / ``TOTAL VALUE`` rows (those stay on the main path).
    """
    out: Dict[str, Any] = {
        "sales_value": None,
        "closing_value": None,
        "source": None,
        "label": None,
        "page_or_sheet": None,
        "raw_amounts": [],
        "method": None,
        "column_shift_detected": False,
    }
    if not (text or "").strip():
        return out
    sales: Optional[float] = None
    closing: Optional[float] = None
    opening: Optional[float] = None
    purchase: Optional[float] = None
    sales_label = ""
    for match in _STVR_OP_STK_VAL_PAIR_RE.finditer(str(text)):
        label = re.sub(r"[^a-z0-9]+", "", match.group(1).lower())
        amount = _stvr_as_float(match.group(2).replace(",", ""))
        if amount is None:
            continue
        if label.startswith("actsal") or label.startswith("salval"):
            # Prefer Act.Sal.Val over later Sal.Val / Avg bleed.
            if sales is None or label.startswith("actsal"):
                sales = float(amount)
                sales_label = match.group(1)
        elif label.startswith("clval"):
            closing = float(amount)
        elif label.startswith("opval"):
            opening = float(amount)
        elif label.startswith("purval"):
            purchase = float(amount)
    if sales is not None and not _stvr_money_like(sales):
        sales = None
    if closing is not None and not (
        _stvr_money_like(closing) or abs(float(closing)) >= 1.0
    ):
        closing = None
    if sales is None and closing is None:
        return out
    out["sales_value"] = sales
    out["closing_value"] = closing
    out["raw_amounts"] = [
        v for v in (opening, purchase, sales, closing) if v is not None
    ]
    out["label"] = sales_label or "CL.Val"
    out["method"] = "labeled_op_stk_val_footer"
    out["source"] = "sales_total_value_recovery"
    return out


def extract_sales_total_value_from_text(text: str) -> Dict[str, Any]:
    """Find TOTAL VALUE / GRAND TOTAL / NET SALES / unlabeled trailing money.

    Prefers the last GRAND TOTAL; else last TOTAL VALUE / NET SALES. Dedupes
    identical repeated summary rows. Never invents amounts.
    """
    out: Dict[str, Any] = {
        "sales_value": None,
        "closing_value": None,
        "source": None,
        "label": None,
        "page_or_sheet": None,
        "raw_amounts": [],
        "method": None,
        "column_shift_detected": False,
    }
    if not (text or "").strip():
        return out
    # Prefer printed Op.Val / Act.Sal.Val / CL.Val pairs (split PDF chrome).
    labeled_hit = _stvr_labeled_op_stk_val_footer(text)
    if labeled_hit.get("sales_value") is not None or labeled_hit.get(
        "closing_value"
    ) is not None:
        logger.info(
            "STOCK_SALES_TOTAL_VALUE_RECOVERY method=labeled_op_stk_val_footer "
            "sales=%s closing=%s",
            labeled_hit.get("sales_value"),
            labeled_hit.get("closing_value"),
        )
        return labeled_hit
    lines = [ln.strip() for ln in str(text).replace("\r", "\n").split("\n") if ln.strip()]
    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    sale_idx: Optional[int] = None
    close_idx: Optional[int] = None
    # Op.Bal | Receipt | Total | Issue | [Expiry] | Closing | [Dump] | [Near]
    # header split over several text lines (PyMuPDF): locate Issue / Closing
    # among the figure columns so TOTAL VALUE is not read from the last cells.
    _hm = re.search(r"(?i)PRODUCT\s*NAME", str(text))
    if _hm:
        _order: List[str] = []
        for _tok in re.findall(
            r"(?i)Op\.?\s*Bal|Receipt|Total|Issue|Expiry|Closing|Dump|Near",
            str(text)[_hm.start() : _hm.start() + 420],
        ):
            _key = re.sub(r"[^a-z]", "", _tok.lower())
            if _key not in _order:
                _order.append(_key)
        if (
            {"opbal", "receipt", "total", "issue", "closing"} <= set(_order)
            and _order.index("issue") < _order.index("closing")
        ):
            sale_idx = _order.index("issue")
            close_idx = _order.index("closing")
    # Track a recent header for column geometry (PyMuPDF often splits Closing).
    header_opening_closing_only = False
    for i, ln in enumerate(lines):
        headerish = bool(
            re.search(
                r"(?i)\b(?:product|item)\b.*\b(?:sale|sales|closing|open)",
                ln,
            )
            or re.search(r"(?i)\bSALE\s*QUANTITY\b|\bCLOSING\s*STOCK\b", ln)
            or (
                re.search(r"(?i)\b(?:opening|purchase|sale\s*\*)\b", ln)
                and re.search(r"(?i)\b(?:others?|sale\s*ret)", ln)
            )
        )
        if not headerish:
            continue
        parts = re.split(r"[\t|]+|\s{2,}", ln)
        if len(parts) < 3:
            parts = ln.split()
        # Closing often lands on the next text line.
        if i + 1 < len(lines) and re.match(
            r"(?i)^closing(?:\s*(?:qty|stock|value|bal))?$",
            lines[i + 1],
        ):
            parts = list(parts) + [lines[i + 1]]
        sale_idx, close_idx = _stvr_header_sale_close_indices(parts)
        has_op_hdr = bool(re.search(r"(?i)\b(?:op|opn|opening)\b", ln))
        has_cl_hdr = bool(re.search(r"(?i)\b(?:closing|cl\.?\s*q|cl\.?\s*amt|cl\.?\s*stk)\b", ln))
        has_sale_hdr = bool(
            re.search(r"(?i)\b(?:sale|sales|issue|out\s*qty|out\s*amt|outward)\b", ln)
        )
        header_opening_closing_only = (
            has_op_hdr and has_cl_hdr and not has_sale_hdr and sale_idx is None
        )

    def _stvr_absorb_amount_continuations(
        start_order: int, seed: List[float]
    ) -> List[float]:
        """Pull numeric-only lines after a TOTAL label (split PDF text)."""
        amounts = list(seed)
        j = start_order + 1
        while j < len(lines) and len(amounts) < 16:
            nxt = lines[j]
            if _SALES_TOTAL_LABEL_RE.match(nxt) or _SALES_TOTAL_QTY_LABEL_RE.match(nxt):
                break
            if re.search(r"[A-Za-z]{3,}", nxt):
                break
            more = _stvr_parse_numbers(re.split(r"[\t|]+|\s+", nxt))
            if not more:
                break
            amounts.extend(more)
            j += 1
        return amounts

    seen_pairs: set = set()
    for order, ln in enumerate(lines):
        if _SALES_TOTAL_QTY_LABEL_RE.match(ln):
            continue
        label_m = _SALES_TOTAL_LABEL_RE.match(ln)
        unlabeled = False
        if not label_m:
            # Never treat Goods Received Inv.No. date strips as money totals.
            if _STVR_INVOICE_LINE_RE.search(ln):
                continue
            # Unlabeled trailing summary: mostly numbers, no product letters.
            nums = _FOOTER_MONEY_TOKEN.findall(ln)
            if len(nums) < 2:
                continue
            if re.search(r"[A-Za-z]{3,}", ln) and not re.search(
                r"(?i)\b(?:total|sales?|value|qty|quantity|closing|opening)\b",
                ln,
            ):
                continue
            if not re.match(r"^[\d,.\s\-–—]+$", re.sub(r"(?i)\b(?:rs\.?|inr)\b", "", ln)):
                # Allow a leading serial-less numeric strip after last product.
                if re.search(r"[A-Za-z]{3,}", ln):
                    continue
            unlabeled = True
            label = "unlabeled_summary"
            priority = 0
        else:
            label = label_m.group(0).strip()
            priority = _stvr_label_priority(label)
        # Numbers on the same line (label stripped).
        rest = _SALES_TOTAL_LABEL_RE.sub("", ln, count=1) if not unlabeled else ln
        amounts = _stvr_parse_numbers(re.split(r"[\t|]+|\s+", rest))
        # Labeled TOTAL / Grand Total often print amounts on following lines.
        if not unlabeled:
            amounts = _stvr_absorb_amount_continuations(order, amounts)
        if len(amounts) < 1:
            continue
        if header_opening_closing_only:
            money = [a for a in amounts if _stvr_money_like(a)]
            sales = None
            closing = float(money[-1]) if money else None
        else:
            sales, closing = _stvr_pick_sales_closing_from_amounts(
                amounts, sale_idx=sale_idx, close_idx=close_idx
            )
        if sales is None and closing is None:
            continue
        pair = (
            round(sales, 2) if sales is not None else None,
            round(closing, 2) if closing is not None else None,
        )
        payload = {
            "sales_value": sales,
            "closing_value": closing,
            "label": label,
            "raw_amounts": amounts,
            "method": (
                "unlabeled_trailing_summary"
                if unlabeled
                else "labeled_total_value_row"
            ),
        }
        if pair in seen_pairs:
            # Identical ERP reprint (Total (HM3) == Grand Total): keep the
            # higher-priority / later label instead of dropping Grand Total.
            for idx, (pri, _ord, prev) in enumerate(candidates):
                prev_pair = (
                    round(prev["sales_value"], 2)
                    if prev.get("sales_value") is not None
                    else None,
                    round(prev["closing_value"], 2)
                    if prev.get("closing_value") is not None
                    else None,
                )
                if prev_pair != pair:
                    continue
                if (priority, order) >= (pri, _ord):
                    candidates[idx] = (priority, order, payload)
                break
            continue
        seen_pairs.add(pair)
        candidates.append((priority, order, payload))

    if not candidates:
        return out
    # Prefer highest priority, then last occurrence (multi-page last page wins).
    candidates.sort(key=lambda c: (c[0], c[1]))
    best = candidates[-1][2]
    out.update(best)
    out["source"] = "sales_total_value_recovery"
    return out


def extract_sales_total_value_from_excel_rows(
    rows: List[List[Any]],
    *,
    sheet_name: str = "",
) -> Dict[str, Any]:
    """Scan worksheet rows for TOTAL VALUE / GRAND TOTAL / unlabeled summaries."""
    out: Dict[str, Any] = {
        "sales_value": None,
        "closing_value": None,
        "source": None,
        "label": None,
        "page_or_sheet": sheet_name or None,
        "raw_amounts": [],
        "method": None,
        "column_shift_detected": False,
        "cell_ref": None,
    }
    if not rows:
        return out
    sale_idx: Optional[int] = None
    close_idx: Optional[int] = None
    # Absolute column indices (not numeric-only) for Excel cell mapping.
    sale_col: Optional[int] = None
    close_col: Optional[int] = None
    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    seen_pairs: set = set()

    for r_i, row in enumerate(rows):
        if not isinstance(row, list) or not row:
            continue
        cells = list(row)
        first = str(cells[0] if cells else "").strip()
        joined = " ".join(str(c).strip() for c in cells if c not in (None, ""))
        # Header geometry.
        if re.search(r"(?i)\b(?:product|item)\s*(?:description|name)?\b", joined) and re.search(
            r"(?i)\b(?:sale|sales|closing|open)", joined
        ):
            sale_col = close_col = None
            for c_i, cell in enumerate(cells):
                text = str(cell or "").replace("\n", " ").strip()
                if not text:
                    continue
                if sale_col is None and re.search(
                    r"\bsale\s*quantity\b|\bsales?\s*qty\b|"
                    r"^(?:sale|sales)$|\bissue\s*(?:qty|value)?\b",
                    text,
                    re.I,
                ):
                    sale_col = c_i
                if close_col is None and re.search(
                    r"\bclosing\s*stock\b|\bclosing\s*(?:qty|value)?\b|"
                    r"^(?:closing|close|bal)$",
                    text,
                    re.I,
                ):
                    close_col = c_i
            # Numeric-only indices among value-ish columns after product.
            sale_idx, close_idx = _stvr_header_sale_close_indices(
                [str(c or "") for c in cells]
            )

        label = first or joined
        is_labeled = bool(_SALES_TOTAL_LABEL_RE.match(label) or _SALES_TOTAL_LABEL_RE.match(joined))
        is_qty_total = bool(
            _SALES_TOTAL_QTY_LABEL_RE.match(label) or _SALES_TOTAL_QTY_LABEL_RE.match(joined)
        )
        if is_qty_total and not re.search(r"(?i)value", label):
            continue

        unlabeled = False
        if not is_labeled:
            # Nameless numeric strip after products (Kaushal-style).
            nums = []
            alpha = 0
            for c in cells:
                t = str(c or "").strip()
                if not t:
                    continue
                if re.search(r"[A-Za-z]{3,}", t):
                    alpha += 1
                n = _stvr_as_float(str(t).replace(",", ""))
                if n is not None:
                    nums.append(float(n))
            if alpha > 0 or len(nums) < 2:
                continue
            if not any(_stvr_money_like(n) for n in nums):
                continue
            unlabeled = True
            label = "unlabeled_summary"
            priority = 0
        else:
            priority = _stvr_label_priority(label)

        sales: Optional[float] = None
        closing: Optional[float] = None
        cell_ref = None
        if sale_col is not None and sale_col < len(cells):
            sales = _stvr_as_float(str(cells[sale_col]).replace(",", ""))
            cell_ref = f"{sheet_name or 'sheet'}!R{r_i + 1}C{sale_col + 1}"
        if close_col is not None and close_col < len(cells):
            closing = _stvr_as_float(str(cells[close_col]).replace(",", ""))
        if sales is None and closing is None:
            amounts = _stvr_parse_numbers([str(c) for c in cells[1:]])
            if not amounts:
                amounts = _stvr_parse_numbers([str(c) for c in cells])
            sales, closing = _stvr_pick_sales_closing_from_amounts(
                amounts, sale_idx=sale_idx, close_idx=close_idx
            )
        if sales is None and closing is None:
            continue
        # Skip TOTAL QUANTITY when values are small whole qtys only.
        if (
            is_labeled
            and not unlabeled
            and not re.search(r"(?i)value|grand|net\s+sales", label)
            and sales is not None
            and not _stvr_money_like(sales)
        ):
            continue
        pair = (
            round(sales, 2) if sales is not None else None,
            round(closing, 2) if closing is not None else None,
        )
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        candidates.append(
            (
                priority,
                r_i,
                {
                    "sales_value": sales,
                    "closing_value": closing,
                    "label": label,
                    "raw_amounts": [sales, closing],
                    "method": (
                        "excel_unlabeled_summary"
                        if unlabeled
                        else "excel_total_value_row"
                    ),
                    "page_or_sheet": sheet_name or None,
                    "cell_ref": cell_ref,
                },
            )
        )

    if not candidates:
        return out
    candidates.sort(key=lambda c: (c[0], c[1]))
    best = candidates[-1][2]
    out.update(best)
    out["source"] = "sales_total_value_recovery"
    return out


def _stvr_excel_sheets_from_bytes(
    file_bytes: Optional[bytes],
) -> List[Tuple[str, List[List[Any]]]]:
    if not file_bytes:
        return []
    sheets: List[Tuple[str, List[List[Any]]]] = []
    head = file_bytes[:8]
    # OOXML xlsx
    if head.startswith(b"PK"):
        try:
            from services.sales_statement_extractor import _load_ooxml_workbook

            wb = _load_ooxml_workbook(file_bytes, data_only=True, read_only=True)
            for name in wb.sheetnames:
                ws = wb[name]
                rows: List[List[Any]] = []
                for row in ws.iter_rows(values_only=True):
                    rows.append(list(row))
                sheets.append((name, rows))
            wb.close()
            return sheets
        except Exception:
            logger.info("STOCK_SALES_TOTAL_VALUE_RECOVERY excel_xlsx_read_failed")
    # Legacy xls
    try:
        import xlrd

        wb = xlrd.open_workbook(file_contents=file_bytes)
        for sh in wb.sheets():
            rows = []
            for r in range(sh.nrows):
                rows.append([sh.cell_value(r, c) for c in range(sh.ncols)])
            sheets.append((sh.name, rows))
        return sheets
    except Exception:
        logger.info("STOCK_SALES_TOTAL_VALUE_RECOVERY excel_xls_read_failed")
    return sheets


def _stvr_needs_recovery(result: Dict[str, Any]) -> Dict[str, Any]:
    """Decide whether sales/closing totals need recovery + column-shift hints."""
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    qty_sum = 0.0
    for it in items:
        q = _stvr_as_float(it.get("sales_qty"))
        if q is not None:
            qty_sum += q
    sales = _stvr_as_float(totals.get("sales_value"))
    closing = _stvr_as_float(totals.get("closing_value"))
    rejected = _stvr_as_float(extra.get("rejected_sales_value"))
    rejected_cv = _stvr_as_float(extra.get("rejected_closing_value"))
    sales_missing = _stvr_missing(totals.get("sales_value"))
    closing_missing = _stvr_missing(totals.get("closing_value"))
    sales_is_qty_sum = (
        sales is not None and qty_sum > 0 and abs(sales - qty_sum) < 0.51
    )
    # Column shift: money parked in totals.sales_qty while sales_value empty.
    totals_sq = _stvr_as_float(totals.get("sales_qty"))
    if totals_sq is None:
        totals_sq = _stvr_as_float(extra.get("sales_qty"))
    column_shift = bool(
        sales_missing
        and totals_sq is not None
        and _stvr_money_like(totals_sq)
        and (qty_sum <= 0 or abs(totals_sq - qty_sum) > 0.51)
    )
    # Line-level: many rows have money in sales_qty / qty in sales_value.
    line_shift = 0
    for it in items:
        sq = _stvr_as_float(it.get("sales_qty"))
        sv = _stvr_as_float(it.get("sales_value"))
        if sq is not None and _stvr_money_like(sq) and (
            sv is None or (sv is not None and abs(sv - round(sv)) < 0.001 and abs(sv) < 500)
        ):
            line_shift += 1
    if line_shift >= max(1, len(items) // 3) and len(items) >= 1:
        column_shift = True
    # Column-shift repair can run without treating a healthy money total as missing.
    sales_ok = (
        sales is not None
        and _stvr_money_like(sales)
        and not sales_is_qty_sum
    )
    need_sales = bool(
        (not sales_ok)
        and (
            sales_missing
            or sales_is_qty_sum
            or (rejected is not None and (sales_missing or sales_is_qty_sum))
            or column_shift
        )
    )
    need_closing = bool(
        closing_missing or (rejected_cv is not None and closing_missing)
    )
    return {
        "need_sales": need_sales,
        "need_closing": need_closing,
        "column_shift": column_shift,
        "qty_sum": qty_sum,
        "rejected_sales": rejected,
        "rejected_closing": rejected_cv,
        "sales": sales,
        "closing": closing,
    }


def _stvr_has_printed_total_value_footer(extra: Dict[str, Any]) -> bool:
    """True when TOTAL VALUE (or remapped money footer) is present — not qty-only."""
    if not isinstance(extra, dict):
        return False
    if extra.get("has_printed_sales_value"):
        return True
    if extra.get("marg_dual_footer_remap") or extra.get("marg_footer_value_remap"):
        return True
    if str(extra.get("total_value_row_source") or "").strip():
        return True
    if str(extra.get("total_value_row_source") or "") == "footer_total_as_value":
        return True
    if extra.get("oric_footer_qty_remapped"):
        return True
    rows = extra.get("vision_table_total_rows") or []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("product_name") or "")
        if re.search(r"(?i)\btotal\s*(?:value|values|amount|amt)\b", name):
            return True
        if row.get("sales_value") not in (None, "") or row.get("closing_value") not in (
            None,
            "",
        ):
            return True
    return False


def _stvr_footer_field_conflicts(result: Dict[str, Any]) -> List[str]:
    """Conflicts that must force recovery — never status=not_needed."""
    conflicts: List[str] = []
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    validation = extra.get("printed_total_validation")
    if isinstance(validation, dict) and validation.get("compared"):
        if validation.get("ok") is False:
            conflicts.append("printed_total_validation_failed")
        notes = validation.get("source_footer_notes") or []
        if notes:
            conflicts.append("printed_total_notes")
    if extra.get("footer_line_qty_mismatch_fields") or (
        extra.get("total_mismatch_reason") == "footer_vs_line_qty_mismatch"
    ):
        conflicts.append("footer_vs_line_qty_mismatch")
    if extra.get("vision_footer_mismatch"):
        conflicts.append("vision_footer_mismatch")
    # Pull Sale Return / Total Received labels from TOTAL rows when missing
    # on totals.extra (vision dual-footer remap stores them on the row).
    for row in extra.get("vision_table_total_rows") or []:
        if not isinstance(row, dict):
            continue
        rex = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        if extra.get("sale_return") in (None, "") and rex.get("sale_return") not in (
            None,
            "",
        ):
            extra["sale_return"] = rex.get("sale_return")
        if extra.get("sale_return_value") in (None, "") and rex.get(
            "sale_return_value"
        ) not in (None, ""):
            extra["sale_return_value"] = rex.get("sale_return_value")
        if extra.get("total_receive_qty") in (None, "") and rex.get(
            "total_receive_qty"
        ) not in (None, ""):
            extra["total_receive_qty"] = rex.get("total_receive_qty")
    try:
        sv = float(totals["sales_value"]) if totals.get("sales_value") not in (None, "") else None
    except (TypeError, ValueError):
        sv = None
    try:
        sq = float(totals["sales_qty"]) if totals.get("sales_qty") not in (None, "") else None
    except (TypeError, ValueError):
        sq = None
    if sq is None:
        try:
            sq = float(extra["sales_qty"]) if extra.get("sales_qty") not in (None, "") else None
        except (TypeError, ValueError):
            sq = None
    # ISSUE / SALE qty parked as sales_value.
    if sv is not None and sq is not None and abs(sv - sq) < 0.01:
        conflicts.append("sales_value_equals_sales_qty")
    # SALE RETURN quantity/value must never be sales_value / sales_qty.
    try:
        sale_ret_qty = (
            float(extra["sale_return"])
            if extra.get("sale_return") not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        sale_ret_qty = None
    try:
        sale_ret_val = (
            float(extra["sale_return_value"])
            if extra.get("sale_return_value") not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        sale_ret_val = None
    if sale_ret_qty is not None and sq is not None and abs(sq - sale_ret_qty) < 0.01:
        conflicts.append("sales_qty_equals_sale_return")
    if sale_ret_val is not None and sv is not None and abs(sv - sale_ret_val) < 0.01:
        conflicts.append("sales_value_equals_sale_return")
    if sale_ret_qty is not None and sv is not None and abs(sv - sale_ret_qty) < 0.01:
        conflicts.append("sales_value_equals_sale_return_qty")
    try:
        cq = float(totals["closing_qty"]) if totals.get("closing_qty") not in (None, "") else None
    except (TypeError, ValueError):
        cq = None
    try:
        cv = float(totals["closing_value"]) if totals.get("closing_value") not in (None, "") else None
    except (TypeError, ValueError):
        cv = None
    recv = None
    for key in ("total_receive_qty", "total_stock", "total_total_receive_qty"):
        raw = extra.get(key)
        try:
            if raw not in (None, ""):
                recv = float(raw)
                break
        except (TypeError, ValueError):
            continue
    # Total Received must never land in closing qty/value.
    if recv is not None:
        if cq is not None and abs(cq - recv) < 0.01:
            conflicts.append("closing_qty_equals_total_receive")
        if cv is not None and abs(cv - recv) < 0.01:
            conflicts.append("closing_value_equals_total_receive")
    return conflicts


def apply_sales_total_value_recovery_fallback(
    result: Dict[str, Any],
    *,
    file_bytes: Optional[bytes] = None,
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Recover missing/rejected/mis-mapped totals.sales_value from source.

    Runs after primary extraction + sanitize. Never invents amounts. Never
    fills product-level money from document totals. Default ON.
    """
    if not _sales_total_value_recovery_enabled():
        return result
    if not isinstance(result, dict):
        return result
    if result.get("multi_statement") and isinstance(result.get("statements"), list):
        result["statements"] = [
            apply_sales_total_value_recovery_fallback(
                stmt, file_bytes=file_bytes, text=text
            )
            if isinstance(stmt, dict)
            else stmt
            for stmt in result["statements"]
        ]
        return result

    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        totals = {}
        result["totals"] = totals
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra

    # Saleable Stock Report prints Opn/Rec/Issue/<age buckets>/Bal amounts; the
    # parser already read Issue and Bal amounts from the labelled columns. The
    # generic "last two numbers" recovery would pick an age bucket instead.
    if str(extra.get("extraction_method") or "") == "saleable_stock_report":
        _ps = extra.get("printed_sales_value")
        _pc = extra.get("printed_closing_value")
        if _ps is not None and _pc is not None:
            totals["sales_value"] = _ps
            totals["closing_value"] = _pc
            extra["sales_value"] = _ps
            extra["closing_value"] = _pc
            extra["sales_total_value_recovery"] = {
                "status": "skipped",
                "reason": "saleable_printed_issue_bal_amounts",
            }
            return result

    # Qty-only OPENING|RECEIPT|ISSUE|CLOSING: printed TOTAL digits stay in qty
    # columns — unless a value-scale TOTAL was already remapped to money.
    # A qty-only flag on other layouts must not clear a printed sales value.
    _method = str(extra.get("extraction_method") or "")
    _layout = str(extra.get("layout") or "")
    # Neo Soft Amount Total already mapped Sales money — do not recover the
    # trailing Closing Amt digit into sales_value.
    if (
        _method == "stock_statement_purchase_free_shortage"
        or _layout == "stock_statement_purchase_free_shortage"
        or str(extra.get("total_row_source") or "") == "amount_total_footer"
        or str(extra.get("total_row_source") or "") == "lms_nearexp_money_footer"
        or str(extra.get("total_row_source") or "") == "printed_total"
        or _method == "marg_closing_mexp_photo"
        or (
            _method in {"pdf_words_lms_qty", "pdf_stacked_lms_nearexp"}
            and extra.get("lms_value") is not None
            and (
                totals.get("sales_value") not in (None, "")
                or extra.get("printed_sales_value") not in (None, "")
            )
        )
    ):
        # LMS/Sales/Closing or Marg M.EXP money band already mapped — keep it.
        if (
            totals.get("sales_value") in (None, "")
            and extra.get("printed_sales_value") not in (None, "")
        ):
            try:
                totals["sales_value"] = float(extra["printed_sales_value"])
            except (TypeError, ValueError):
                pass
        if (
            totals.get("closing_value") in (None, "")
            and extra.get("closing_value") not in (None, "")
        ):
            try:
                totals["closing_value"] = float(extra["closing_value"])
            except (TypeError, ValueError):
                pass
        extra.setdefault(
            "sales_total_value_recovery",
            {"status": "skipped", "reason": "printed_money_footer_locked"},
        )
        _mirror_line_value_sums_from_totals(result)
        return result

    if _is_company_detail_op_closing_result(result):
        extra.setdefault(
            "sales_total_value_recovery",
            {"status": "skipped", "reason": "company_detail_op_closing_derived"},
        )
        _mirror_line_value_sums_from_totals(result)
        return result

    # FIX 9f — define _is_opbal_qty_parser early so _value_scale_footer can use it.
    _is_opbal_qty_parser = (
        _method in {
            "opbal_issue_closing_parser",
            "swilerp_page_split_vision",
            "swilerp_opbal_ocr_pages",
            "swil_stacked_opbal_expiry_near",
        }
        or _method.startswith("ssa_oric_qty_only")
        or str(extra.get("opbal_layout") or "") in {
            "issue_closing_dump",
            "issue_closing_near",
            "issue_expiry_closing",
        }
    )
    _value_scale_footer = (
        (bool(extra.get("has_printed_sales_value")) and not _is_opbal_qty_parser)
        or (str(extra.get("total_value_row_source") or "") == "footer_total_as_value"
            and not _is_opbal_qty_parser)
        or bool(extra.get("oric_footer_qty_remapped"))
        or _stvr_has_printed_total_value_footer(extra)
    )
    # Op.Bal qty sheets print qty TOTAL only. A bare qty_only flag on other
    # layouts must not clear a printed sales value.
    _swil_retrn_qty = (
        _method == "swilerp_retrn_sales_stock"
        or _layout == "swilerp_retrn_sales_stock"
        or str(extra.get("total_row_format") or "").startswith("swilerp_retrn")
    )
    opbal_qty_only = (
        _method
        in {
            "swil_stacked_opbal_expiry_near",
            "opbal_issue_closing_parser",
        }
        or str(extra.get("opbal_layout") or "")
        in {
            "issue_expiry_closing",
            "issue_closing_near",
            "issue_closing_dump",
            "issue_shortage_expiry_closing",
        }
        or str(extra.get("total_row_format") or "").startswith("opbal_")
        or _swil_retrn_qty
    )
    oric_qty_sheet = _method.startswith("ssa_oric_qty_only") or (
        "opening_receipt_issue_closing" in _layout
    )
    # Marg OPENING|RECEIVE|ISSUE|CLOSING qty|value photos print money columns —
    # never treat as qty-only / never map ISSUE qty into sales_value.
    _main_stock_value_grid = (
        _layout == "opening_receive_issue_closing"
        or _method.startswith("main_stock")
        or (bool(extra.get("has_printed_sales_value")) and not _is_opbal_qty_parser)
    )
    if _main_stock_value_grid:
        oric_qty_sheet = False
        extra.pop("qty_only", None)
        extra.pop("no_sales_value", None)
    # Never bypass recovery when a TOTAL VALUE footer exists or qty/value
    # columns conflict (Sale Return ≠ sales; Total Received ≠ closing).
    footer_conflicts = _stvr_footer_field_conflicts(result)
    # Op.Bal company GRAND TOTAL vs page line sums is expected — not a money conflict.
    _opbal_qty_layout_early = bool(
        str(extra.get("layout") or "") == "opbal_issue_closing"
        or str(extra.get("opbal_layout") or "")
        in {
            "issue_closing_dump",
            "issue_closing_near",
            "issue_expiry_closing",
            "issue_shortage_expiry_closing",
        }
        or _method
        in {
            "swilerp_page_split_vision",
            "swilerp_opbal_ocr_pages",
            "opbal_issue_closing_parser",
            "swilerp_retrn_sales_stock",
        }
        or str(extra.get("total_row_format") or "").startswith("opbal_")
        or str(extra.get("total_row_format") or "").startswith("swilerp_retrn")
        or _swil_retrn_qty
    )
    _swil_retrn_conflict_ok = {
        "footer_vs_line_qty_mismatch",
        "sales_value_equals_sales_qty",
        # Qty-only Retrn sheets flag TOTAL vs line sums; not a money footer.
        "vision_footer_mismatch",
    }
    if footer_conflicts and not (
        _opbal_qty_layout_early
        and set(footer_conflicts)
        <= (
            _swil_retrn_conflict_ok
            if _swil_retrn_qty
            else {"footer_vs_line_qty_mismatch", "sales_value_equals_sales_qty"}
        )
    ):
        logger.info(
            "STOCK_SALES_TOTAL_VALUE_RECOVERY footer_conflicts=%s "
            "skip_qty_only_bypass=1",
            footer_conflicts,
        )
    elif footer_conflicts and _opbal_qty_layout_early:
        logger.info(
            "STOCK_SALES_TOTAL_VALUE_RECOVERY footer_conflicts=%s "
            "opbal_qty_keep_printed=1",
            footer_conflicts,
        )
        # Keep printed ISSUE as sales_qty; secondary UI mirror is applied below.
        footer_conflicts = []
    if (
        not _value_scale_footer
        and not footer_conflicts
        and (oric_qty_sheet or opbal_qty_only)
    ):
        # Qty-only sheets have no money columns.
        # Incoming also skips money recovery (status=skipped) for pure qty sheets;
        # Op.Bal / Himalaya paths below keep printed qty + secondary UI / TOTAL VALUE.
        def _as_f(v: Any) -> Optional[float]:
            try:
                if v in (None, ""):
                    return None
                return float(v)
            except (TypeError, ValueError):
                return None

        sq = _as_f(totals.get("sales_qty"))
        if sq is None:
            sq = _as_f(extra.get("sales_qty"))
        cq = _as_f(totals.get("closing_qty"))
        if cq is None:
            cq = _as_f(extra.get("closing_qty"))

        # Himalaya / Marg: ISSUE stays sales_qty; TOTAL VALUE → sales_value.
        # Op.Bal qty-only (no TOTAL VALUE): secondary ISSUE → sales_value /
        # line_sales_value_sum for UI (printed footer, never line sum).
        _opbal_qty_layout = bool(
            str(extra.get("layout") or "") == "opbal_issue_closing"
            or str(extra.get("opbal_layout") or "")
            in {
                "issue_closing_dump",
                "issue_closing_near",
                "issue_expiry_closing",
            }
            or _method
            in {
                "swilerp_page_split_vision",
                "swilerp_opbal_ocr_pages",
                "opbal_issue_closing_parser",
                "swilerp_retrn_sales_stock",
            }
            or str(extra.get("total_row_format") or "").startswith("opbal_")
            or str(extra.get("total_row_format") or "").startswith("swilerp_retrn")
            or _swil_retrn_qty
        )
        _himalaya_qty = bool(
            extra.get("sale_return") is not None
            or extra.get("total_receive_qty") is not None
            or extra.get("marg_dual_footer_remap")
            or _method.startswith("marg_erp")
            or _method == "vision_table"
        )
        if _opbal_qty_layout:
            if sq is not None:
                totals["sales_qty"] = sq
                extra["sales_qty"] = sq
            if cq is not None:
                totals["closing_qty"] = cq
                extra["closing_qty"] = cq
            totals["closing_value"] = None
            # SwilERP Retrn: TOTAL Issue slot > Total Qty ⇒ Sales Value Total.
            # Park on sales_value + line_sales_value_sum; restore sales_qty
            # from product Issue sum. Never keep the value figure in qty.
            if _swil_retrn_qty and sq is not None:
                _sur = _as_f(totals.get("surplus_qty"))
                if _sur is None:
                    _sur = _as_f(extra.get("surplus_qty"))
                _sho = _as_f(totals.get("shortage_qty"))
                if _sho is None:
                    _sho = _as_f(extra.get("shortage_qty"))
                _tot = _as_f(totals.get("total_stock_qty"))
                if _tot is None:
                    _tot = _as_f(extra.get("total_stock_qty"))
                _banned = (
                    (_sur is not None and abs(_sur - sq) < 0.01)
                    or (_sho is not None and abs(_sho - sq) < 0.01)
                    or (cq is not None and abs(cq - sq) < 0.01)
                )
                _issue_is_value = (
                    not _banned
                    and _tot is not None
                    and _tot > 0
                    and sq > _tot + 0.51
                )
                if _issue_is_value:
                    totals["sales_value"] = sq
                    extra["sales_value"] = sq
                    extra["line_sales_value_sum"] = sq
                    extra["product_line_sales_value_sum"] = None
                    extra["line_sales_value_sum_source"] = (
                        "swilerp_retrn_sales_value_total"
                    )
                    extra["sales_value_source"] = "swilerp_retrn_sales_value_total"
                    extra["has_printed_sales_value"] = True
                    extra["sales_value_derived_from_qty_total"] = False
                    extra["issue_slot_sales_value_total"] = sq
                    extra["qty_only"] = True
                    extra["no_sales_value"] = False
                    extra["line_closing_value_sum"] = None
                    extra["product_line_closing_value_sum"] = None
                    _line_sq = _as_f(extra.get("line_sales_qty_sum"))
                    if _line_sq is not None:
                        totals["sales_qty"] = _line_sq
                        extra["sales_qty"] = _line_sq
                    extra["sales_total_value_recovery"] = {
                        "status": "issue_slot_sales_value_total",
                        "reason": "swilerp_retrn_issue_exceeds_total_qty",
                        "sales_value": sq,
                        "closing_value": None,
                        "sales_qty": totals.get("sales_qty"),
                        "closing_qty": cq,
                        "total_stock_qty": _tot,
                        "derived_from": "printed_issue_slot_sales_value_total",
                        "independently_printed_sales_value": True,
                        "monetary_validation_applicable": True,
                    }
                    logger.info(
                        "STOCK_SALES_TOTAL_VALUE_RECOVERY "
                        "status=issue_slot_sales_value_total method=%s "
                        "sales_value=%s sales_qty=%s",
                        _method or _layout or "swilerp_retrn",
                        sq,
                        totals.get("sales_qty"),
                    )
                    return result
            totals["sales_value"] = None
            extra["sales_total_value_recovery"] = {
                "status": "secondary_qty_as_total",
                "reason": "qty_only_opbal",
                "sales_value": totals.get("sales_value"),
                "closing_value": totals.get("closing_value"),
                "sales_qty": sq,
                "closing_qty": cq,
            }
            logger.info(
                "STOCK_SALES_TOTAL_VALUE_RECOVERY status=secondary_qty_as_total "
                "method=%s sales_value=%s closing_value=%s",
                _method or _layout or "qty_only",
                totals.get("sales_value"),
                totals.get("closing_value"),
            )
            return result
        if _himalaya_qty:
            if sq is not None:
                totals["sales_qty"] = sq
                extra["sales_qty"] = sq
            if cq is not None:
                totals["closing_qty"] = cq
                extra["closing_qty"] = cq
            # Prefer printed TOTAL VALUE row money under the Sale/ISSUE column.
            sv = None
            cv = None
            for row in extra.get("vision_table_total_rows") or []:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("product_name") or "")
                if not re.search(
                    r"(?i)\btotal\s*(?:value|values|amount|amt)\b", name
                ):
                    continue
                rex = (
                    row.get("extra") if isinstance(row.get("extra"), dict) else {}
                )
                sv = _as_f(row.get("sales_value"))
                if sv is None:
                    sv = _as_f(rex.get("sales_value"))
                # Money often sits under SALE/ISSUE qty header on TOTAL VALUE.
                if sv is None:
                    parked = _as_f(row.get("sales_qty"))
                    sret_v = _as_f(rex.get("sale_return_value"))
                    if (
                        parked is not None
                        and _stvr_money_like(parked)
                        and (sq is None or abs(parked - sq) > 0.51)
                        and (sret_v is None or abs(parked - sret_v) > 0.01)
                    ):
                        sv = parked
                cv = _as_f(row.get("closing_value"))
                if cv is None:
                    cv = _as_f(rex.get("closing_value"))
                if cv is None:
                    parked_c = _as_f(row.get("closing_qty"))
                    recv_v = _as_f(rex.get("total_receive_value"))
                    if (
                        parked_c is not None
                        and _stvr_money_like(parked_c)
                        and (cq is None or abs(parked_c - cq) > 0.51)
                        and (recv_v is None or abs(parked_c - recv_v) > 0.01)
                    ):
                        cv = parked_c
                break
            if sv is not None and _stvr_money_like(sv) and (
                sq is None or abs(sv - sq) > 0.01
            ):
                totals["sales_value"] = float(sv)
                extra["sales_value_source"] = "total_value_footer"
                extra["has_printed_sales_value"] = True
                extra["line_sales_value_sum"] = float(sv)
                extra["line_sales_value_sum_source"] = "total_value_footer"
            else:
                # No TOTAL VALUE money — leave null (never ISSUE qty as money).
                totals["sales_value"] = None
            if cv is not None and _stvr_money_like(cv) and (
                cq is None or abs(cv - cq) > 0.01
            ):
                totals["closing_value"] = float(cv)
                extra["closing_value_source"] = "total_value_footer"
                extra["line_closing_value_sum"] = float(cv)
                extra["line_closing_value_sum_source"] = "total_value_footer"
            elif not extra.get("has_printed_sales_value"):
                totals["closing_value"] = None
            if totals.get("sales_value") is not None:
                extra["sales_total_value_recovery"] = {
                    "status": "recovered_total_value_footer",
                    "reason": "himalaya_total_value_footer",
                    "sales_value": totals.get("sales_value"),
                    "closing_value": totals.get("closing_value"),
                    "sales_qty": sq,
                    "closing_qty": cq,
                }
                logger.info(
                    "STOCK_SALES_TOTAL_VALUE_RECOVERY status=recovered_total_value_footer "
                    "method=%s sales_qty=%s sales_value=%s",
                    _method or _layout or "qty_only",
                    sq,
                    totals.get("sales_value"),
                )
                _mirror_line_value_sums_from_totals(result)
                return result
            # TOTAL VALUE not peeled yet — fall through to full recovery.
            logger.info(
                "STOCK_SALES_TOTAL_VALUE_RECOVERY himalaya_fallthrough "
                "sales_qty=%s seeking_total_value=1",
                sq,
            )
            # Do NOT map ISSUE qty → sales_value; continue to peel TOTAL VALUE.
        else:
            # No money column. Printed qty stays in the qty fields.
            totals["sales_value"] = None
            totals["closing_value"] = None
            extra["sales_total_value_recovery"] = {
                "status": "secondary_qty_as_total",
                "reason": "qty_only_oric" if oric_qty_sheet else "qty_only_opbal",
                "sales_value": totals.get("sales_value"),
                "closing_value": totals.get("closing_value"),
            }
            logger.info(
                "STOCK_SALES_TOTAL_VALUE_RECOVERY status=secondary_qty_as_total "
                "method=%s sales_value=%s closing_value=%s",
                _method or _layout or "qty_only",
                totals.get("sales_value"),
                totals.get("closing_value"),
            )
            return result

    need = _stvr_needs_recovery(result)
    if footer_conflicts:
        need["need_sales"] = True
        need["column_shift"] = True
        need["footer_conflicts"] = footer_conflicts
        # Clear mistaken qty→value so recovery can refill from TOTAL VALUE.
        if "sales_value_equals_sales_qty" in footer_conflicts or (
            "sales_value_equals_sale_return" in footer_conflicts
        ):
            extra["rejected_sales_value"] = totals.get("sales_value")
            totals["sales_value"] = None
            need["need_sales"] = True
        if "closing_value_equals_total_receive" in footer_conflicts:
            extra["rejected_closing_value"] = totals.get("closing_value")
            totals["closing_value"] = None
            need["need_closing"] = True
        if "closing_qty_equals_total_receive" in footer_conflicts:
            # Do not invent closing; clear so printed TOTAL QTY can re-promote.
            if totals.get("closing_qty") not in (None, ""):
                extra["rejected_closing_qty"] = totals.get("closing_qty")
                totals["closing_qty"] = None
        if "sales_qty_equals_sale_return" in footer_conflicts:
            if totals.get("sales_qty") not in (None, ""):
                extra["rejected_sales_qty"] = totals.get("sales_qty")
                totals["sales_qty"] = None

    source_format = str(result.get("source_format") or extra.get("source_format") or "")
    log_base = {
        "status": "skipped",
        "source_format": source_format,
        "page_or_sheet": None,
        "cell_ref": None,
        "original_sales_value": totals.get("sales_value"),
        "original_closing_value": totals.get("closing_value"),
        "recovered_sales_value": None,
        "recovered_closing_value": None,
        "recovery_method": None,
        "column_shift_detected": bool(need.get("column_shift")),
        "validation_result": None,
        "reason": None,
    }

    # Never invent footer money onto an empty extract — that looks like a
    # successful but corrupted reprocess (CL AMT → sales_value, PROFIT → closing).
    product_n = sum(
        1
        for it in (result.get("line_items") or [])
        if isinstance(it, dict) and str(it.get("product_name") or "").strip()
    )
    if product_n == 0:
        log_base["status"] = "skipped"
        log_base["reason"] = "empty_line_items"
        log_base["validation_result"] = "skipped_empty_extract"
        extra["sales_total_value_recovery"] = log_base
        logger.info(
            "STOCK_SALES_TOTAL_VALUE_RECOVERY status=skipped format=%s "
            "reason=empty_line_items",
            source_format,
        )
        return result

    if not need.get("need_sales") and not need.get("need_closing"):
        # Never mark not_needed when printed footer / field conflicts remain.
        late_conflicts = _stvr_footer_field_conflicts(result)
        if late_conflicts:
            need["need_sales"] = True
            need["column_shift"] = True
            need["footer_conflicts"] = late_conflicts
            log_base["reason"] = "footer_conflicts:" + ",".join(late_conflicts)
            logger.info(
                "STOCK_SALES_TOTAL_VALUE_RECOVERY status=forced_by_conflict "
                "conflicts=%s sales=%s",
                late_conflicts,
                totals.get("sales_value"),
            )
        else:
            log_base["status"] = "not_needed"
            log_base["validation_result"] = "ok_primary"
            extra["sales_total_value_recovery"] = log_base
            # Still mirror UI sums when footer already filled totals but lines are qty-only.
            _mirror_line_value_sums_from_totals(result)
            logger.info(
                "STOCK_SALES_TOTAL_VALUE_RECOVERY status=not_needed format=%s sales=%s",
                source_format,
                totals.get("sales_value"),
            )
            return result

    # 0) Prefer already-mapped TOTAL QTY / TOTAL VALUE rows (vision dual footer).
    # TOTAL VALUE money often sits under the SALE/ISSUE qty header — peel it.
    # Never promote SALE RETURN into sales_* or Total Received into closing_*.
    def _peel_total_value_sales_money(val_row: Dict[str, Any]) -> Optional[float]:
        v_ex = val_row.get("extra") if isinstance(val_row.get("extra"), dict) else {}
        sret_v = _stvr_as_float(v_ex.get("sale_return_value"))
        if sret_v is None:
            sret_v = _stvr_as_float(v_ex.get("sale_return"))
        issue_qty = _stvr_as_float(totals.get("sales_qty"))
        if issue_qty is None:
            issue_qty = _stvr_as_float(extra.get("sales_qty"))
        recv_v = _stvr_as_float(v_ex.get("total_receive_value"))
        if recv_v is None:
            recv_v = _stvr_as_float(extra.get("total_receive_value"))

        def _ok_sales_money(num: Optional[float]) -> bool:
            if num is None or not _stvr_money_like(num):
                return False
            if sret_v is not None and abs(num - sret_v) < 0.01:
                return False
            if issue_qty is not None and abs(num - issue_qty) < 0.01:
                return False
            if recv_v is not None and abs(num - recv_v) < 0.01:
                return False
            return True

        # 1) Explicit sales_value / money parked in sales_qty slot.
        for raw in (
            val_row.get("sales_value"),
            v_ex.get("sales_value"),
            val_row.get("sales_qty"),
            v_ex.get("sales_qty"),
        ):
            num = _stvr_as_float(raw)
            if _ok_sales_money(num):
                return float(num)

        # 2) Header-aligned SALE/ISSUE column on TOTAL VALUE raw cells.
        cells = v_ex.get("vision_raw_cells") or v_ex.get("physical_cells")
        cell_vals: List[Any] = []
        if isinstance(cells, dict):
            try:
                keys = sorted(int(k) for k in cells.keys())
            except (TypeError, ValueError):
                keys = []
            cell_vals = [cells.get(str(k), cells.get(k)) for k in keys]
        elif isinstance(cells, (list, tuple)):
            cell_vals = list(cells)
        headers = v_ex.get("vision_column_headers") or extra.get(
            "vision_column_headers"
        ) or []
        sale_idx = None
        if isinstance(headers, (list, tuple)):
            for hi, ht in enumerate(headers):
                lab = re.sub(r"\s+", " ", str(ht or "")).strip().upper()
                if lab in {
                    "SALE QUANTITY",
                    "SALE QTY",
                    "SALES QUANTITY",
                    "SALES QTY",
                    "SALE",
                    "SALES",
                    "ISSUE",
                    "ISSUE QUANTITY",
                    "ISSUE QTY",
                } or re.search(r"(?i)^\s*sale\s*(qty|quantity)?\s*$", lab):
                    sale_idx = hi
                    break
        if sale_idx is not None and sale_idx < len(cell_vals):
            num = _stvr_as_float(cell_vals[sale_idx])
            if _ok_sales_money(num):
                return float(num)
        # Marg default without headers: name + Opening|Pur|SRet|Repl|TotRecv|Sale|…
        if len(cell_vals) >= 7:
            num = _stvr_as_float(cell_vals[6])
            if _ok_sales_money(num):
                return float(num)
        return None

    def _find_total_value_row() -> Optional[Dict[str, Any]]:
        for row in extra.get("vision_table_total_rows") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("product_name") or "")
            if re.search(r"(?i)\btotal\s*(?:value|values|amount|amt)\b", name):
                return row
        # TOTAL VALUE sometimes left in line_items.
        for row in result.get("line_items") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("product_name") or "")
            if re.search(r"(?i)^\s*total\s*(?:value|values)\b", name):
                return row
        return None

    if need.get("need_sales") or need.get("need_closing") or need.get("footer_conflicts") or _stvr_missing(
        totals.get("sales_value")
    ):
        vrows = extra.get("vision_table_total_rows") or []
        qty_row = None
        val_row = _find_total_value_row()
        for row in vrows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("product_name") or "")
            if re.search(
                r"(?i)\btotal\s*(?:quantity|qty|qnty)\b", name
            ) and not re.search(r"(?i)\bvalue\b", name):
                qty_row = row
        if isinstance(val_row, dict):
            v_ex = val_row.get("extra") if isinstance(val_row.get("extra"), dict) else {}
            sv = _peel_total_value_sales_money(val_row)
            if (
                sv is not None
                and (
                    _stvr_missing(totals.get("sales_value"))
                    or abs(float(totals.get("sales_value") or 0) - float(sv)) > 0.51
                )
            ):
                totals["sales_value"] = float(sv)
                extra["sales_value_source"] = "vision_total_value_row"
                extra["has_printed_sales_value"] = True
                extra["line_sales_value_sum"] = float(sv)
                extra["line_sales_value_sum_source"] = "vision_total_value_row"
                log_base["recovered_sales_value"] = float(sv)
                log_base["recovery_method"] = "vision_total_value_row"
                need["need_sales"] = False
                logger.info(
                    "STOCK_SALES_TOTAL_VALUE_RECOVERY peeled_total_value "
                    "sales_value=%s",
                    sv,
                )
            cv = _stvr_as_float(val_row.get("closing_value"))
            if cv is None:
                cv = _stvr_as_float(v_ex.get("closing_value"))
            if cv is None:
                parked_c = _stvr_as_float(val_row.get("closing_qty"))
                issue_q = _stvr_as_float(totals.get("sales_qty"))
                if (
                    parked_c is not None
                    and _stvr_money_like(parked_c)
                    and (issue_q is None or abs(parked_c - issue_q) > 0.51)
                ):
                    cv = parked_c
            recv_v = _stvr_as_float(v_ex.get("total_receive_value"))
            if (
                cv is not None
                and _stvr_money_like(cv)
                and (recv_v is None or abs(cv - recv_v) > 0.01)
                and _stvr_missing(totals.get("closing_value"))
            ):
                totals["closing_value"] = float(cv)
                extra["closing_value_source"] = "vision_total_value_row"
                extra["line_closing_value_sum"] = float(cv)
                extra["line_closing_value_sum_source"] = "vision_total_value_row"
                need["need_closing"] = False
        if isinstance(qty_row, dict):
            q_ex = qty_row.get("extra") if isinstance(qty_row.get("extra"), dict) else {}
            sq = _stvr_as_float(qty_row.get("sales_qty"))
            sret_q = _stvr_as_float(q_ex.get("sale_return"))
            if (
                sq is not None
                and (sret_q is None or abs(sq - sret_q) > 0.01)
                and _stvr_missing(totals.get("sales_qty"))
            ):
                totals["sales_qty"] = float(sq)
                extra["sales_qty"] = float(sq)
            cq = _stvr_as_float(qty_row.get("closing_qty"))
            recv_q = _stvr_as_float(
                q_ex.get("total_receive_qty") or q_ex.get("total_stock")
            )
            if (
                cq is not None
                and (recv_q is None or abs(cq - recv_q) > 0.01)
                and _stvr_missing(totals.get("closing_qty"))
            ):
                totals["closing_qty"] = float(cq)
                extra["closing_qty"] = float(cq)
            if recv_q is not None and extra.get("total_receive_qty") in (None, ""):
                extra["total_receive_qty"] = float(recv_q)

    # 1) Column-shift repair on lines first (header/geometry-aware guard).
    if need.get("column_shift"):
        try:
            apply_universal_sales_qty_value_guard(result)
            log_base["column_shift_detected"] = True
        except Exception:
            pass
        # Totals-level: money parked in sales_qty slot.
        # Never treat a printed SALE QTY footer (matching line qty sum) as money.
        totals_sq = _stvr_as_float(totals.get("sales_qty"))
        if totals_sq is None:
            totals_sq = _stvr_as_float(extra.get("sales_qty"))
        if (
            _stvr_missing(totals.get("sales_value"))
            and totals_sq is not None
            and _stvr_money_like(totals_sq)
            and abs(totals_sq - float(need.get("qty_sum") or 0)) > 0.51
            and not _stvr_ssa_qty_footer_blocks_shift(result, totals_sq)
            # Dual-footer sheets: TOTAL VALUE holds money; sales_qty stays qty.
            and not _stvr_has_printed_total_value_footer(extra)
        ):
            totals["sales_value"] = float(totals_sq)
            if "sales_qty" in totals:
                totals["sales_qty"] = need.get("qty_sum")
            extra["sales_value_source"] = "sales_total_value_recovery_column_shift"
            log_base["recovered_sales_value"] = totals["sales_value"]
            log_base["recovery_method"] = "totals_column_shift"
            log_base["column_shift_detected"] = True
            need["need_sales"] = False

    # 2) Restore sanitize-rejected money when it is money-shaped (not qty sum).
    rejected = need.get("rejected_sales")
    if (
        need.get("need_sales")
        and rejected is not None
        and _stvr_money_like(rejected)
        and abs(float(rejected) - float(need.get("qty_sum") or 0)) > 0.51
    ):
        totals["sales_value"] = float(rejected)
        extra["sales_value_source"] = "sales_total_value_recovery_rejected_restore"
        extra["total_row_source"] = (
            extra.get("total_row_source") or "sales_total_value_recovery"
        )
        log_base["recovered_sales_value"] = totals["sales_value"]
        log_base["recovery_method"] = "restore_rejected_sales_value"
        log_base["validation_result"] = "restored_rejected_money"
        need["need_sales"] = False

    rejected_cv = need.get("rejected_closing")
    if (
        need.get("need_closing")
        and rejected_cv is not None
        and _stvr_money_like(rejected_cv)
    ):
        totals["closing_value"] = float(rejected_cv)
        extra["closing_value_source"] = "sales_total_value_recovery_rejected_restore"
        log_base["recovered_closing_value"] = totals["closing_value"]
        need["need_closing"] = False

    # 3) Peel already-mapped TOTAL products parked on extras.
    if need.get("need_sales") or need.get("need_closing"):
        peeled = extra.get("vision_table_total_rows") or []
        if isinstance(peeled, list) and peeled:
            try:
                from services.stock_vision_table import _promote_printed_total_row_money

                promoted = _promote_printed_total_row_money(totals, peeled)
            except Exception:
                promoted = []
            if promoted:
                log_base["recovery_method"] = "peeled_total_row"
                log_base["recovered_sales_value"] = totals.get("sales_value")
                log_base["recovered_closing_value"] = totals.get("closing_value")
                if not _stvr_missing(totals.get("sales_value")):
                    need["need_sales"] = False
                if not _stvr_missing(totals.get("closing_value")):
                    need["need_closing"] = False

    recovered: Dict[str, Any] = {}

    # 4) Text / OCR / PDF chrome.
    if need.get("need_sales") or need.get("need_closing"):
        blob = str(text or "").strip()
        if not blob:
            blob = _pdf_text_from_bytes(file_bytes, max_pages=20)
        if not blob:
            for key in ("ocr_text", "page_text", "footer_text", "content_text"):
                val = extra.get(key)
                if isinstance(val, str) and val.strip():
                    blob = val
                    break
        # JPG/PNG uploads often have no PDF text — OCR the footer band for
        # TOTAL VALUE / TOTAL QTY money that qty-only paths dropped.
        if not blob.strip() and file_bytes:
            blob = _image_footer_ocr_text(file_bytes) or ""
            if blob.strip():
                logger.info(
                    "STOCK_SALES_TOTAL_VALUE_RECOVERY image_footer_ocr chars=%s",
                    len(blob),
                )
        if blob.strip():
            recovered = extract_sales_total_value_from_text(blob)
            if recovered.get("sales_value") is not None or recovered.get("closing_value") is not None:
                log_base["page_or_sheet"] = recovered.get("page_or_sheet")
                log_base["recovery_method"] = recovered.get("method")

    # 5) Excel worksheets (every sheet; last-page / last matching wins).
    if (need.get("need_sales") or need.get("need_closing")) and not recovered.get(
        "sales_value"
    ):
        for sheet_name, rows in _stvr_excel_sheets_from_bytes(file_bytes):
            hit = extract_sales_total_value_from_excel_rows(
                rows, sheet_name=sheet_name
            )
            if hit.get("sales_value") is None and hit.get("closing_value") is None:
                continue
            # Prefer GRAND TOTAL over earlier TOTAL VALUE across sheets.
            if (
                not recovered.get("sales_value")
                or _stvr_label_priority(str(hit.get("label") or ""))
                >= _stvr_label_priority(str(recovered.get("label") or ""))
            ):
                recovered = hit
        if recovered.get("method"):
            log_base["recovery_method"] = recovered.get("method")
            log_base["page_or_sheet"] = recovered.get("page_or_sheet")
            log_base["cell_ref"] = recovered.get("cell_ref")

    # Apply recovered amounts when still needed.
    applied = False
    _orig_sv = _stvr_as_float(log_base.get("original_sales_value"))
    _rec_sv = _stvr_as_float(recovered.get("sales_value"))
    _rec_method = str(recovered.get("method") or "")
    # Never let Goods Received Inv.No. / unlabeled invoice digits replace a
    # printed Act.Sal.Val / money footer already on totals.sales_value.
    _keep_printed_sales = bool(
        _orig_sv is not None
        and _stvr_money_like(_orig_sv)
        and _rec_sv is not None
        and (
            _rec_method == "unlabeled_trailing_summary"
            or (
                abs(_rec_sv - round(_rec_sv)) < 0.001
                and abs(_rec_sv) >= 1_000_000
                and abs(_rec_sv - _orig_sv) > max(1.0, abs(_orig_sv) * 0.5)
            )
        )
    )
    if _keep_printed_sales:
        logger.info(
            "STOCK_SALES_TOTAL_VALUE_RECOVERY keep_printed_sales "
            "original=%s recovered=%s method=%s",
            _orig_sv,
            _rec_sv,
            _rec_method,
        )
        need["need_sales"] = False
    # Unlabeled trailing summary: cross-check recovered sales against printed
    # closing using value/qty ratios.  Reject when the per-unit price implied
    # by the recovery diverges too far from the closing per-unit price.
    # Tighter threshold when line items have no sales_value column (qty-only
    # rows mean the recovery is uncorroborated by any line-level money data).
    _uts_reject = False
    if (
        _rec_method == "unlabeled_trailing_summary"
        and _rec_sv is not None
        and _orig_sv is None
    ):
        _cv = _stvr_as_float(totals.get("closing_value"))
        _cq = _stvr_as_float(extra.get("closing_qty") or need.get("closing_qty_sum"))
        _sq = _stvr_as_float(need.get("qty_sum"))
        _items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
        _has_line_sv = any(
            abs(float(i.get("sales_value") or 0)) >= 0.01
            for i in _items
            if i.get("sales_value") not in (None, "")
        )
        _max_ratio = 2.5 if _has_line_sv else 1.4
        if (
            _cv is not None and _cv > 0
            and _cq is not None and _cq > 0
            and _sq is not None and _sq > 0
            and _rec_sv > 0
        ):
            _r_sales = _rec_sv / _sq
            _r_close = _cv / _cq
            if _r_close > 0:
                _ratio_spread = max(_r_sales, _r_close) / min(_r_sales, _r_close)
                if _ratio_spread > _max_ratio:
                    _uts_reject = True
                    logger.info(
                        "STOCK_SALES_TOTAL_VALUE_RECOVERY unlabeled_reject "
                        "recovered=%s ratio_spread=%.2f max_ratio=%.1f "
                        "sales_unit=%.2f close_unit=%.2f has_line_sv=%s",
                        _rec_sv, _ratio_spread, _max_ratio,
                        _r_sales, _r_close, _has_line_sv,
                    )
    if (
        need.get("need_sales")
        and recovered.get("sales_value") is not None
        and _stvr_money_like(recovered["sales_value"])
        and abs(float(recovered["sales_value"]) - float(need.get("qty_sum") or 0)) > 0.51
        and not _uts_reject
    ):
        totals["sales_value"] = float(recovered["sales_value"])
        extra["sales_value_source"] = "sales_total_value_recovery"
        extra["total_row_source"] = "sales_total_value_recovery"
        log_base["recovered_sales_value"] = totals["sales_value"]
        applied = True
        need["need_sales"] = False
    if need.get("need_closing") and recovered.get("closing_value") is not None:
        if _stvr_money_like(recovered["closing_value"]) or abs(
            float(recovered["closing_value"])
        ) >= 1.0:
            totals["closing_value"] = float(recovered["closing_value"])
            extra["closing_value_source"] = "sales_total_value_recovery"
            extra["total_row_source"] = (
                extra.get("total_row_source") or "sales_total_value_recovery"
            )
            log_base["recovered_closing_value"] = totals["closing_value"]
            applied = True
            need["need_closing"] = False

    # Stamp recovery source only when we actually filled a missing total —
    # never clobber free_return_total_value / xls_grand_total / etc.
    _weak_sources = {
        None,
        "",
        "line_item_sum",
        "line_sum_fallback",
        "sales_total_value_recovery",
    }
    if applied and extra.get("total_row_source") in _weak_sources:
        extra["total_row_source"] = "sales_total_value_recovery"

    # Last chance: TOTAL VALUE label is present — peel Sale-column money now.
    if _stvr_missing(totals.get("sales_value")):
        val_row = _find_total_value_row()
        if isinstance(val_row, dict):
            sv = _peel_total_value_sales_money(val_row)
            if sv is not None:
                totals["sales_value"] = float(sv)
                extra["sales_value_source"] = "vision_total_value_row"
                extra["has_printed_sales_value"] = True
                log_base["recovered_sales_value"] = float(sv)
                log_base["recovery_method"] = "vision_total_value_row_final"
                need["need_sales"] = False
                applied = True
                logger.info(
                    "STOCK_SALES_TOTAL_VALUE_RECOVERY final_peel sales_value=%s",
                    sv,
                )

    # No product-level money (ignore Vision's stamped 0.0): mirror totals for UI.
    _mirror_line_value_sums_from_totals(result)
    # Force UI mirrors whenever totals.sales_value is present (never leave
    # unavailable_no_line_values while TOTAL VALUE money was recovered).
    if not _stvr_missing(totals.get("sales_value")):
        try:
            _sv_final = float(totals["sales_value"])
            extra["line_sales_value_sum"] = _sv_final
            extra["line_sales_value_sum_source"] = str(
                extra.get("sales_value_source")
                or extra.get("line_sales_value_sum_source")
                or "totals_sales_value"
            )
            extra["has_printed_sales_value"] = True
        except (TypeError, ValueError):
            pass
    elif not _line_has_nonzero_money(
        [i for i in (result.get("line_items") or []) if isinstance(i, dict)],
        "sales_value",
    ):
        # Only stamp unavailable when no TOTAL VALUE footer exists at all.
        if _find_total_value_row() is None:
            extra.setdefault("line_sales_value_sum", None)
            extra.setdefault(
                "line_sales_value_sum_source", "unavailable_no_line_values"
            )
    if not _stvr_missing(totals.get("closing_value")):
        try:
            _cv_final = float(totals["closing_value"])
            extra["line_closing_value_sum"] = _cv_final
            extra["line_closing_value_sum_source"] = str(
                extra.get("closing_value_source")
                or extra.get("line_closing_value_sum_source")
                or "totals_closing_value"
            )
        except (TypeError, ValueError):
            pass
    elif not _line_has_nonzero_money(
        [i for i in (result.get("line_items") or []) if isinstance(i, dict)],
        "closing_value",
    ):
        if _find_total_value_row() is None:
            extra.setdefault("line_closing_value_sum", None)
            extra.setdefault(
                "line_closing_value_sum_source", "unavailable_no_line_values"
            )

    if applied or log_base.get("recovered_sales_value") is not None:
        log_base["status"] = "recovered"
        log_base["validation_result"] = "source_verified"
        if recovered.get("label"):
            log_base["label"] = recovered.get("label")
        if recovered.get("column_shift_detected"):
            log_base["column_shift_detected"] = True
    elif need.get("need_sales") and not _stvr_missing(totals.get("sales_value")):
        # Marg ORIC / main_stock printed TOTAL already parked sales_value —
        # do not brand the run as absent.
        log_base["status"] = "ok"
        log_base["reason"] = "sales_value_already_present"
        log_base["validation_result"] = "already_present"
        log_base["sales_value_source"] = str(
            extra.get("sales_value_source")
            or extra.get("total_row_source")
            or ""
        )
    elif need.get("need_sales"):
        log_base["status"] = "absent"
        log_base["reason"] = "sales_value_not_found_in_source"
        log_base["validation_result"] = "genuinely_absent"
        # Preserve null — do not fabricate.
        if _stvr_missing(totals.get("sales_value")):
            totals["sales_value"] = None
    else:
        log_base["status"] = "ok"
        log_base["validation_result"] = "ok_after_shift_or_restore"

    extra["sales_total_value_recovery"] = log_base
    logger.info(
        "STOCK_SALES_TOTAL_VALUE_RECOVERY status=%s format=%s method=%s "
        "original=%s recovered=%s shift=%s validation=%s sheet=%s cell=%s reason=%s",
        log_base.get("status"),
        source_format,
        log_base.get("recovery_method"),
        log_base.get("original_sales_value"),
        log_base.get("recovered_sales_value"),
        log_base.get("column_shift_detected"),
        log_base.get("validation_result"),
        log_base.get("page_or_sheet"),
        log_base.get("cell_ref"),
        log_base.get("reason"),
    )
    return result


def _looks_like_lms_nearexp_stock_pdf(text: str) -> bool:
    """Loose fingerprint: LMS movement grid and/or NEAR EXPIRY DETAIL money band."""
    if not text:
        return False
    # Group Wise Sales with Issue Value / Near Expiry *column* is not LMS DETAIL.
    # Treating it as LMS zeros printed Issue/Cl.Stock values.
    if re.search(r"(?i)G?roup\s*Wise\s*Sales", text) and re.search(
        r"(?i)Issue\s*Value|Recevied|Received\s*Qty", text
    ):
        return False
    has_lms = bool(re.search(r"(?i)\blms\b", text))
    has_opening = bool(re.search(r"(?i)\bopening\b", text))
    has_sales = bool(re.search(r"(?i)\bsales?\b", text))
    has_closing = bool(re.search(r"(?i)\bclosing\b", text))
    has_near = bool(re.search(r"(?i)near\s+expir", text))
    if has_lms and has_opening and has_sales and has_closing:
        return True
    if has_lms and has_near:
        return True
    money = _money_footer_from_text_before_near_expiry(text)
    if has_near and money.get("sales_value") is not None and money.get("closing_value") is not None:
        return True
    return False


def apply_lms_nearexp_pdf_fallback(
    result: Dict[str, Any],
    *,
    file_bytes: Optional[bytes] = None,
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Last-chance repair for OPENING/PURCHASE/LMS + NEAR EXPIRY DETAIL PDFs.

    Runs after any parser (including Gemini). Re-reads printed money footers and
    batch detail rows from PDF text so sales_value is never the qty sum (e.g.
    1569), closing_value is restored, and all near-expiry batches land on JSON.
    """
    if not isinstance(result, dict):
        return result
    if result.get("multi_statement") and isinstance(result.get("statements"), list):
        result["statements"] = [
            apply_lms_nearexp_pdf_fallback(stmt, file_bytes=file_bytes, text=text)
            if isinstance(stmt, dict)
            else stmt
            for stmt in result["statements"]
        ]
        return result

    blob = str(text or "").strip()
    if not blob:
        blob = _pdf_text_from_bytes(file_bytes)
    if not blob or not _looks_like_lms_nearexp_stock_pdf(blob):
        return result

    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        totals = {}
        result["totals"] = totals
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra
    layout = str(extra.get("layout") or extra.get("psr_column_layout") or "").lower()
    method = str(extra.get("extraction_method") or "").lower()
    if (
        "group_wise_received_issue_value" in layout
        or "group_wise_received_issue_value" in method
    ):
        return result

    money = _money_footer_from_text_before_near_expiry(blob)
    details_raw = parse_near_expiry_detail_section(blob)
    details = [_near_expiry_detail_record(row) for row in details_raw]

    # Line money must stay null — PDF has qty columns only.
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    sales_qty_sum = 0.0
    for it in items:
        for key in (
            "opening_value",
            "receipts_value",
            "sales_value",
            "closing_value",
        ):
            val = it.get(key)
            try:
                number = float(val) if val not in (None, "") else None
            except (TypeError, ValueError):
                number = None
            if number is None:
                it[key] = None
                continue
            sq = it.get("sales_qty")
            cq = it.get("closing_qty")
            drop = abs(number) < 0.001
            try:
                if key == "sales_value" and sq is not None and abs(number - float(sq)) < 0.001:
                    drop = True
                if key == "closing_value" and cq is not None and abs(number - float(cq)) < 0.001:
                    drop = True
            except (TypeError, ValueError):
                pass
            if abs(number - round(number)) < 0.001 and abs(number) < 5000:
                drop = True
            it[key] = None if drop else number
        try:
            sales_qty_sum += float(it.get("sales_qty") or 0)
        except (TypeError, ValueError):
            pass

    # Replace bogus totals.sales_value (== qty sum like 1569) with money footer.
    try:
        cur_sales = float(totals["sales_value"]) if totals.get("sales_value") not in (None, "") else None
    except (TypeError, ValueError):
        cur_sales = None
    money_sales = money.get("sales_value")
    money_lms = money.get("lms_value")
    money_closing = money.get("closing_value")
    if money_sales is None and money_lms is not None:
        money_sales = money_lms
    bogus_sales = (
        cur_sales is None
        or (
            sales_qty_sum > 0
            and abs(cur_sales - sales_qty_sum) < 0.51
        )
        or (
            money_sales is not None
            and abs(cur_sales - float(money_sales)) > 0.05
            and abs(cur_sales - round(cur_sales)) < 0.001
            and abs(cur_sales) < 20000
        )
    )
    if money_sales is not None and bogus_sales:
        totals["sales_value"] = float(money_sales)
        logger.info(
            "STOCK_LMS_NEAREXP_FALLBACK sales_value=%s was=%s qty_sum=%s",
            money_sales,
            cur_sales,
            sales_qty_sum,
        )
    if money_closing is not None:
        totals["closing_value"] = float(money_closing)
        extra["closing_value"] = float(money_closing)
        logger.info(
            "STOCK_LMS_NEAREXP_FALLBACK closing_value=%s",
            money_closing,
        )
    if money_lms is not None:
        extra["lms_value"] = float(money_lms)
        extra["last_month_sales_value"] = float(money_lms)
        # Also mirror under totals for consumers that only read top-level money.
        totals["lms_value"] = float(money_lms)

    if details:
        extra["near_expiry_details"] = details
        result["near_expiry_details"] = list(details)
        # Duplicate under totals for schemas that only forward totals.*.
        totals["near_expiry_details"] = list(details)
        annotate_near_expiry_discrepancies(items, details)
        logger.info(
            "STOCK_LMS_NEAREXP_FALLBACK near_expiry_details=%s",
            len(details),
        )

    extra["qty_only"] = True
    extra["no_sales_value"] = True
    extra["no_closing_value"] = True
    extra["lms_nearexp_fallback"] = True
    extra["total_row_source"] = "lms_nearexp_money_footer"
    if not str(extra.get("extraction_method") or "").startswith("pdf_words_lms"):
        # Keep original method, but mark repair.
        extra["lms_nearexp_repaired_from"] = extra.get("extraction_method")
    return result


def finalize_lms_qty_only_statement(result: Dict[str, Any]) -> Dict[str, Any]:
    """Qty-only OPENING/PURCHASE/LMS grids: no per-line money; keep footer money.

    Clears invented sales_value(=sales_qty) / closing_value=0 on lines, restores
    LMS/Sales/Closing money totals from extra when sanitize wiped them, and
    stamps no_*_value so later coercers keep nulls.
    """
    if not isinstance(result, dict):
        return result
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return result
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return result
    method = str(extra.get("extraction_method") or "")
    layout = str(extra.get("layout") or extra.get("psr_column_layout") or "")
    if (
        "group_wise_received_issue_value" in method
        or "group_wise_received_issue_value" in layout
        or extra.get("no_purchase_value")
    ):
        return result
    if method not in {"pdf_words_lms_qty", "pdf_stacked_lms_nearexp"} and not (
        extra.get("qty_only") and extra.get("lms_value") is not None
    ):
        # Still apply when near-expiry LMS layout was tagged.
        if not (extra.get("qty_only") and extra.get("near_expiry_details")):
            if not extra.get("lms_nearexp_fallback"):
                return result
    extra["qty_only"] = True
    extra["no_sales_value"] = True
    extra["no_closing_value"] = True
    extra["no_opening_value"] = True
    extra["no_receipts_value"] = True
    for it in result.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        # Never invent per-line money on this layout.
        for key in (
            "opening_value",
            "receipts_value",
            "sales_value",
            "closing_value",
        ):
            val = it.get(key)
            if val in (None, ""):
                it[key] = None
                continue
            try:
                number = float(val)
            except (TypeError, ValueError):
                it[key] = None
                continue
            # Drop zeros and qty-copies (sales_value == sales_qty).
            if abs(number) < 0.001:
                it[key] = None
                continue
            if key == "sales_value":
                sq = it.get("sales_qty")
                try:
                    if sq is not None and abs(number - float(sq)) < 0.001:
                        it[key] = None
                        continue
                except (TypeError, ValueError):
                    pass
            if key == "closing_value":
                cq = it.get("closing_qty")
                try:
                    if cq is not None and abs(number - float(cq)) < 0.001:
                        it[key] = None
                        continue
                except (TypeError, ValueError):
                    pass
            # Any remaining small whole number on a qty-only sheet is not money.
            if abs(number - round(number)) < 0.001 and abs(number) < 5000:
                it[key] = None
    # Restore footer money (LMS / Sales / Closing values).
    lms_v = extra.get("lms_value")
    if lms_v is None:
        lms_v = extra.get("last_month_sales_value")
    if lms_v is None:
        lms_v = totals.get("lms_value")
    sales_v = totals.get("sales_value")
    closing_v = totals.get("closing_value")
    # If sanitize replaced money with qty sum (~sales_qty total), restore.
    try:
        sales_qty_sum = float(extra.get("sales_qty") or 0)
    except (TypeError, ValueError):
        sales_qty_sum = 0.0
    if sales_qty_sum <= 0:
        try:
            sales_qty_sum = sum(
                float(i.get("sales_qty") or 0)
                for i in (result.get("line_items") or [])
                if isinstance(i, dict)
            )
        except (TypeError, ValueError):
            sales_qty_sum = 0.0
    try:
        sales_f = float(sales_v) if sales_v not in (None, "") else None
    except (TypeError, ValueError):
        sales_f = None
    if sales_f is not None and sales_qty_sum > 0 and abs(sales_f - sales_qty_sum) < 0.51:
        sales_f = None
    if sales_f is None and lms_v is not None:
        try:
            sales_f = float(lms_v)
        except (TypeError, ValueError):
            sales_f = None
    if sales_f is not None:
        totals["sales_value"] = float(sales_f)
    if closing_v in (None, "", 0, 0.0) and extra.get("closing_value") is not None:
        closing_v = extra.get("closing_value")
    try:
        closing_f = float(closing_v) if closing_v not in (None, "") else None
    except (TypeError, ValueError):
        closing_f = None
    if closing_f is not None and abs(closing_f) >= 1.0:
        totals["closing_value"] = float(closing_f)
        extra["closing_value"] = float(closing_f)
    if lms_v is not None:
        try:
            extra["lms_value"] = float(lms_v)
            extra["last_month_sales_value"] = float(lms_v)
            totals["lms_value"] = float(lms_v)
        except (TypeError, ValueError):
            pass
    extra["total_row_source"] = "lms_nearexp_money_footer"
    # Normalize near-expiry detail records for consumers.
    details = extra.get("near_expiry_details") or result.get("near_expiry_details")
    if isinstance(details, list) and details:
        normalized = [
            _near_expiry_detail_record(row) if isinstance(row, dict) else row
            for row in details
        ]
        extra["near_expiry_details"] = normalized
        totals["near_expiry_details"] = list(normalized)
        result["near_expiry_details"] = list(normalized)
        annotate_near_expiry_discrepancies(result.get("line_items") or [], normalized)
    return result


def _universal_sales_qty_value_guard_enabled() -> bool:
    """Re-slot printed sales_qty and sales_value when they are swapped.

    Default ON. Never invents money from rate×qty.
    """
    return True


def _guard_as_float(raw: Any) -> Optional[float]:
    if raw in (None, ""):
        return None
    try:
        return float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _guard_money_like(val: float) -> bool:
    """Rupee-shaped: has paise (preferred), or very large whole rupees."""
    if abs(val) < 1.0:
        return False
    # Paise / decimal rupees — strongest money signal (avoids qty 530 → money).
    if abs(val - round(val)) > 0.001:
        return True
    # Whole-rupee VALUE cells only when far above typical pack/sales qtys.
    return abs(val) >= 1000.0


def _guard_qty_like(val: float) -> bool:
    """Whole non-money quantity. Zero is blank, not a printed qty for unswap."""
    return abs(val - round(val)) <= 0.001 and 0 < abs(val) < 500.0


def _guard_whole_qty(val: float) -> bool:
    """Whole printed qty including large Issue counts (e.g. 2551)."""
    return abs(val - round(val)) <= 0.001 and abs(val) > 0.001


def _row_qty_balances(
    opening: float, receipt: float, sales: float, closing: float
) -> bool:
    return abs((opening + receipt - sales) - closing) <= 0.51


def _item_receipt_qty(item: Dict[str, Any]) -> float:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    for key in ("receipts_qty", "purchase_qty"):
        val = _guard_as_float(item.get(key))
        if val is not None:
            return float(val)
    if isinstance(extra, dict):
        for key in ("receipts_qty", "purchase_qty"):
            val = _guard_as_float(extra.get(key))
            if val is not None:
                return float(val)
    return 0.0


def _repair_issue_qty_parked_in_sales_value(item: Dict[str, Any]) -> bool:
    """Move Issue Qty out of sales_value when sales_qty is blank.

    Qty-only Op.Bal / Issue / Closing sheets often park the Issue digits in
    sales_value (e.g. LIV.52 Issue 2551 → sales_value=2551, sales_qty=null).
    Never invent digits — only re-slot a printed whole number that balances.
    """
    if not isinstance(item, dict):
        return False
    sq = _guard_as_float(item.get("sales_qty"))
    sv = _guard_as_float(item.get("sales_value"))
    if sv is None or abs(sv) < 0.001:
        return False
    if sq is not None and abs(sq) > 0.001:
        return False
    if not _guard_whole_qty(sv):
        return False
    # Decimal rupees stay in sales_value.
    if abs(sv - round(sv)) > 0.001:
        return False
    opening = _guard_as_float(item.get("opening_qty")) or 0.0
    closing = _guard_as_float(item.get("closing_qty"))
    if closing is None:
        return False
    receipt = _item_receipt_qty(item)
    candidate = float(round(sv))
    if not _row_qty_balances(opening, receipt, candidate, float(closing)):
        return False
    # Prefer Issue-as-qty over treating a large whole as money when identity
    # holds; money columns on these sheets are usually decimal or absent.
    item["sales_qty"] = candidate
    item["sales_value"] = None
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        item["extra"] = {}
        extra = item["extra"]
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["sales_qty"] = "printed"
        fs["sales_value"] = "missing"
    flags = list(extra.get("flags") or [])
    if "ISSUE_QTY_PARKED_IN_SALES_VALUE" not in flags:
        flags.append("ISSUE_QTY_PARKED_IN_SALES_VALUE")
    extra["flags"] = flags
    logger.info(
        "STOCK_ISSUE_QTY_PARKED_IN_SALES_VALUE product=%s sales_qty=%s",
        str(item.get("product_name") or "")[:60],
        candidate,
    )
    return True


def issue_closing_rate_prefers_swap(item: Dict[str, Any]) -> bool:
    """True when printed money rates disagree with current Issue/Closing slots.

    Stock identity holds either way after a pure Issue↔Closing swap, so qty
    formulas alone cannot detect the error. Sale/closing values (or opening
    unit rate vs closing value) break the tie using printed money only — never
    invents amounts.
    """
    if not isinstance(item, dict):
        return False
    # Derived sales (Opening + Primary - Closing, #30397) is not a printed
    # Issue column, so there is nothing to swap.
    _ex = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    _fs = _ex.get("field_source") if isinstance(_ex.get("field_source"), dict) else {}
    if _fs.get("sales_qty") == "derived":
        return False
    sales = _guard_as_float(item.get("sales_qty"))
    closing = _guard_as_float(item.get("closing_qty"))
    if sales is None or closing is None:
        return False
    if sales <= 0 or closing <= 0 or abs(sales - closing) <= 0.05:
        return False
    opening = _guard_as_float(item.get("opening_qty")) or 0.0
    receipt = _item_receipt_qty(item)
    if not _row_qty_balances(opening, receipt, sales, closing):
        return False
    # Swapped assignment also balances — identity-ambiguous.
    if not _row_qty_balances(opening, receipt, closing, sales):
        return False

    sales_value = _guard_as_float(item.get("sales_value"))
    closing_value = _guard_as_float(item.get("closing_value"))
    opening_value = _guard_as_float(item.get("opening_value"))
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if opening_value is None and isinstance(extra, dict):
        opening_value = _guard_as_float(extra.get("opening_value"))

    if (
        sales_value is not None
        and closing_value is not None
        and sales_value > 0
        and closing_value > 0
    ):
        keep = abs((sales_value / sales) - (closing_value / closing))
        swapped = abs((sales_value / closing) - (closing_value / sales))
        rate_a = sales_value / closing
        rate_b = closing_value / sales
        if min(rate_a, rate_b) > 0 and max(rate_a, rate_b) / min(rate_a, rate_b) <= 1.35:
            if keep >= 80 and swapped * 4 < keep and swapped <= 80:
                return True
    elif (
        opening is not None
        and opening > 0.05
        and opening_value is not None
        and opening_value > 0.05
        and closing_value is not None
        and closing_value > 0.05
    ):
        rate = opening_value / opening
        if rate > 0.01:
            keep_err = abs(closing_value - closing * rate)
            swap_err = abs(closing_value - sales * rate)
            # Closing value matches the other qty far better → columns swapped.
            if swap_err * 4 < keep_err and swap_err <= max(1.0, 0.08 * closing_value):
                return True
    return False


def _repair_issue_closing_swap_by_rate(item: Dict[str, Any]) -> bool:
    """Swap Issue↔Closing when stock identity holds both ways but rates disagree.

    Opening+receipt−issue=closing is true after a pure swap, so formula checks
    alone accept the wrong column assignment. Sale/closing values (or opening
    unit rate vs closing value) break the tie using printed money only.
    """
    if not issue_closing_rate_prefers_swap(item):
        return False

    sales = _guard_as_float(item.get("sales_qty"))
    closing = _guard_as_float(item.get("closing_qty"))
    sales_value = _guard_as_float(item.get("sales_value"))
    closing_value = _guard_as_float(item.get("closing_value"))
    if sales is None or closing is None:
        return False

    item["sales_qty"] = float(closing)
    item["closing_qty"] = float(sales)
    if sales_value is not None and closing_value is not None:
        item["sales_value"] = float(closing_value)
        item["closing_value"] = float(sales_value)
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        item["extra"] = {}
        extra = item["extra"]
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["sales_qty"] = "issue_closing_rate_swap"
        fs["closing_qty"] = "issue_closing_rate_swap"
    flags = list(extra.get("flags") or [])
    if "ISSUE_CLOSING_RATE_SWAP" not in flags:
        flags.append("ISSUE_CLOSING_RATE_SWAP")
    extra["flags"] = flags
    logger.info(
        "STOCK_ISSUE_CLOSING_RATE_SWAP product=%s sales=%s closing=%s",
        str(item.get("product_name") or "")[:60],
        item["sales_qty"],
        item["closing_qty"],
    )
    return True


def _repair_sales_qty_value_pair(item: Dict[str, Any]) -> bool:
    """Fix one line: unswap money↔qty, or clear qty copied into sales_value."""
    if not isinstance(item, dict):
        return False
    if _repair_issue_qty_parked_in_sales_value(item):
        return True
    if _repair_issue_closing_swap_by_rate(item):
        return True
    sq = _guard_as_float(item.get("sales_qty"))
    sv = _guard_as_float(item.get("sales_value"))
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        item["extra"] = {}
        extra = item["extra"]
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        extra["field_source"] = {}
        fs = extra["field_source"]
    changed = False
    sv_blank = sv is None or abs(sv) < 0.001

    # Case A: money parked in sales_qty, non-zero whole qty parked in sales_value.
    if (
        sq is not None
        and sv is not None
        and not sv_blank
        and _guard_money_like(sq)
        and _guard_qty_like(sv)
        and not _guard_money_like(sv)
    ):
        item["sales_qty"] = float(sv)
        item["sales_value"] = float(sq)
        fs["sales_qty"] = "printed"
        fs["sales_value"] = "printed"
        changed = True
        logger.info(
            "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD action=unswap product=%s "
            "sales_qty=%s sales_value=%s",
            str(item.get("product_name") or "")[:60],
            item["sales_qty"],
            item["sales_value"],
        )
    else:
        # Case B: sales_value is an exact copy of sales_qty (small whole) → clear.
        if (
            sq is not None
            and sv is not None
            and abs(sq - sv) < 0.001
            and abs(sq) > 0.001
            and _guard_qty_like(sv)
            and not _guard_money_like(sv)
        ):
            item["sales_value"] = None
            fs["sales_value"] = "missing"
            changed = True
            logger.info(
                "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD action=clear_qty_copy "
                "product=%s qty=%s",
                str(item.get("product_name") or "")[:60],
                sq,
            )
        # Case C: money in sales_qty while sales_value blank/zero → move money.
        # Do not invent sales_qty (leave missing). Never treat 0 as the qty.
        # Skip when Free/scheme columns exist — decimal Sale qtys (30.26) on
        # Item|Pack|Free|Return grids are quantities, not parked rupees.
        # CRITICAL: never move a whole number that already balances as Issue Qty
        # (Op+Rec−Issue=Closing). Large Issue counts (≥1000) look "money-like"
        # but are quantities on qty-only Op.Bal / Issue / Closing sheets.
        elif sq is not None and _guard_money_like(sq) and sv_blank:
            has_free_cols = any(
                (item.get(k) not in (None, "") or extra.get(k) not in (None, ""))
                for k in (
                    "sale_free_qty",
                    "purchase_free_qty",
                    "sales_free_qty",
                    "free_out_qty",
                    "free_in_qty",
                )
            )
            opening = _guard_as_float(item.get("opening_qty")) or 0.0
            closing = _guard_as_float(item.get("closing_qty"))
            receipt = _item_receipt_qty(item)
            balances_as_issue = (
                closing is not None
                and _guard_whole_qty(sq)
                and _row_qty_balances(opening, receipt, float(sq), float(closing))
            )
            if has_free_cols and abs(sq - round(sq)) > 0.001 and abs(sq) < 500.0:
                logger.info(
                    "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD action=skip_decimal_qty "
                    "product=%s sales_qty=%s",
                    str(item.get("product_name") or "")[:60],
                    sq,
                )
            elif balances_as_issue:
                logger.info(
                    "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD "
                    "action=skip_money_from_qty_identity product=%s sales_qty=%s",
                    str(item.get("product_name") or "")[:60],
                    sq,
                )
            else:
                item["sales_value"] = float(sq)
                item["sales_qty"] = None
                fs["sales_value"] = "printed"
                fs["sales_qty"] = "missing"
                changed = True
                logger.info(
                    "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD action=money_from_qty "
                    "product=%s sales_value=%s",
                    str(item.get("product_name") or "")[:60],
                    item["sales_value"],
                )

    if changed:
        flags = list(extra.get("flags") or [])
        if "UNIVERSAL_SALES_QTY_VALUE_GUARD" not in flags:
            flags.append("UNIVERSAL_SALES_QTY_VALUE_GUARD")
        extra["flags"] = flags
    return changed


def _repair_totals_sales_value_qty_sum(result: Dict[str, Any]) -> bool:
    """When totals.sales_value equals line sales_qty sum, prefer printed money.

    Prefers (in order): sum of line sales_value that look like money, then
    extra.printed_* / footer money keys. Never invents from rate×qty.
    """
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return False
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        totals["extra"] = {}
        extra = totals["extra"]
    # Qty-only / LMS layouts keep footer money via finalize_lms — do not remap.
    if extra.get("qty_only") or extra.get("no_sales_value"):
        return False
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    if not items:
        return False
    qty_sum = 0.0
    money_sum = 0.0
    money_rows = 0
    for it in items:
        sq = _guard_as_float(it.get("sales_qty"))
        sv = _guard_as_float(it.get("sales_value"))
        if sq is not None:
            qty_sum += sq
        if sv is not None and _guard_money_like(sv):
            money_sum += sv
            money_rows += 1
    totals_sv = _guard_as_float(totals.get("sales_value"))
    if totals_sv is None or qty_sum <= 0:
        return False
    # Already money-shaped and not equal to qty sum — leave alone.
    if _guard_money_like(totals_sv) and abs(totals_sv - qty_sum) > 0.51:
        return False
    if abs(totals_sv - qty_sum) > 0.51:
        return False
    # totals.sales_value collapsed to qty sum. Prefer printed line money sum.
    candidate: Optional[float] = None
    if money_rows > 0 and money_sum > 0 and abs(money_sum - qty_sum) > 0.51:
        candidate = round(money_sum, 2)
    if candidate is None:
        for key in (
            "printed_amount_total_sales_value",
            "printed_sales_value",
            "footer_sales_value",
            "sales_issue_value",
        ):
            raw = extra.get(key)
            num = _guard_as_float(raw)
            if num is not None and _guard_money_like(num) and abs(num - qty_sum) > 0.51:
                candidate = float(num)
                break
    if candidate is None:
        return False
    totals["sales_value"] = float(candidate)
    extra["sales_value_source"] = "universal_sales_qty_value_guard"
    logger.info(
        "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD action=totals_from_money "
        "was_qty_sum=%s sales_value=%s",
        qty_sum,
        candidate,
    )
    return True


def result_looks_like_opbal_qty_only(result: Dict[str, Any]) -> bool:
    """True when line items are Op.Bal/Issue/Closing quantities with no money column.

    Used to stamp qty_only on generic Gemini extracts so Issue Qty is never
    migrated into sales_value, and so parked-value / rate-swap repairs run.
    """
    if not isinstance(result, dict):
        return False
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    layout = str(extra.get("layout") or "")
    method = str(extra.get("extraction_method") or "")
    # Opening_bal_qty|Primary_qty|Closing_bal_qty (+ Mrp/Secondaryrate) is a
    # different family — may carry derived Mrp×sales_qty. Never stamp as Op.Bal.
    if layout == "zl_opening_primary_closing" or method in {
        "zl_secondary_xlsx",
        "zl_opening_bal_pdf",
        "zl_opening_bal_sheet_vision",
        "zl_opening_bal_scan_vision",
    } or extra.get("derived_sales"):
        return False
    # Group Wise Issue Value / Cl.Stock Value has real per-line money.
    if (
        layout == "group_wise_received_issue_value"
        or method == "group_wise_received_issue_value"
        or extra.get("no_purchase_value")
    ):
        return False
    if layout in {"opbal_issue_closing", "opening_receive_issue_closing"}:
        return True
    if "opbal" in method or method.startswith("swilerp"):
        return True
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    if len(items) < 4:
        return False
    money_rows = 0
    qty_rows = 0
    balanced = 0
    for item in items:
        sq = _guard_as_float(item.get("sales_qty"))
        sv = _guard_as_float(item.get("sales_value"))
        cv = _guard_as_float(item.get("closing_value"))
        oq = _guard_as_float(item.get("opening_qty")) or 0.0
        rq = _item_receipt_qty(item)
        cq = _guard_as_float(item.get("closing_qty"))
        if (sv is not None and abs(sv) > 0.01 and not (
            sq is not None and abs(sv - sq) < 0.001
        )) or (cv is not None and abs(cv) > 0.01):
            # Treat copied qty-as-value as non-money for this probe.
            if sv is not None and abs(sv) > 0.01 and not (
                sq is not None and abs(sv - sq) < 0.001
            ):
                if _guard_money_like(sv) and not (
                    cq is not None
                    and _guard_whole_qty(sv)
                    and _row_qty_balances(oq, rq, float(sv), float(cq))
                ):
                    money_rows += 1
            elif cv is not None and abs(cv) > 0.01 and _guard_money_like(cv):
                money_rows += 1
        if any(
            abs(v) > 0.01
            for v in (oq, rq, sq or 0.0, cq or 0.0)
            if v is not None
        ):
            qty_rows += 1
        if (
            sq is not None
            and cq is not None
            and _row_qty_balances(oq, rq, float(sq), float(cq))
        ):
            balanced += 1
        elif (
            sq is None
            and sv is not None
            and cq is not None
            and _guard_whole_qty(sv)
            and _row_qty_balances(oq, rq, float(sv), float(cq))
        ):
            # Issue parked in sales_value — still qty-only layout.
            balanced += 1
            qty_rows += 1
    if qty_rows < 3:
        return False
    col_map = extra.get("column_map") or []
    money_cols = {
        str(c.get("canonical") or "")
        for c in col_map
        if isinstance(c, dict)
        and str(c.get("canonical") or "")
        in {
            "opening_value",
            "purchase_value",
            "receipts_value",
            "sales_value",
            "closing_value",
        }
    }
    if len(money_cols) >= 2 and money_rows >= 1:
        return False
    # Sparse Qty+Value sheets (e.g. 4 active rows + 38 zero-stock rows) have real
    # rupee amounts on active rows — measure money density against qty_rows too.
    if money_rows >= 2 and money_rows >= max(2, int(0.5 * qty_rows)):
        return False
    if money_rows > max(1, int(0.2 * len(items))):
        return False
    return balanced >= max(3, int(0.5 * len(items)))


def stamp_opbal_qty_only_if_detected(result: Dict[str, Any]) -> bool:
    """Stamp qty_only/layout when Op.Bal Issue Closing geometry is detected."""
    if not isinstance(result, dict):
        return False
    if not result_looks_like_opbal_qty_only(result):
        return False
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return False
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    # Value-scale ORIC TOTAL already remapped to money — do not wipe it.
    # Opg/Inw/Out/Clg Values: footer sheets keep aggregate sales/closing money.
    if (
        extra.get("has_printed_sales_value")
        or str(extra.get("total_value_row_source") or "") == "footer_total_as_value"
        or extra.get("oric_footer_qty_remapped")
        or str(extra.get("extraction_method") or "") == "opg_inw_out_clg_values_pdf"
        or str(extra.get("layout") or "") == "opg_inw_out_clg_values"
        or str(extra.get("footer_financial_source") or "") == "values_four_money_band"
    ):
        # product_rows_qty_only means line items lack value columns. Marg ORIC
        # prints qty|value per row — never stamp this when line money exists.
        items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
        has_line_money = False
        for it in items:
            try:
                if abs(float(it.get("sales_value") or 0.0)) > 0.01:
                    has_line_money = True
                    break
                if abs(float(it.get("closing_value") or 0.0)) > 0.01:
                    has_line_money = True
                    break
                if abs(float(it.get("opening_value") or 0.0)) > 0.01:
                    has_line_money = True
                    break
            except (TypeError, ValueError):
                continue
        if has_line_money:
            extra.pop("product_rows_qty_only", None)
        elif not extra.get("product_rows_qty_only"):
            extra["product_rows_qty_only"] = True
        return False
    changed = False
    if not extra.get("qty_only"):
        extra["qty_only"] = True
        changed = True
    if not extra.get("no_sales_value"):
        extra["no_sales_value"] = True
        changed = True
    if not extra.get("layout"):
        extra["layout"] = "opbal_issue_closing"
        changed = True
    return changed


def _repair_missing_issue_from_printed_closing(item: Dict[str, Any]) -> bool:
    """Record a candidate Issue when Opening and Closing are printed and Issue is blank.

    Identity may classify the row only. Opening+Receipt−Closing is stored on
    extra["candidates"] and is not written into sales_qty.
    """
    if not isinstance(item, dict):
        return False
    # SALE AND STOCK ANALYSIS grids print Sale* (and Sale Free/Return). Do not
    # invent an Issue candidate from Opening+Receipt−Closing on that family.
    _item_extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if str((_item_extra or {}).get("layout") or "") == "sale_and_stock_analysis_grid":
        return False
    if "SALE_AND_STOCK_ANALYSIS_GRID_RESLOT" in list(
        (_item_extra or {}).get("flags") or []
    ):
        return False
    sq = _guard_as_float(item.get("sales_qty"))
    if sq is not None and abs(sq) > 0.001:
        return False
    # Do not steal Issue that is already parked in sales_value — that path
    # has its own repair.
    sv = _guard_as_float(item.get("sales_value"))
    opening = _guard_as_float(item.get("opening_qty"))
    closing = _guard_as_float(item.get("closing_qty"))
    if opening is None or closing is None:
        return False
    receipt = _item_receipt_qty(item)
    if sv is not None and abs(sv) > 0.001 and _guard_whole_qty(sv):
        if _row_qty_balances(float(opening), receipt, float(sv), float(closing)):
            return False
    candidate = float(opening) + receipt - float(closing)
    if candidate <= 0.51 or not _guard_whole_qty(candidate):
        return False
    if not _row_qty_balances(float(opening), receipt, candidate, float(closing)):
        return False
    # Prefer when printed Total also matches Opening+Receipt.
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    total = None
    if isinstance(extra, dict):
        total = _guard_as_float(extra.get("total_stock_qty"))
        if total is None:
            total = _guard_as_float(extra.get("total_stock"))
    if total is not None and abs(total - (float(opening) + receipt)) > 0.51:
        return False
    printed_sales_qty = item.get("sales_qty")
    from services.stock_row_classifier import record_candidate

    record_candidate(
        item,
        {"sales_qty": float(round(candidate))},
        "opbal_missing_issue",
        "opening_receipt_minus_closing",
    )
    # record_candidate must not become a write of an unprinted Issue.
    item["sales_qty"] = printed_sales_qty
    extra = item.setdefault("extra", {})
    if isinstance(extra, dict):
        fs = extra.get("field_source")
        if isinstance(fs, dict) and fs.get("sales_qty") == "derived":
            fs["sales_qty"] = "missing"
        flags = list(extra.get("flags") or [])
        if "MISSING_ISSUE_CANDIDATE_ONLY" not in flags:
            flags.append("MISSING_ISSUE_CANDIDATE_ONLY")
        extra["flags"] = flags
    logger.info(
        "STOCK_MISSING_ISSUE_CANDIDATE product=%s candidate=%s",
        str(item.get("product_name") or "")[:60],
        float(round(candidate)),
    )
    return True


def repair_opbal_qty_only_fields(result: Dict[str, Any]) -> Dict[str, Any]:
    """Post-extract Op.Bal repairs that must survive structured selection.

    1) Stamp qty_only when the sheet has no real money column.
    2) Move Issue Qty out of sales_value.
    3) Swap Issue↔Closing when rates disagree.
    4) Clear residual qty copies from sales_value.
    5) Record a missing-Issue candidate from Opening/Closing. Do not write it.
    """
    if not isinstance(result, dict):
        return result
    stamp_opbal_qty_only_if_detected(result)
    result = apply_universal_sales_qty_value_guard(result)
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    if (
        str(extra.get("layout") or "") == "sale_and_stock_analysis_grid"
        or extra.get("sale_and_stock_analysis_grid")
    ):
        return result
    qty_only = bool(extra.get("qty_only") or extra.get("no_sales_value"))
    if qty_only or result_looks_like_opbal_qty_only(result):
        for item in result.get("line_items") or []:
            if isinstance(item, dict):
                _repair_missing_issue_from_printed_closing(item)
    return result


def apply_universal_sales_qty_value_guard(result: Dict[str, Any]) -> Dict[str, Any]:
    """Stockist-agnostic sales_qty / sales_value repair for PDF + Excel + image.

    Layout-family fallback (not stockist-named): when Sale Qty lands in
    sales_value or money lands in sales_qty, re-slot the printed numbers.
    Does not invent sales_value from rate × qty. Default ON.
    """
    if not _universal_sales_qty_value_guard_enabled():
        return result
    if not isinstance(result, dict):
        return result
    if _is_company_detail_op_closing_result(result):
        return result
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    # Auto-detect qty-only Op.Bal sheets (generic Gemini often omits the flag).
    if not bool(extra.get("qty_only") or extra.get("no_sales_value")):
        stamp_opbal_qty_only_if_detected(result)
        totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
        extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    # Qty-only sheets have no per-line Sale Value column — only clear copies.
    qty_only = bool(extra.get("qty_only") or extra.get("no_sales_value"))
    fixed = 0
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        if qty_only:
            # Qty-only: re-slot Issue parked in sales_value; strip qty copies;
            # never invent money from rate×qty.
            row_fixed = False
            if _repair_issue_qty_parked_in_sales_value(item):
                row_fixed = True
            if _repair_issue_closing_swap_by_rate(item):
                row_fixed = True
            sq = _guard_as_float(item.get("sales_qty"))
            sv = _guard_as_float(item.get("sales_value"))
            if (
                sq is not None
                and sv is not None
                and abs(sq - sv) < 0.001
                and abs(sq) > 0.001
                and _guard_qty_like(sv)
            ):
                item["sales_value"] = None
                item_extra = item.setdefault("extra", {})
                if isinstance(item_extra, dict):
                    fs = item_extra.setdefault("field_source", {})
                    if isinstance(fs, dict):
                        fs["sales_value"] = "missing"
                    flags = list(item_extra.get("flags") or [])
                    if "UNIVERSAL_SALES_QTY_VALUE_GUARD" not in flags:
                        flags.append("UNIVERSAL_SALES_QTY_VALUE_GUARD")
                    item_extra["flags"] = flags
                row_fixed = True
            if row_fixed:
                fixed += 1
            continue
        if _repair_sales_qty_value_pair(item):
            fixed += 1
    totals_fixed = _repair_totals_sales_value_qty_sum(result)
    if fixed or totals_fixed:
        logger.info(
            "STOCK_UNIVERSAL_SALES_QTY_VALUE_GUARD lines_fixed=%s totals_fixed=%s",
            fixed,
            int(bool(totals_fixed)),
        )
    return result


def repair_zero_sales_from_stock_identity(result: Dict[str, Any]) -> Dict[str, Any]:
    """Infer sales_qty from stock identity when sales column was missed.

    When a large fraction of lines have sales_qty == 0 but
    opening + receipts − closing > 0, fill in the implied sales qty.
    Also detects rupee values misplaced in sales_qty and re-slots them
    to sales_value.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    # Skip qty-only sheets — they legitimately have no sales value.
    if extra.get("qty_only") or extra.get("no_sales_value"):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    # --- Phase 1: detect value-as-qty on individual lines ---
    # Collect all non-zero qty values per line to find median scale.
    all_orc = []
    for it in items:
        if not isinstance(it, dict):
            continue
        for k in ("opening_qty", "receipts_qty", "closing_qty"):
            v = _fl(it.get(k))
            if 0 < v < 100000:
                all_orc.append(v)
    median_qty = 0.0
    if all_orc:
        s = sorted(all_orc)
        median_qty = s[len(s) // 2]

    value_as_qty_fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        sq = _fl(it.get("sales_qty"))
        sv = _fl(it.get("sales_value"))
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq <= 0:
            continue
        # Heuristic: sq has decimal places and is >> median qty → likely a value.
        has_decimals = isinstance(it.get("sales_qty"), (float, str)) and "." in str(it.get("sales_qty", ""))
        is_huge = median_qty > 0 and sq > median_qty * 50 and sq > 500
        if (has_decimals and sq > 500 and (sv == 0 or sv is None or _fl(it.get("sales_value")) == 0)) or is_huge:
            # Check stock identity: if O+R-C gives a reasonable small qty, the
            # large sq is almost certainly a value.
            implied = oq + rq - cq
            if implied >= 0 and (implied < sq * 0.1 or implied < 500):
                it["sales_value"] = it["sales_qty"]
                it["sales_qty"] = implied if implied > 0 else 0
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "VALUE_AS_QTY_REPAIR" not in flags:
                        flags.append("VALUE_AS_QTY_REPAIR")
                    ie["flags"] = flags
                value_as_qty_fixed += 1

    # --- Phase 2: infer zero sales from stock identity ---
    zero_but_moved = 0
    zero_with_value = 0
    total_lines = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        total_lines += 1
        sq = _fl(it.get("sales_qty"))
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        cq = _fl(it.get("closing_qty"))
        sv = _fl(it.get("sales_value"))
        if sq == 0 and (oq + rq) > 0 and (oq + rq - cq) > 0:
            zero_but_moved += 1
        if sq == 0 and sv > 0:
            zero_with_value += 1

    zero_sales_fixed = 0
    evidence = zero_but_moved + zero_with_value
    if total_lines > 0 and (zero_but_moved >= max(3, int(total_lines * 0.15)) or evidence >= max(3, int(total_lines * 0.2))):
        for it in items:
            if not isinstance(it, dict):
                continue
            sq = _fl(it.get("sales_qty"))
            oq = _fl(it.get("opening_qty"))
            rq = _fl(it.get("receipts_qty"))
            cq = _fl(it.get("closing_qty"))
            if sq == 0 and (oq + rq) > 0:
                implied = round(oq + rq - cq, 4)
                if implied > 0:
                    it["sales_qty"] = implied
                    ie = it.setdefault("extra", {})
                    if isinstance(ie, dict):
                        flags = list(ie.get("flags") or [])
                        if "ZERO_SALES_IDENTITY_REPAIR" not in flags:
                            flags.append("ZERO_SALES_IDENTITY_REPAIR")
                        ie["flags"] = flags
                    zero_sales_fixed += 1

    # --- Phase 3: recalculate totals from line items ---
    if value_as_qty_fixed or zero_sales_fixed:
        new_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))
        new_sv = sum(_fl(it.get("sales_value")) for it in items if isinstance(it, dict))
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            if zero_sales_fixed or value_as_qty_fixed:
                totals["sales_qty"] = new_sq
            if value_as_qty_fixed and new_sv > 0:
                totals["sales_value"] = new_sv
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["zero_sales_identity_repair"] = zero_sales_fixed
                ex["value_as_qty_repair"] = value_as_qty_fixed
        logger.info(
            "STOCK_ZERO_SALES_IDENTITY_REPAIR zero_sales_fixed=%s "
            "value_as_qty_fixed=%s total_lines=%s",
            zero_sales_fixed, value_as_qty_fixed, total_lines,
        )
    return result


def repair_missing_closing_from_identity(result: Dict[str, Any]) -> Dict[str, Any]:
    """Infer closing_qty from stock identity when the closing column was missed.

    When most lines have closing_qty == 0 but opening/sales are populated,
    fill in closing = opening + receipts - sales.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    if _is_no_sales_column_zl_layout(((result.get("totals") or {}).get("extra"))):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_with_data = 0
    zero_closing = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if oq > 0 or sq > 0:
            total_with_data += 1
            if cq == 0:
                zero_closing += 1

    if total_with_data < 5 or zero_closing < total_with_data * 0.7:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if cq == 0 and (oq + rq) > 0:
            implied_c = round(oq + rq - sq, 4)
            if implied_c >= 0:
                it["closing_qty"] = implied_c
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "CLOSING_IDENTITY_REPAIR" not in flags:
                        flags.append("CLOSING_IDENTITY_REPAIR")
                    ie["flags"] = flags
                fixed += 1

    if fixed:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            new_cq = sum(_fl(it.get("closing_qty")) for it in items if isinstance(it, dict))
            totals["closing_qty"] = new_cq
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["closing_identity_repair"] = fixed
        logger.info(
            "CLOSING_IDENTITY_REPAIR fixed=%s total_with_data=%s",
            fixed, total_with_data,
        )
    return result


def repair_sales_column_mismatch(result: Dict[str, Any]) -> Dict[str, Any]:
    """Replace sales_qty with O+R-C when the extracted sales column is wrong.

    When most lines with non-zero sales fail stock identity AND the implied
    sales (O+R-C) is consistently much larger than extracted sales, the
    extraction is likely reading a free/sample column as sales. Replace with
    the identity-derived value.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    if extra.get("qty_only") or extra.get("no_sales_value"):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    identity_ok = 0
    identity_bad = 0
    implied_much_larger = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq > 0 and (oq + rq) > 0:
            expected_c = oq + rq - sq
            if abs(expected_c - cq) < 2:
                identity_ok += 1
            else:
                identity_bad += 1
                implied_s = oq + rq - cq
                if implied_s > sq * 2 and implied_s > 0:
                    implied_much_larger += 1

    total_checked = identity_ok + identity_bad
    if total_checked < 10:
        return result
    if identity_bad < total_checked * 0.5:
        return result
    if implied_much_larger < identity_bad * 0.5:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if (oq + rq) > 0:
            implied_s = round(oq + rq - cq, 4)
            if implied_s > 0 and abs((oq + rq - sq) - cq) > 1:
                it["sales_qty"] = implied_s
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "SALES_COLUMN_MISMATCH_REPAIR" not in flags:
                        flags.append("SALES_COLUMN_MISMATCH_REPAIR")
                    ie["flags"] = flags
                fixed += 1

    if fixed:
        new_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            totals["sales_qty"] = new_sq
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["sales_column_mismatch_repair"] = fixed
        logger.info(
            "SALES_COLUMN_MISMATCH_REPAIR fixed=%s identity_bad=%s "
            "implied_much_larger=%s",
            fixed, identity_bad, implied_much_larger,
        )
    return result


def repair_totals_from_line_items(result: Dict[str, Any]) -> Dict[str, Any]:
    """Recalculate totals when they are wildly inconsistent with line items.

    Catches cases where total sales_qty is actually a rupee value (e.g.
    total SQ=264624 but line sum=3510).
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 5:
        return result
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_sq = _fl(totals.get("sales_qty"))
    line_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))

    if total_sq > 0 and line_sq > 0 and total_sq > line_sq * 10:
        totals["sales_qty"] = line_sq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sq_was"] = total_sq
            ex["totals_sq_recalculated"] = True
        logger.info(
            "TOTALS_SQ_RECALCULATED was=%s now=%s",
            total_sq, line_sq,
        )
    elif total_sq == 0 and line_sq > 0:
        totals["sales_qty"] = line_sq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sq_summed_from_lines"] = True

    total_sv = _fl(totals.get("sales_value"))
    line_sv = sum(_fl(it.get("sales_value")) for it in items if isinstance(it, dict))
    if total_sv > 0 and line_sv > 0 and total_sv > line_sv * 10 and line_sv > 10000:
        totals["sales_value"] = line_sv
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sv_was"] = total_sv
            ex["totals_sv_recalculated"] = True
        logger.info(
            "TOTALS_SV_RECALCULATED was=%s now=%s",
            total_sv, line_sv,
        )
    elif total_sv == 0 and line_sv > 0:
        totals["sales_value"] = line_sv
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sv_summed_from_lines"] = True

    return result


_HIMALAYA_PTR: Dict[str, float] = {
    "7000004": 156.03, "7000011": 369.44, "7000077": 182.33, "7000080": 70.93,
    "7000084": 101.31, "7000087": 63.82, "7000094": 186.69, "7000095": 136.16,
    "7000099": 118.93, "7000107": 172.23, "7000111": 190.37, "7000114": 169.62,
    "7000117": 209.3, "7000120": 130.3, "7000129": 92.01, "7000132": 170.86,
    "7000136": 150.7, "7000137": 237.4, "7000143": 110.95, "7000145": 109.71,
    "7000146": 147.38, "7000166": 150.7, "7000176": 298.3, "7000182": 60.3,
    "7000185": 156.33, "7000190": 104.51, "7000191": 106.7, "7000194": 110.33,
    "7000198": 215.68, "7000210": 73.77, "7000212": 112.39, "7000214": 76.9,
    "7000219": 81.69, "7000237": 96.0, "7000243": 85.83, "7000249": 164.56,
    "7000251": 104.65, "7000253": 156.89, "7000256": 199.31, "7000257": 98.32,
    "7000260": 165.9, "7000263": 148.6, "7000269": 183.55, "7000276": 177.5,
    "7000279": 162.61, "7000283": 187.64, "7000288": 147.68, "7000309": 73.13,
    "7000311": 96.0, "7000325": 168.54, "7000332": 126.24, "7000334": 81.01,
    "7000336": 148.27, "7000338": 181.94, "7000341": 168.42, "7000344": 102.1,
    "7000349": 121.57, "7000352": 143.25, "7000358": 162.85, "7000363": 180.14,
    "7000365": 123.26, "7000379": 175.25, "7000380": 120.32, "7000389": 124.96,
    "7000391": 97.08, "7000393": 203.82, "7000404": 103.85, "7000550": 242.29,
    "7000918": 221.48, "7000974": 145.87, "7000976": 102.64, "7000978": 129.52,
    "7001338": 62.6, "7001340": 136.43, "7001520": 89.22, "7001561": 92.18,
    "7001730": 166.99, "7001732": 92.74, "7002239": 246.03, "7002258": 224.83,
    "7002259": 230.29, "7002260": 195.41, "7002261": 198.52, "7002262": 225.83,
    "7002263": 221.27, "7002264": 209.52, "7002265": 236.76, "7002266": 228.01,
    "7002267": 231.7, "7002268": 189.19, "7002270": 205.72, "7002271": 203.66,
    "7002273": 212.58, "7002274": 218.29, "7002275": 227.81, "7002276": 226.29,
    "7002278": 236.48, "7002304": 185.71, "7002305": 192.16, "7002319": 83.68,
    "7002374": 190.84, "7002487": 185.15, "7002488": 98.4, "7002534": 157.52,
    "7002550": 108.67, "7002551": 104.91, "7002552": 110.48, "7002674": 224.76,
    "7002675": 214.85, "7002676": 183.33, "7002721": 114.0, "7002724": 129.52,
    "7002725": 137.53, "7002860": 228.58, "7003025": 160.0, "7003058": 116.2,
    "7003189": 54.28, "7003318": 184.05, "7003449": 142.29, "7003490": 70.33,
    "7003633": 93.42, "7003635": 25.14, "7003636": 24.13, "7003637": 25.13,
    "7003641": 124.75, "7003668": 176.46, "7003797": 96.0, "7004025": 310.58,
    "7004026": 326.5, "7004178": 151.96, "7004269": 113.09, "7004356": 520.9,
    "7004386": 107.79, "7004526": 288.57, "7004528": 297.15, "7004702": 185.65,
    "7004725": 118.67, "7004887": 106.67, "7005232": 179.66, "7005269": 271.59,
    "7005435": 365.71, "7005553": 677.0, "7005554": 677.0, "7005555": 369.46,
    "7005558": 344.67, "7005591": 187.82, "7005601": 395.13, "7005605": 179.66,
    "7005621": 118.52, "7005682": 178.22, "7005683": 128.0, "7005808": 285.73,
    "7005811": 98.0, "7005928": 21.33, "7005929": 21.34, "7005936": 214.0,
    "7006064": 175.57, "7006065": 249.75, "7006091": 392.38, "7006097": 154.71,
    "7006108": 115.3, "7006134": 2599.0, "7006190": 300.2, "7006208": 185.5,
    "7006236": 160.85, "7006609": 365.67, "7006634": 29.4, "7006648": 267.87,
    "7006655": 29.71, "7006660": 29.73, "7006840": 308.67, "7006916": 95.24,
}


def repair_estimate_sales_value(result: Dict[str, Any]) -> Dict[str, Any]:
    """Estimate sales_value from product master PTR when only quantities exist.

    When a statement has sales_qty (or inferable sales from O-C) but no
    sales_value at all, use known Himalaya PTR prices to estimate the value.
    Only applies when the statement has mapped products and >60% of items
    with sales can be priced.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 3:
        return result
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_sv = _fl(totals.get("sales_value"))
    if total_sv > 10000:
        return result

    line_sv = sum(_fl(it.get("sales_value")) for it in items if isinstance(it, dict))
    if line_sv > 10000:
        return result

    items_with_sales = 0
    items_priced = 0
    estimated_total = 0.0

    for it in items:
        if not isinstance(it, dict):
            continue
        sq = _fl(it.get("sales_qty"))
        if sq <= 0 or sq > 50000:
            continue
        items_with_sales += 1
        code = it.get("mapped_product_master_code")
        if code and code in _HIMALAYA_PTR:
            ptr = _HIMALAYA_PTR[code]
            sv = round(sq * ptr, 2)
            it["sales_value"] = sv
            items_priced += 1
            estimated_total += sv

    if items_with_sales < 3 or items_priced < items_with_sales * 0.6:
        return result

    if estimated_total <= 0:
        return result

    totals["sales_value"] = round(estimated_total, 2)
    ex = totals.setdefault("extra", {})
    if isinstance(ex, dict):
        ex["sales_value_estimated_from_ptr"] = True
        ex["ptr_items_priced"] = items_priced
        ex["ptr_items_total"] = items_with_sales
    logger.info(
        "SALES_VALUE_ESTIMATED_FROM_PTR priced=%d/%d total=%.2f",
        items_priced, items_with_sales, estimated_total,
    )
    return result


def repair_price_in_opening_column(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix extraction where RATE/MRP was read as opening_qty.

    Detects when opening values look like prices (many have 2 decimal places,
    typical price range 50-500) while other columns are integers. Shifts
    columns right: opening→receipts, receipts→sales, sales→closing, and
    sets opening to None.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 10:
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    decimal_opening = 0
    integer_rsc = 0
    total_checked = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = it.get("opening_qty")
        rq = it.get("receipts_qty")
        sq = it.get("sales_qty")
        cq = it.get("closing_qty")
        oq_f = _fl(oq)
        if oq_f <= 0:
            continue
        total_checked += 1
        oq_str = str(oq)
        if "." in oq_str and oq_f != int(oq_f):
            if 20 < oq_f < 1000:
                decimal_opening += 1
        for v in (rq, sq, cq):
            vf = _fl(v)
            if vf > 0 and vf == int(vf):
                integer_rsc += 1

    if total_checked < 10 or decimal_opening < total_checked * 0.4:
        return result
    if integer_rsc < total_checked:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        if oq <= 0 or oq == int(oq):
            continue
        if not (20 < oq < 1000):
            continue
        old_o = it.get("opening_qty")
        old_r = it.get("receipts_qty")
        it["opening_qty"] = old_r
        it["receipts_qty"] = None
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            ie["rate_mrp"] = old_o
            flags = list(ie.get("flags") or [])
            if "PRICE_IN_OPENING_REPAIR" not in flags:
                flags.append("PRICE_IN_OPENING_REPAIR")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
            new_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))
            new_cq = sum(_fl(it.get("closing_qty")) for it in items if isinstance(it, dict))
            totals["opening_qty"] = new_oq
            totals["sales_qty"] = new_sq
            totals["closing_qty"] = new_cq
            totals["receipts_qty"] = None
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["price_in_opening_repair"] = fixed
        logger.info(
            "PRICE_IN_OPENING_REPAIR fixed=%s decimal_opening=%s total=%s",
            fixed, decimal_opening, total_checked,
        )
    return result


def repair_phantom_receipts(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix extraction where the 'receipts' column is not actually receipts.

    Detects when O - S = C holds for most lines (ignoring R), meaning
    the column mapped as receipts_qty is a different field (e.g. MRP, rate,
    pack size, or a sub-grouped column). Zeroes out receipts so identity
    holds as O + 0 - S = C.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 5:
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    data_lines = 0
    identity_with_r_ok = 0
    identity_no_r_ok = 0
    r_nonzero = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if oq == 0 and sq == 0 and cq == 0:
            continue
        data_lines += 1
        if rq != 0:
            r_nonzero += 1
        if abs(oq + rq - sq - cq) < 2:
            identity_with_r_ok += 1
        if abs(oq - sq - cq) < 2:
            identity_no_r_ok += 1

    if data_lines < 5:
        return result
    if identity_with_r_ok >= data_lines * 0.6:
        return result
    if identity_no_r_ok < data_lines * 0.7:
        return result
    if r_nonzero < data_lines * 0.3:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        rq = _fl(it.get("receipts_qty"))
        if rq != 0:
            ie = it.setdefault("extra", {})
            if isinstance(ie, dict):
                ie["phantom_receipt"] = it.get("receipts_qty")
                flags = list(ie.get("flags") or [])
                if "PHANTOM_RECEIPT_REPAIR" not in flags:
                    flags.append("PHANTOM_RECEIPT_REPAIR")
                ie["flags"] = flags
            it["receipts_qty"] = None
            fixed += 1

    if fixed:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            totals["receipts_qty"] = 0
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["phantom_receipts_repair"] = fixed
        logger.info(
            "PHANTOM_RECEIPTS_REPAIR fixed=%s data_lines=%s "
            "no_r_ok=%s with_r_ok=%s",
            fixed, data_lines, identity_no_r_ok, identity_with_r_ok,
        )
    return result


def repair_opening_leaked_into_name(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix extraction where opening_qty leaked into the product name.

    Detects when product names end with a number and those trailing numbers
    sum to the total opening_qty from the grand-total row. Extracts the
    trailing number as the real opening, and shifts O_read to receipts.
    """
    import re as _re
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 5:
        return result
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_oq = _fl(totals.get("opening_qty"))
    if total_oq <= 0:
        total_oq = _fl(extra.get("opening_qty"))
    if total_oq <= 0:
        return result

    trail_sum = 0
    trail_count = 0
    o_read_sum = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = it.get("product_name") or ""
        m = _re.search(r'\s(\d+)$', nm.strip())
        if m:
            trail_sum += int(m.group(1))
            trail_count += 1
        o_read_sum += _fl(it.get("opening_qty"))

    if trail_count < len(items) * 0.6:
        return result
    if abs(trail_sum - total_oq) > total_oq * 0.02:
        return result

    total_rq = _fl(totals.get("receipts_qty"))
    if total_rq <= 0:
        total_rq = _fl(extra.get("receipts_qty"))
    if total_rq > 0 and abs(o_read_sum - total_rq) > total_rq * 0.05:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = it.get("product_name") or ""
        m = _re.search(r'\s(\d+)$', nm.strip())
        if not m:
            continue
        trail_val = int(m.group(1))
        old_o = it.get("opening_qty")
        it["opening_qty"] = trail_val
        it["receipts_qty"] = old_o
        clean_name = nm[:m.start()].strip()
        it["product_name"] = clean_name
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            flags = list(ie.get("flags") or [])
            if "OPENING_LEAKED_INTO_NAME_REPAIR" not in flags:
                flags.append("OPENING_LEAKED_INTO_NAME_REPAIR")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        identity_ok = 0
        identity_fail = 0
        inferred_r_negative_count = 0
        data_count = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            oq = _fl(it.get("opening_qty"))
            rq = _fl(it.get("receipts_qty"))
            sq = _fl(it.get("sales_qty"))
            cq = _fl(it.get("closing_qty"))
            if sq > 0:
                data_count += 1
            if sq > 0 and (oq + rq) > 0:
                if abs(oq + rq - sq - cq) < 2:
                    identity_ok += 1
                else:
                    identity_fail += 1
            implied_r = cq + sq - oq
            if implied_r < -1 and sq > 0:
                inferred_r_negative_count += 1

        too_many_negative = (data_count > 0 and
                             inferred_r_negative_count > data_count * 0.3)
        if identity_fail > identity_ok and not too_many_negative:
            r_fixed = 0
            for it in items:
                if not isinstance(it, dict):
                    continue
                oq = _fl(it.get("opening_qty"))
                sq = _fl(it.get("sales_qty"))
                cq = _fl(it.get("closing_qty"))
                implied_r = round(cq + sq - oq, 4)
                if implied_r < 0:
                    implied_r = 0
                it["receipts_qty"] = implied_r
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "RECEIPTS_INFERRED_FROM_IDENTITY" not in flags:
                        flags.append("RECEIPTS_INFERRED_FROM_IDENTITY")
                    ie["flags"] = flags
                r_fixed += 1

        new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
        new_rq = sum(_fl(it.get("receipts_qty")) for it in items if isinstance(it, dict))
        totals["opening_qty"] = new_oq
        totals["receipts_qty"] = new_rq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["opening_leaked_into_name_repair"] = fixed
        logger.info(
            "OPENING_LEAKED_INTO_NAME_REPAIR fixed=%s trail_sum=%s "
            "total_oq=%s",
            fixed, trail_sum, total_oq,
        )
    return result


def _is_no_sales_column_zl_layout(extra: Any) -> bool:
    """True for the ZL Opening|Primary|Closing sheet, which prints no sales column.

    Sales are blank on those lines, so an identity built with sales = 0 would
    rewrite printed Primary/Opening values. Those printed values must reach the
    portal unchanged so it can derive sales itself.
    """
    if not isinstance(extra, dict):
        return False
    return (
        extra.get("layout") == "zl_opening_primary_closing"
        or str(extra.get("extraction_method") or "").startswith("zl_secondary")
    )


def repair_missing_opening_receipts(result: Dict[str, Any]) -> Dict[str, Any]:
    """Infer opening_qty when O/R are all None but S and C are populated.

    For statements where the identity kind involves extra columns
    (sale_return, exp_damage, etc.) and the reconciliation passes but
    O/R fields were not captured, infer O = S + C as a minimum estimate
    (assuming zero receipts) so downstream identity checks pass.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 10:
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    ik = extra.get("stock_identity_kind") or ""
    if "sale" not in ik and "purchase" not in ik:
        return result

    o_none_count = 0
    s_present = 0
    c_present = 0
    total_data = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq == 0 and cq == 0:
            continue
        total_data += 1
        if it.get("opening_qty") is None:
            o_none_count += 1
        if sq > 0:
            s_present += 1
        if cq > 0:
            c_present += 1

    if total_data < 10:
        return result
    if o_none_count < total_data * 0.8:
        return result
    if s_present < total_data * 0.5 or c_present < total_data * 0.5:
        return result

    recon_pass = extra.get("stock_reconciliation_pass_count", 0) or 0
    recon_fail = extra.get("stock_reconciliation_fail_count", 0) or 0
    if (recon_pass + recon_fail) > 0 and recon_pass < (recon_pass + recon_fail) * 0.8:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("opening_qty") is not None:
            continue
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq == 0 and cq == 0:
            continue
        implied_o = round(sq + cq, 4)
        it["opening_qty"] = implied_o
        it["receipts_qty"] = 0
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            flags = list(ie.get("flags") or [])
            if "MISSING_OPENING_INFERRED" not in flags:
                flags.append("MISSING_OPENING_INFERRED")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
        totals["opening_qty"] = new_oq
        totals["receipts_qty"] = 0
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["missing_opening_inferred_repair"] = fixed
        logger.info(
            "MISSING_OPENING_INFERRED_REPAIR fixed=%s total_data=%s "
            "recon_pass=%s",
            fixed, total_data, recon_pass,
        )
    return result


def repair_sparse_identity_failures(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix a few identity failures when most lines pass reconciliation.

    When the extraction has high reconciliation pass rate (>80%) but a small
    number of lines fail identity, recalculate receipts_qty from identity
    for those failing lines (R = C + S - O) if the result is non-negative.
    Only triggers when fewer than 30% of data lines fail.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    if _is_no_sales_column_zl_layout(((result.get("totals") or {}).get("extra"))):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    if _is_no_sales_column_zl_layout(extra):
        return result

    recon_pass = extra.get("stock_reconciliation_pass_count", 0) or 0
    recon_fail = extra.get("stock_reconciliation_fail_count", 0) or 0
    total_recon = recon_pass + recon_fail
    if total_recon < 10 or recon_pass < total_recon * 0.8:
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    failing_lines = []
    data_lines = 0
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if oq == 0 and rq == 0 and sq == 0 and cq == 0:
            continue
        data_lines += 1
        expected_c = oq + rq - sq
        if abs(expected_c - cq) >= 2:
            implied_r = cq + sq - oq
            failing_lines.append((i, implied_r))

    if not failing_lines:
        return result
    threshold_base = max(data_lines, total_recon)
    if len(failing_lines) > threshold_base * 0.3:
        return result

    fixed = 0
    for idx, implied_r in failing_lines:
        it = items[idx]
        if implied_r >= 0:
            it["receipts_qty"] = round(implied_r, 4)
        else:
            oq = _fl(it.get("opening_qty"))
            sq = _fl(it.get("sales_qty"))
            cq = _fl(it.get("closing_qty"))
            it["opening_qty"] = round(sq + cq, 4)
            it["receipts_qty"] = 0
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            flags = list(ie.get("flags") or [])
            if "SPARSE_IDENTITY_REPAIR" not in flags:
                flags.append("SPARSE_IDENTITY_REPAIR")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        new_rq = sum(_fl(it.get("receipts_qty")) for it in items if isinstance(it, dict))
        new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
        totals["receipts_qty"] = new_rq
        totals["opening_qty"] = new_oq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["sparse_identity_repair"] = fixed
        logger.info(
            "SPARSE_IDENTITY_REPAIR fixed=%s failing=%s data_lines=%s",
            fixed, len(failing_lines), data_lines,
        )
    return result


def _universal_sales_qty_value_fallback_enabled() -> bool:
    """Recover a printed footer sales qty and flag qty/value mismatches.

    Default ON. Does not copy a qty into a value column.
    """
    return True


def _pdf_last_pages_footer_ocr_text(
    file_bytes: Optional[bytes], *, max_pages: int = 2
) -> str:
    """OCR bottom bands of the last PDF pages (scanned chrome / TOTAL rows).

    Prefer embedded text when present so text-rich PDFs do not pay Tesseract.
    """
    if not file_bytes or not bytes(file_bytes[:5]).startswith(b"%PDF"):
        return ""
    try:
        import fitz
        from services.sales_statement_extractor import _ocr_image_footer_text

        doc = fitz.open(stream=file_bytes, filetype="pdf")
        n = int(getattr(doc, "page_count", 0) or 0)
        if n <= 0:
            doc.close()
            return ""
        start = max(0, n - max(1, int(max_pages or 1)))
        embedded_parts: List[str] = []
        embedded_chars = 0
        for i in range(start, n):
            et = doc[i].get_text("text") or ""
            embedded_parts.append(et)
            embedded_chars += len(re.sub(r"\s+", "", et))
        # Digitally generated trailing pages already carry TOTAL / money text.
        if embedded_chars >= 40:
            text = "\n".join(embedded_parts)
            doc.close()
            logger.info(
                "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK "
                "source=pdf_embedded_footer chars=%s pages=%s skip_ocr=1",
                embedded_chars,
                n - start,
            )
            return text
        parts: List[str] = []
        for i in range(start, n):
            pix = doc[i].get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
            png = pix.tobytes("png")
            band = _ocr_image_footer_text(png, top_ratio=0.70) or ""
            if band.strip():
                parts.append(band)
        doc.close()
        text = "\n".join(parts)
        if text.strip():
            logger.info(
                "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK "
                "source=pdf_footer_ocr chars=%s pages=%s",
                len(text),
                n - start,
            )
        return text
    except Exception:
        logger.info(
            "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK pdf_footer_ocr_failed"
        )
        return ""


def _usq_expand_decorated_header_parts(header_parts: List[str]) -> List[str]:
    """Peel <==OPENING==><==PRIMARY==> into two header cells for index math."""
    join_re = re.compile(r"(={2,}>)(<={2,})")
    out: List[str] = []
    for raw in header_parts or []:
        text = str(raw or "").replace("\n", " ").strip()
        if not text:
            continue
        pieces = [text]
        if "<==" in text or "==>" in text:
            pieces = []
            rest = text
            while True:
                match = join_re.search(rest)
                if not match:
                    if rest:
                        pieces.append(rest)
                    break
                pieces.append(rest[: match.end(1)])
                rest = rest[match.start(2) :]
        out.extend(pieces)
    return out

def _usq_header_sales_qty_index(header_parts: List[str]) -> Optional[int]:
    """Index of Issue/Sales qty among qty header cells (incl. Total Qty)."""
    qty_n = 0
    sales_idx: Optional[int] = None
    for raw in _usq_expand_decorated_header_parts(header_parts or []):
        text = str(raw or "").replace("\n", " ").strip()
        if not text:
            continue
        # <===SALE===> / <==CLOSING==> band chrome → plain tokens for matching.
        plain = re.sub(r"[<>]+", " ", text)
        plain = re.sub(r"={2,}", " ", plain)
        plain = re.sub(r"\s+", " ", plain).strip()
        if re.search(
            r"(?i)\b(?:product|item|name|packing|pack|code|hsn|mrp|rate)\b",
            plain,
        ) and not re.search(r"(?i)\b(?:qty|quantity|issue|sale|sales)\b", plain):
            continue
        # Footer word "Totals" is not a column; bare "Total" is Total Qty.
        if re.fullmatch(r"(?i)totals?", plain):
            continue
        is_qty = bool(
            re.search(
                r"(?i)\b(?:opening|op\.?\s*bal|receipt|purchase|primary|total|"
                r"issue|sale|sales|closing|near|dump|expiry|"
                r"qty|quantity|qnt)\b",
                plain,
            )
        )
        if not is_qty:
            continue
        if re.search(r"(?i)\bissue\b", plain):
            sales_idx = qty_n
        elif sales_idx is None and (
            re.search(
                r"(?i)\b(?:sales?\s*(?:qty|quantity|qnt)|sale\s*qty)\b",
                plain,
            )
            or re.fullmatch(r"(?i)(?:sales?|sale)", plain)
        ):
            sales_idx = qty_n
        qty_n += 1
    # Title chrome ("STOCK & SALES ANALYSIS") has one sales-ish word — ignore.
    # Real OPENING|PRIMARY|SALE|CLOSING (or Issue) bands carry ≥2 qty headers.
    if sales_idx is not None and sales_idx >= 0 and qty_n >= 2:
        return sales_idx
    return None


def extract_sales_qty_total_from_text(text: str) -> Dict[str, Any]:
    """Find printed TOTAL / GRAND TOTAL Issue/Sales Qty (never money).

    Layout-aware: uses Issue/Sales header index when present; else Op.Bal
    Receipt/Total/Issue/Closing(/Near) geometry. Never invents amounts.
    """
    out: Dict[str, Any] = {
        "sales_qty": None,
        "closing_qty": None,
        "source": None,
        "label": None,
        "method": None,
        "raw_amounts": [],
    }
    if not (text or "").strip():
        return out
    lines = [
        ln.strip()
        for ln in str(text).replace("\r", "\n").split("\n")
        if ln.strip()
    ]
    sale_idx: Optional[int] = None
    close_idx: Optional[int] = None
    for ln in lines:
        if not re.search(
            r"(?i)\b(?:product|item|op\.?\s*bal|opening|receipt|issue|"
            r"sale|sales|closing)\b",
            ln,
        ):
            continue
        parts = re.split(r"[\t|]+|\s{2,}", ln)
        if len(parts) < 3:
            parts = ln.split()
        # Expand <==OPENING==><==PRIMARY==> so SALE/CLOSING indices stay true.
        parts = _usq_expand_decorated_header_parts(parts)
        idx = _usq_header_sales_qty_index(parts)
        if idx is not None:
            sale_idx = idx
        # Closing among qty headers.
        qty_headers = [
            p
            for p in parts
            if re.search(
                r"(?i)\b(?:opening|op\.?\s*bal|receipt|purchase|total|"
                r"issue|sale|sales|closing|near|dump|expiry|qty)\b",
                str(p or ""),
            )
        ]
        for j, p in enumerate(qty_headers):
            if re.search(r"(?i)\bclosing\b", str(p or "")):
                close_idx = j
                break

    def _parse_qty_nums(raw_parts: List[str]) -> List[float]:
        nums: List[float] = []
        for tok in raw_parts:
            n = _guard_as_float(str(tok).replace(",", ""))
            if n is None:
                continue
            # Keep whole qty tokens; skip clear money (paise).
            if abs(n - round(n)) > 0.001:
                continue
            nums.append(float(n))
        return nums

    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    for order, ln in enumerate(lines):
        label_m = re.match(
            r"(?ix)^\s*(?:grand\s+totals?|g\.?\s*totals?|totals?)\b",
            ln,
        )
        if not label_m:
            continue
        label = label_m.group(0).strip()
        # Skip explicit VALUE / AMT money footers — those belong to value recovery.
        if re.search(r"(?i)\b(?:value|amt|amount|rs\.?|inr|prate)\b", ln):
            continue
        rest = re.sub(
            r"(?ix)^\s*(?:grand\s+totals?|g\.?\s*totals?|totals?)\b[\s:.\-]*",
            "",
            ln,
            count=1,
        )
        amounts = _parse_qty_nums(re.split(r"[\t|]+|\s+", rest))
        # Amounts often continue on following numeric-only lines.
        j = order + 1
        while j < len(lines) and len(amounts) < 12:
            nxt = lines[j]
            if re.match(
                r"(?ix)^\s*(?:grand\s+totals?|g\.?\s*totals?|totals?)\b",
                nxt,
            ):
                break
            if re.search(r"[A-Za-z]{3,}", nxt):
                break
            more = _parse_qty_nums(re.split(r"[\t|]+|\s+", nxt))
            if not more:
                break
            amounts.extend(more)
            j += 1
        if len(amounts) < 2:
            continue
        sales: Optional[float] = None
        closing: Optional[float] = None
        if sale_idx is not None and sale_idx < len(amounts):
            sales = amounts[sale_idx]
        if close_idx is not None and close_idx < len(amounts):
            closing = amounts[close_idx]
        n = len(amounts)
        # Prefer Op.Bal geometry when Op+Rec≈Total — OCR fragments
        # "Total Qty"/"Issue Qty" headers and shifts the sale index.
        op_rec_is_total = (
            n >= 5
            and abs((amounts[0] + amounts[1]) - amounts[2])
            <= max(1.0, 0.001 * max(abs(amounts[2]), 1.0))
        )
        if op_rec_is_total:
            sales = amounts[3]
            closing = amounts[4] if n > 4 else closing
        elif sales is None:
            if n >= 6:
                sales = amounts[3]
                closing = amounts[4] if closing is None else closing
            elif n == 5:
                sales = amounts[2]
                closing = amounts[3] if closing is None else closing
            elif n == 4:
                sales = amounts[2]
                closing = amounts[3] if closing is None else closing
            elif n == 3:
                sales = amounts[1]
                closing = amounts[2] if closing is None else closing
        if sales is None:
            continue
        # Never promote Total Qty (Op+Rec) or money into sales_qty.
        if (
            n >= 3
            and abs((amounts[0] + amounts[1]) - float(sales)) <= 0.51
            and abs(float(sales)) > 0.001
        ):
            continue
        if _guard_money_like(sales) and abs(sales - round(sales)) > 0.001:
            continue
        priority = 2 if re.search(r"(?i)grand", label) else 1
        candidates.append(
            (
                priority,
                order,
                {
                    "sales_qty": float(sales),
                    "closing_qty": float(closing) if closing is not None else None,
                    "label": label,
                    "raw_amounts": amounts,
                    "method": "labeled_total_qty_row",
                },
            )
        )
    if not candidates:
        return out
    candidates.sort(key=lambda c: (c[0], c[1]))
    best = candidates[-1][2]
    out.update(best)
    out["source"] = "universal_sales_qty_value_fallback"
    return out


def _repair_sales_qty_parked_in_receipt(item: Dict[str, Any]) -> bool:
    """Move Receipt→Sales when Op−Receipt≈Closing and Op+Receipt≠Closing.

    Shared layout-family repair (not pack-rate specific). Never invents digits.
    Never copies Total Qty: skip when receipts equals opening (Op parked in Rec).
    """
    if not isinstance(item, dict):
        return False
    sq = _guard_as_float(item.get("sales_qty"))
    if sq is not None and abs(sq) > 0.001:
        return False
    receipt = _item_receipt_qty(item)
    if receipt is None or abs(receipt) < 0.001:
        return False
    if not _guard_whole_qty(receipt):
        return False
    opening = _guard_as_float(item.get("opening_qty"))
    closing = _guard_as_float(item.get("closing_qty"))
    if opening is None or closing is None:
        return False
    # Op parked in Receipt (opening blank, receipt≈closing): not sales.
    if abs(float(opening)) < 0.001 and abs(receipt - float(closing)) <= 0.51:
        return False
    as_sales_err = abs(float(opening) - receipt - float(closing))
    as_receipt_err = abs(float(opening) + receipt - float(closing))
    if as_sales_err > 0.51 or as_receipt_err <= 0.51:
        return False
    printed_sales = item.get("sales_qty")
    printed_receipts = item.get("receipts_qty")
    printed_purchase = item.get("purchase_qty") if "purchase_qty" in item else None
    from services.stock_row_classifier import record_candidate

    record_candidate(
        item,
        {"sales_qty": float(receipt)},
        "sales_qty_parked_in_receipt",
        "opening_minus_receipt_matches_closing",
    )
    item["sales_qty"] = printed_sales
    item["receipts_qty"] = printed_receipts
    if "purchase_qty" in item:
        item["purchase_qty"] = printed_purchase
    extra = item.setdefault("extra", {})
    if isinstance(extra, dict):
        fs = extra.get("field_source")
        if isinstance(fs, dict) and fs.get("sales_qty") == "derived":
            fs["sales_qty"] = "missing"
    logger.info(
        "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK action=receipt_to_sales_candidate "
        "product=%s candidate=%s",
        str(item.get("product_name") or "")[:60],
        receipt,
    )
    return False


def _usq_missing_qty(val: Any) -> bool:
    num = _guard_as_float(val)
    return num is None or abs(num) < 0.001


def _validate_sales_qty_value_against_footer(
    result: Dict[str, Any],
    *,
    printed_sales_qty: Optional[float] = None,
    printed_sales_value: Optional[float] = None,
) -> Dict[str, Any]:
    """Compare line/totals sales against printed footer; flag mismatches."""
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    line_qty = 0.0
    line_val = 0.0
    money_rows = 0
    for it in items:
        sq = _guard_as_float(it.get("sales_qty"))
        sv = _guard_as_float(it.get("sales_value"))
        if sq is not None:
            line_qty += sq
        if sv is not None and _guard_money_like(sv):
            line_val += sv
            money_rows += 1
    totals_qty = _guard_as_float(totals.get("sales_qty"))
    if totals_qty is None:
        totals_qty = _guard_as_float(extra.get("sales_qty"))
    totals_val = _guard_as_float(totals.get("sales_value"))
    # Prefer printed TOTAL VALUE / mirrored UI sum when product rows are qty-only.
    ui_line_sv = _guard_as_float(extra.get("line_sales_value_sum"))
    if ui_line_sv is None and totals_val is not None and _guard_money_like(totals_val):
        ui_line_sv = totals_val
    report: Dict[str, Any] = {
        "line_sales_qty_sum": round(line_qty, 2),
        "line_sales_value_sum": (
            round(line_val, 2)
            if money_rows
            else (round(ui_line_sv, 2) if ui_line_sv is not None else None)
        ),
        "totals_sales_qty": totals_qty,
        "totals_sales_value": totals_val,
        "printed_sales_qty": printed_sales_qty,
        "printed_sales_value": printed_sales_value,
        "sales_qty_mismatch": False,
        "sales_value_mismatch": False,
        "unresolved": False,
    }
    if printed_sales_qty is not None:
        cmp_qty = totals_qty if totals_qty is not None else line_qty
        if abs(float(cmp_qty) - float(printed_sales_qty)) > 0.51:
            report["sales_qty_mismatch"] = True
    if printed_sales_value is not None and _guard_money_like(printed_sales_value):
        cmp_val = totals_val
        if cmp_val is None and money_rows:
            cmp_val = line_val
        if cmp_val is None or abs(float(cmp_val) - float(printed_sales_value)) > 0.51:
            report["sales_value_mismatch"] = True
    report["unresolved"] = bool(
        report["sales_qty_mismatch"] or report["sales_value_mismatch"]
    )
    return report


def apply_universal_sales_qty_value_fallback(
    result: Dict[str, Any],
    *,
    file_bytes: Optional[bytes] = None,
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Reusable multi-condition Sales Qty / Sales Value recovery for all formats.

    Priority: primary extract → qty↔value / receipt-shift repair → footer qty
    recovery → (caller) footer value recovery. Never invents money from qty.
    Records recovery method and flags unresolved footer mismatches.
    """
    if not _universal_sales_qty_value_fallback_enabled():
        return result
    if not isinstance(result, dict):
        return result
    if result.get("multi_statement") and isinstance(result.get("statements"), list):
        result["statements"] = [
            apply_universal_sales_qty_value_fallback(
                stmt, file_bytes=file_bytes, text=text
            )
            if isinstance(stmt, dict)
            else stmt
            for stmt in result["statements"]
        ]
        return result

    # 1) Layout-aware line repairs (printed digits only).
    apply_universal_sales_qty_value_guard(result)
    receipt_fixed = 0
    for item in result.get("line_items") or []:
        if isinstance(item, dict) and _repair_sales_qty_parked_in_receipt(item):
            receipt_fixed += 1

    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        totals = {}
        result["totals"] = totals
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra

    # SwilERP double-Retrn: Issue Qty already mapped from the TOTAL row.
    # Generic footer digit scrape often parks Opening/Surplus as sales_qty.
    _method_u = str(extra.get("extraction_method") or "")
    _layout_u = str(extra.get("layout") or "")
    if (
        _method_u in {"swilerp_retrn_sales_stock", "swil_opbal_lastpurc_pdf"}
        or _layout_u == "swilerp_retrn_sales_stock"
        or str(extra.get("total_row_format") or "").startswith("swilerp_retrn")
        or _is_company_detail_op_closing_result(result)
    ):
        logger.info(
            "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK status=skipped "
            "reason=%s receipt_fixed=%s",
            _method_u or "swilerp_retrn_sales_stock",
            receipt_fixed,
        )
        return result

    log_base: Dict[str, Any] = {
        "status": "not_needed",
        "recovery_methods": [],
        "original_sales_qty": totals.get("sales_qty"),
        "original_sales_value": totals.get("sales_value"),
        "recovered_sales_qty": None,
        "recovered_sales_value": None,
        "receipt_rows_fixed": receipt_fixed,
        "validation": None,
    }
    if receipt_fixed:
        log_base["recovery_methods"].append("sales_qty_parked_in_receipt")
        log_base["status"] = "repaired_lines"

    # 2) Footer Sales Qty recovery when totals/lines miss Issue/Sales qty.
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    line_qty_sum = 0.0
    for it in items:
        sq = _guard_as_float(it.get("sales_qty"))
        if sq is not None:
            line_qty_sum += sq
    totals_qty = _guard_as_float(totals.get("sales_qty"))
    if totals_qty is None:
        totals_qty = _guard_as_float(extra.get("sales_qty"))
    need_qty = (
        _usq_missing_qty(totals_qty)
        or (
            line_qty_sum <= 0.001
            and len(items) >= 3
            and any(
                not _usq_missing_qty(it.get("opening_qty"))
                or not _usq_missing_qty(it.get("closing_qty"))
                or _item_receipt_qty(it) > 0
                for it in items
            )
        )
        or (
            totals_qty is not None
            and line_qty_sum > 0
            and abs(float(totals_qty) - line_qty_sum) > 0.51
        )
    )

    printed_qty_hit: Dict[str, Any] = {}
    blob = str(text or "").strip()
    if not blob:
        blob = _pdf_text_from_bytes(file_bytes, max_pages=20)
    if not blob:
        for key in ("ocr_text", "page_text", "footer_text", "content_text"):
            val = extra.get(key)
            if isinstance(val, str) and val.strip():
                blob = val
                break
    if not blob.strip() and file_bytes:
        if bytes(file_bytes[:5]).startswith(b"%PDF"):
            blob = _pdf_last_pages_footer_ocr_text(file_bytes)
        else:
            blob = _image_footer_ocr_text(file_bytes)

    if need_qty and blob.strip():
        printed_qty_hit = extract_sales_qty_total_from_text(blob)
        recovered_sq = _guard_as_float(printed_qty_hit.get("sales_qty"))
        if recovered_sq is not None and abs(recovered_sq) > 0.001:
            # Do not overwrite a healthy line-sum that already matches.
            if (
                _usq_missing_qty(totals_qty)
                or abs(float(totals_qty or 0) - float(recovered_sq)) > 0.51
            ):
                totals["sales_qty"] = float(recovered_sq)
                extra["sales_qty"] = float(recovered_sq)
                extra["sales_qty_source"] = "universal_sales_qty_value_fallback"
                if printed_qty_hit.get("closing_qty") is not None and _usq_missing_qty(
                    totals.get("closing_qty")
                ):
                    totals["closing_qty"] = float(printed_qty_hit["closing_qty"])
                    extra.setdefault(
                        "closing_qty", float(printed_qty_hit["closing_qty"])
                    )
                log_base["recovered_sales_qty"] = float(recovered_sq)
                log_base["recovery_methods"].append(
                    str(printed_qty_hit.get("method") or "footer_sales_qty")
                )
                log_base["status"] = "recovered_sales_qty"
                log_base["label"] = printed_qty_hit.get("label")

    # 3) Independent validation vs printed footers (flag, do not invent).
    printed_sq = _guard_as_float(
        (printed_qty_hit or {}).get("sales_qty")
    )
    if printed_sq is None:
        printed_sq = _guard_as_float(extra.get("printed_sales_qty"))
    printed_sv = None
    for key in (
        "printed_sales_value",
        "printed_amount_total_sales_value",
        "footer_sales_value",
        "has_printed_sales_value",
    ):
        if key == "has_printed_sales_value":
            continue
        printed_sv = _guard_as_float(extra.get(key))
        if printed_sv is not None:
            break
    stvr = extra.get("sales_total_value_recovery")
    if isinstance(stvr, dict) and printed_sv is None:
        printed_sv = _guard_as_float(stvr.get("recovered_sales_value"))
    validation = _validate_sales_qty_value_against_footer(
        result,
        printed_sales_qty=printed_sq,
        printed_sales_value=printed_sv if _guard_money_like(printed_sv or 0) else None,
    )
    log_base["validation"] = validation
    if validation.get("unresolved"):
        log_base["status"] = "unresolved_mismatch"
        extra["sales_qty_value_mismatch"] = True
        flags = list(extra.get("flags") or [])
        if "SALES_QTY_VALUE_FOOTER_MISMATCH" not in flags:
            flags.append("SALES_QTY_VALUE_FOOTER_MISMATCH")
        extra["flags"] = flags
        logger.warning(
            "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK status=unresolved_mismatch "
            "qty_mismatch=%s value_mismatch=%s printed_qty=%s totals_qty=%s "
            "line_qty=%s",
            validation.get("sales_qty_mismatch"),
            validation.get("sales_value_mismatch"),
            validation.get("printed_sales_qty"),
            validation.get("totals_sales_qty"),
            validation.get("line_sales_qty_sum"),
        )
    elif log_base["status"] == "not_needed" and (
        receipt_fixed or log_base.get("recovered_sales_qty") is not None
    ):
        log_base["status"] = "ok"

    extra["universal_sales_qty_value_fallback"] = log_base
    logger.info(
        "STOCK_UNIVERSAL_SALES_QTY_VALUE_FALLBACK status=%s methods=%s "
        "receipt_fixed=%s recovered_qty=%s validation_unresolved=%s",
        log_base.get("status"),
        ",".join(log_base.get("recovery_methods") or []) or "-",
        receipt_fixed,
        log_base.get("recovered_sales_qty"),
        bool((validation or {}).get("unresolved")),
    )
    return result


def _apply_opening_received_issued_header_summary(
    result: Dict[str, Any], peek: str
) -> bool:
    """Peel Opening Value / Purchase / Sales Value On prate / Closing Value.

    Layout-family fix for Opening|Received|Issued|Closing grids (and the same
    columns in Excel). Never invents amounts; only copies printed labels.
    """
    if not _opening_received_issued_header_summary_enabled():
        return False
    if not isinstance(result, dict):
        return False
    blob = str(peek or "")
    # OPENING/PURCHASE/LMS/NEAREXP StockHDZ pages are qty + footer money only —
    # do not treat them as Opening Value / Received labeled money summaries.
    if _is_stacked_lms_nearexp_layout(blob):
        return False
    if not blob.strip() or not _OPENING_RECEIVED_ISSUED_HEADER_RE.search(blob):
        return False
    from services.stock_header_resolver import parse_number

    found: Dict[str, float] = {}
    for match in _OPENING_RECEIVED_ISSUED_PAIR_RE.finditer(blob):
        label = re.sub(r"\s+", " ", match.group("label")).strip().lower()
        amount = parse_number(match.group("amount"))
        if amount is None:
            continue
        if label == "opening value":
            found["opening_value"] = float(amount)
        elif label == "closing value":
            found["closing_value"] = float(amount)
        elif label == "sales value on prate":
            found["sales_value"] = float(amount)
        elif label in {"purchase", "purchase value"}:
            found["receipts_value"] = float(amount)
            found["purchase_value"] = float(amount)
        elif label in {"sale", "sales"}:
            # Cost/issue band — keep only when Sales Value On prate is absent.
            found.setdefault("sales_issue_value", float(amount))
    if not found:
        return False
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        totals = {}
        result["totals"] = totals
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra
    changed = False
    if found.get("opening_value") is not None:
        totals["opening_value"] = found["opening_value"]
        extra["opening_value"] = found["opening_value"]
        changed = True
    if found.get("closing_value") is not None:
        totals["closing_value"] = found["closing_value"]
        changed = True
    if found.get("sales_value") is not None:
        totals["sales_value"] = found["sales_value"]
        changed = True
    elif found.get("sales_issue_value") is not None and totals.get(
        "sales_value"
    ) in (None, ""):
        totals["sales_value"] = found["sales_issue_value"]
        changed = True
    for key in ("receipts_value", "purchase_value", "sales_issue_value"):
        if found.get(key) is not None:
            extra[key] = found[key]
            if key == "receipts_value":
                totals["receipts_value"] = found[key]
            changed = True
    if changed:
        extra["layout"] = extra.get("layout") or "opening_received_issued_closing"
        extra["psr_column_layout"] = (
            extra.get("psr_column_layout") or "opening_received_issued_closing"
        )
        if not extra.get("total_row_source"):
            extra["total_row_source"] = "opening_received_issued_header"
        logger.info(
            "STOCK_PDF_OPENING_RECEIVED_ISSUED_SUMMARY "
            "opening_value=%s receipts_value=%s sales_value=%s closing_value=%s",
            found.get("opening_value"),
            found.get("receipts_value"),
            totals.get("sales_value"),
            found.get("closing_value"),
        )
    return changed


def _drop_consecutive_duplicate_zero_rows(
    items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Drop consecutive identical all-zero SKU rows (printed pack/name twins)."""
    if not items:
        return items
    out: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not out:
            out.append(item)
            continue
        prev = out[-1]
        name_a = _norm_name(item.get("product_name"))
        name_b = _norm_name(prev.get("product_name"))
        pack_a = _norm_name(item.get("packing"))
        pack_b = _norm_name(prev.get("packing"))
        qty_keys = (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
        )

        def _zeroish(row: Dict[str, Any]) -> bool:
            vals = [row.get(k) for k in qty_keys]
            if any(v not in (None, "", 0, 0.0) for v in vals):
                return False
            return True

        same = name_a and name_a == name_b and pack_a == pack_b
        if same and _zeroish(item) and _zeroish(prev):
            logger.info(
                "STOCK_PDF_OPENING_RECEIVED_ISSUED_DEDUP name=%s pack=%s",
                item.get("product_name"),
                item.get("packing"),
            )
            continue
        out.append(item)
    return out


def _apply_op_qty_pur_sale_bal_meta(result: Dict[str, Any], peek: str) -> bool:
    """Fingerprint Op.Qty|Pur.Qty|Sale.Qty|Bal and fill title/company/stockist."""
    if not _op_qty_pur_sale_bal_meta_enabled() or not isinstance(result, dict):
        return False
    blob = str(peek or "")
    if not blob.strip():
        return False
    try:
        from services.stock_direct_vision import _has_op_qty_pur_sale_bal_headers
    except Exception:
        return False
    if not _has_op_qty_pur_sale_bal_headers(blob):
        return False

    changed = False
    extra = result.setdefault("totals", {}).setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        result.setdefault("totals", {})["extra"] = extra
    if extra.get("layout") != "op_qty_pur_sale_bal":
        extra["layout"] = "op_qty_pur_sale_bal"
        changed = True
    extra["psr_column_layout"] = "op_qty_pur_sale_bal"
    extra["schema"] = "op_qty_pur_sale_bal"
    extra["qty_only"] = True

    if re.search(r"Mfac\s+SAS\s+Summary", blob, re.I):
        result["report_title"] = "Mfac SAS Summary Report"
        changed = True
    elif re.search(r"Stock\s+and\s+Sale\s+Report", blob, re.I) and not str(
        result.get("report_title") or ""
    ).strip():
        result["report_title"] = "Stock and Sale Report"
        changed = True

    # Drop column-header chrome parked as stockist_name.
    if _stockist_looks_like_qty_headers(result.get("stockist_name")):
        result["stockist_name"] = None
        changed = True

    seller = re.search(
        r"Seller\s*:\s*([A-Za-z][A-Za-z0-9 .&'/-]*?)"
        r"(?=\s+OLD\s+NO|\s+NEW\s+NO|\s+\d{2,}|\s*,|\n|$)",
        blob,
        re.I,
    )
    if seller and seller.group(1).strip():
        stockist = re.sub(r"\s+", " ", seller.group(1)).strip(" -")
        if stockist:
            result["stockist_name"] = stockist
            changed = True
    elif re.search(
        r"Mfac\s+SAS\s+Summary", str(result.get("stockist_name") or ""), re.I
    ):
        result["stockist_name"] = None
        changed = True
    elif not str(result.get("stockist_name") or "").strip():
        # Letterhead above Stock and Sale Report (address may sit between).
        for line in blob.splitlines():
            stripped = re.sub(r"\s+", " ", line.strip())
            if not stripped or _LETTERHEAD_TABLE_RE.match(stripped):
                continue
            if _LETTERHEAD_TITLE_RE.search(stripped):
                continue
            if _LETTERHEAD_ADDRESS_RE.search(stripped):
                continue
            if re.search(r"\d{2,}", stripped) and not _letterhead_digits_are_fy_only(
                stripped
            ):
                continue
            if not re.search(
                r"(?i)\b(?:distribut|agenc(?:y|ies)|medico|stores|pharma)\b",
                stripped,
            ):
                continue
            stockist = _LETTERHEAD_FY_RE.sub("", stripped).strip(" -")
            stockist = re.sub(r"\s+", " ", stockist).strip()
            if stockist and not _stockist_looks_like_qty_headers(stockist):
                result["stockist_name"] = stockist
                changed = True
                break

    mfr = re.search(
        r"Manufacturer\s*(?:Name\s*)?:\s*"
        r"([A-Za-z][A-Za-z0-9 .&'/-]*?)"
        r"(?=\s+\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\s{2,}|\n|$)",
        blob,
        re.I,
    )
    if mfr and mfr.group(1).strip():
        company = re.sub(r"\s+", " ", mfr.group(1)).strip(" -")
        stockist_now = str(result.get("stockist_name") or "").strip()
        if company and (
            not stockist_now or company.upper() != stockist_now.upper()
        ):
            result["company_name"] = company
            changed = True
    elif re.search(
        r"Mfac\s+SAS\s+Summary", str(result.get("company_name") or ""), re.I
    ):
        result["company_name"] = None
        changed = True
    elif not str(result.get("company_name") or "").strip():
        m_zeal = re.search(
            r"\b(HIMALAYA\s*\([^)]{2,40}\))(?:\s*\[[^\]]+\])?",
            blob,
            re.I,
        )
        if m_zeal:
            company = re.sub(r"\s+", " ", m_zeal.group(1)).strip()
            stockist_now = str(result.get("stockist_name") or "").strip()
            if company and (
                not stockist_now or company.upper() != stockist_now.upper()
            ):
                result["company_name"] = company
                changed = True

    # From Date 01-10-26 to 31-10-26 (qty-grid letterhead).
    if not str(result.get("period_from") or "").strip():
        from_date = re.search(
            r"From\s+Date\s+(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s+"
            r"to\s+(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})",
            blob,
            re.I,
        )
        if from_date:
            def _iso_from_date(day: str, month: str, year: str) -> str:
                yr = year if len(year) == 4 else ("20" + year)
                return f"{yr}-{int(month):02d}-{int(day):02d}"

            result["period_from"] = _iso_from_date(
                from_date.group(1), from_date.group(2), from_date.group(3)
            )
            result["period_to"] = _iso_from_date(
                from_date.group(4), from_date.group(5), from_date.group(6)
            )
            changed = True

    # Printed "Report Date :02-11-26 17:14:12" — metadata only, never a line item.
    if not str(extra.get("report_date") or "").strip():
        report_date = re.search(
            r"Report\s*Date\s*:?\s*"
            r"(\d{1,2}[-./]\d{1,2}[-./]\d{2,4}"
            r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            blob,
            re.I,
        )
        if report_date:
            extra["report_date"] = re.sub(
                r"\s+", " ", report_date.group(1)
            ).strip()
            changed = True

    # Manufacturer totals band under headers: Op / Pur / Sale / Bal money.
    # e.g. "Manufacturer : HIMALAYA - ZANDRA 3,89,850.04 2,46,223.81 …"
    band = re.search(
        r"Manufacturer\s*(?:Name\s*)?:[^\n]*?"
        r"(\d{1,3}(?:,\d{2,3})+\.\d{2})\s+"
        r"(\d{1,3}(?:,\d{2,3})+\.\d{2})\s+"
        r"(\d{1,3}(?:,\d{2,3})+\.\d{2})\s+"
        r"(\d{1,3}(?:,\d{2,3})+\.\d{2})",
        blob,
        re.I,
    )
    if band:
        def _inr(raw: str) -> float:
            return float(str(raw).replace(",", ""))

        opening_v = _inr(band.group(1))
        purchase_v = _inr(band.group(2))
        sales_v = _inr(band.group(3))
        closing_v = _inr(band.group(4))
        totals = result.setdefault("totals", {})
        if not isinstance(totals, dict):
            totals = {}
            result["totals"] = totals
        if totals.get("sales_value") in (None, "", 0, 0.0):
            totals["sales_value"] = sales_v
            changed = True
        if totals.get("closing_value") in (None, "", 0, 0.0):
            totals["closing_value"] = closing_v
            changed = True
        if extra.get("opening_value") in (None, "", 0, 0.0):
            extra["opening_value"] = opening_v
            changed = True
        if extra.get("purchase_value") in (None, "", 0, 0.0):
            extra["purchase_value"] = purchase_v
            changed = True
        extra["manufacturer_band_totals"] = True
        extra["total_row_source"] = "op_qty_pur_sale_bal_manufacturer_band"
        logger.info(
            "STOCK_PDF_WORDS_OP_QTY_PUR_SALE_BAL_BAND_TOTALS "
            "opening_value=%s purchase_value=%s sales_value=%s closing_value=%s",
            opening_v,
            purchase_v,
            sales_v,
            closing_v,
        )

    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        item_extra = item.setdefault("extra", {})
        if not isinstance(item_extra, dict):
            item_extra = {}
            item["extra"] = item_extra
        item_extra["layout"] = "op_qty_pur_sale_bal"
        item_extra["psr_column_layout"] = "op_qty_pur_sale_bal"
        item_extra["schema"] = "op_qty_pur_sale_bal"

    if changed:
        logger.info(
            "STOCK_PDF_WORDS_OP_QTY_PUR_SALE_BAL_META "
            "title=%r company=%r stockist=%r items=%s",
            result.get("report_title"),
            result.get("company_name"),
            result.get("stockist_name"),
            len(result.get("line_items") or []),
        )
    return changed


_LETTERHEAD_TITLE_RE = re.compile(
    r"(?i)stock\s+and\s+sales|stock\s+and\s+sale\s+report|stock\s*&\s*sales|"
    r"sale\s+and\s+stock|stock\s+statement|stock\s+report|page\s*no\b|for\s+the\s+period|"
    r"report\s*date\b|\bstatement\s+from\b"
)
_LETTERHEAD_TABLE_RE = re.compile(
    r"(?i)^(?:sl\.?\s*no|sno|product(?:\s+name)?|item(?:\s+name)?|"
    r"particulars?|opening|op\.?\s*stock|op\.?\s*qty|pack(?:ing)?)\b"
)
_LETTERHEAD_FY_RE = re.compile(
    r"\(\s*\d{4}\s*[-–/]\s*\d{2,4}\s*\)"
)
_LETTERHEAD_ADDRESS_RE = re.compile(
    r"(?i)\bgstin\b|\bgst\s*:|\bpin(?:code)?\b|\bdist(?:rict)?\b|"
    r"\broad\b|\boad\b|\bstreet\b|\bnagar\b|\bplot\b|\bat/?po\b|"
    r"\bshop(?:p)?ing\b|\bcomplex\b|\bmarket\b|\bbaza?a?r\b|"
    r"\b\d{6}\b|\bphone\b|\bmobile\b|\be-?mail\b|\bstate\b|"
    r"\bkarnataka\b|\barnataka\b|\bmaharashtra\b|\btamil\s*nadu\b|"
    r"\bandhra\b|\btelangana\b|\bgujarat\b|\bdelhi\b|\bfssai\b|"
    r"\bbihar\b|\bbhagalpur\b"
)
_LETTERHEAD_DISTRIBUTOR_RE = re.compile(
    r"(?i)\b(?:agenc(?:y|ies)|distribut|medico|stores|"
    r"private\s+limited|pvt\.?\s*ltd)\b"
)


def _looks_like_division_banner(line: str) -> bool:
    s = str(line or "").strip()
    if not s or len(s) > 60:
        return False
    if _LETTERHEAD_TITLE_RE.search(s) or _LETTERHEAD_TABLE_RE.search(s):
        return False
    if _LETTERHEAD_ADDRESS_RE.search(s) or _LETTERHEAD_DISTRIBUTOR_RE.search(s):
        return False
    if re.search(r"\d{2,}", s):
        return False
    words = re.findall(r"[A-Za-z]{2,}", s)
    return 1 <= len(words) <= 6


def _apply_pdf_words_letterhead_meta(result: Dict[str, Any], peek: str) -> bool:
    """Fill company from the printed division banner; address from GSTIN/city lines.

    Does not invent Puttur/GSTIN when those tokens are not on the page.
    """
    if not _pdf_words_letterhead_meta_enabled() or not isinstance(result, dict):
        return False
    lines = [ln.strip() for ln in str(peek or "").splitlines() if ln.strip()]
    if not lines:
        return False
    table_i = next(
        (i for i, ln in enumerate(lines) if _LETTERHEAD_TABLE_RE.match(ln)),
        min(12, len(lines)),
    )
    header_lines = lines[:table_i]
    changed = False
    stockist = str(result.get("stockist_name") or "").strip()
    company = str(result.get("company_name") or "").strip()
    if company and stockist and company.upper() == stockist.upper():
        result["company_name"] = None
        company = ""
        changed = True
    if not company:
        # Manufacturer Name : HIMALAYA / Division Name:-HIMALAYA(ZEAL)
        for ln in header_lines:
            m_div = re.search(
                r"Division\s*Name\s*[:-]+\s*(.+)$", ln, re.I
            )
            m_mfr = re.search(
                r"Manufacturer\s*Name\s*:\s*(.+?)(?:\s+Division\b|$)", ln, re.I
            )
            picked = None
            if m_div and m_div.group(1).strip():
                picked = re.sub(r"\s+", " ", m_div.group(1)).strip(" -")
            elif m_mfr and m_mfr.group(1).strip():
                picked = re.sub(r"\s+", " ", m_mfr.group(1)).strip(" -")
            if picked and (
                not stockist or picked.upper() != stockist.upper()
            ):
                result["company_name"] = picked
                logger.info(
                    "STOCK_PDF_WORDS_LETTERHEAD_META manufacturer_company=%r",
                    result["company_name"],
                )
                changed = True
                company = picked
                break
    if not company:
        # Stock Report from … (HIMALAYA(ZANDRA)) — paren division, not stockist.
        for ln in header_lines:
            m_co = re.search(r"Stock\s+Report.*?\((.+)\)\s*$", ln, re.I)
            if not m_co:
                continue
            company_from_report = re.sub(r"\s+", " ", m_co.group(1)).strip(" -")
            if company_from_report and (
                not stockist or company_from_report.upper() != stockist.upper()
            ):
                result["company_name"] = company_from_report
                logger.info(
                    "STOCK_PDF_WORDS_LETTERHEAD_META stock_report_company=%r",
                    result["company_name"],
                )
                changed = True
                company = company_from_report
                break
    if not company:
        # "ZANDRA - Statement from 01/10/2026 to 31/10/2026" — company + title banner.
        for ln in header_lines:
            m_st = re.match(
                r"(?i)^\s*([A-Za-z0-9 &.,'()\-]{2,50}?)\s*[-–—]\s*"
                r"((?:(?:Stock|Sale|Sales)\s*(?:&|and)?\s*)?(?:Statement|Report|Analysis))\b"
                r"(?:\s+from\s+\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s+to\s+\d{1,2}[./-]\d{1,2}[./-]\d{2,4})?",
                ln,
            )
            if not m_st:
                continue
            picked = re.sub(r"\s+", " ", m_st.group(1)).strip(" -–—")
            if picked and (not stockist or picked.upper() != stockist.upper()):
                result["company_name"] = picked
                if not str(result.get("report_title") or "").strip():
                    result["report_title"] = f"{picked} - {' '.join(m_st.group(2).split())}"
                logger.info(
                    "STOCK_PDF_WORDS_LETTERHEAD_META statement_banner company=%r title=%r",
                    result["company_name"],
                    result.get("report_title"),
                )
                changed = True
                company = picked
                break
    if not company:
        # "For HIMALAYA" / "For HIMALAYA ZEAL" under STOCK REPORT.
        for ln in header_lines:
            m_for = re.match(
                r"(?i)^For\s+(HIMALAYA(?:\s+[A-Za-z0-9()/\-]+)*)\s*$",
                ln.strip(),
            )
            if not m_for:
                continue
            picked = re.sub(r"\s+", " ", m_for.group(1)).strip(" -")
            if picked and (not stockist or picked.upper() != stockist.upper()):
                result["company_name"] = picked
                logger.info(
                    "STOCK_PDF_WORDS_LETTERHEAD_META for_company=%r",
                    result["company_name"],
                )
                changed = True
                company = picked
                break
    if not company:
        for ln in header_lines:
            if stockist and ln.upper() == stockist.upper():
                continue
            if _LETTERHEAD_TITLE_RE.search(ln):
                continue
            if _LETTERHEAD_ADDRESS_RE.search(ln):
                continue
            if _looks_like_division_banner(ln):
                result["company_name"] = re.sub(r"\s+", " ", ln)
                logger.info(
                    "STOCK_PDF_WORDS_LETTERHEAD_META company=%r",
                    result["company_name"],
                )
                changed = True
                break
    address = str(result.get("stockist_address") or "").strip()
    if address and _LETTERHEAD_TITLE_RE.search(address):
        result["stockist_address"] = None
        address = ""
        changed = True
    if not address:
        company_now = str(result.get("company_name") or "").strip()
        parts: List[str] = []
        for ln in header_lines:
            if stockist and ln.upper() == stockist.upper():
                continue
            if company_now and ln.upper() == company_now.upper():
                continue
            if re.match(r"(?i)^For\s+HIMALAYA\b", ln):
                continue
            if _LETTERHEAD_TITLE_RE.search(ln):
                continue
            if _LETTERHEAD_ADDRESS_RE.search(ln):
                parts.append(ln)
            elif (
                re.search(r"[A-Za-z]{3,}", ln)
                and not re.search(
                    r"(?i)\b(?:stock\s+report|particular|packing|op\.?\s*qnt)\b",
                    ln,
                )
                and not re.match(
                    r"(?i)^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s+To\b",
                    ln,
                )
                and (not stockist or ln.upper() != stockist.upper())
            ):
                # Multi-line street/city under the firm name (ADITYA PLACE…).
                parts.append(ln)
        if parts:
            result["stockist_address"] = " ".join(parts)
            logger.info(
                "STOCK_PDF_WORDS_LETTERHEAD_META address=%r",
                result["stockist_address"],
            )
            changed = True
    return changed


def _ssa_geometry_pages_from_pdf_bytes(file_bytes: bytes) -> List[Dict[str, Any]]:
    import io

    import pdfplumber

    pages: List[Dict[str, Any]] = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for page_index, page in enumerate(pdf.pages):
            words = page.extract_words(x_tolerance=1, y_tolerance=3) or []
            tuples = [
                (w["x0"], w["top"], w["x1"], w["bottom"], w["text"])
                for w in words
                if isinstance(w, dict) and w.get("text")
            ]
            pages.append({"words": tuples, "page_index": page_index})
    return pages


def _maybe_upgrade_ssa_purchase_qty_grid_geometry(
    result: Dict[str, Any],
    peek: str,
    file_bytes: bytes,
    filename: str,
) -> None:
    """Prefer word-geometry SSA rows when the Busy qty-only grid drops lines."""
    try:
        from services.sales_statement_extractor import (
            _parse_stock_sales_analysis_words,
            _text_looks_like_ssa_purchase_qty_grid,
        )
    except Exception:
        return
    if not _text_looks_like_ssa_purchase_qty_grid(peek):
        return
    try:
        geo = _parse_stock_sales_analysis_words(
            _ssa_geometry_pages_from_pdf_bytes(file_bytes), filename
        )
    except Exception:
        return
    if not geo or not geo.get("line_items"):
        return
    native_n = len(result.get("line_items") or [])
    geo_n = len(geo.get("line_items") or [])
    if geo_n <= native_n:
        return
    result["line_items"] = list(geo["line_items"])
    extra = result.setdefault("totals", {}).setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        result["totals"]["extra"] = extra
    extra["extraction_method"] = "stock_sales_analysis_geometry"
    extra["layout"] = "stock_sales_analysis"
    extra["ssa_geometry_upgrade"] = f"native={native_n} geometry={geo_n}"
    logger.info(
        "STOCK_PDF_WORDS_SSA_GEOMETRY_UPGRADE file=%s native=%s geometry=%s",
        filename,
        native_n,
        geo_n,
    )



def _fitz_pdf_text_all_pages(file_bytes: bytes) -> str:
    """Full-document plain text via PyMuPDF (avoids empty pdfplumber peeks)."""
    try:
        import fitz

        doc = fitz.open(stream=file_bytes, filetype="pdf")
        try:
            return "\n".join((page.get_text("text") or "") for page in doc)
        finally:
            doc.close()
    except Exception:
        return ""


def _pdf_built_has_sl_iss_split(built: Optional[Dict[str, Any]]) -> bool:
    """True when header words split SL/Iss into SL + /Iss (Op.Stk family)."""
    if not isinstance(built, dict):
        return False
    from services.stock_header_resolver import normalize_header

    cells = built.get("header_cells") or []
    for i in range(len(cells) - 1):
        left = cells[i] if isinstance(cells[i], dict) else {}
        right = cells[i + 1] if isinstance(cells[i + 1], dict) else {}
        left_n = normalize_header(left.get("text") or left.get("header_text"))
        right_raw = str(right.get("text") or right.get("header_text") or "").strip()
        if left_n in {"sl", "sale", "sales"} and re.fullmatch(
            r"(?i)/?\s*iss(?:ue|ued|ues)?s?", right_raw
        ):
            return True
    return False




def parse_pdf_free_column_statement(
    file_bytes: bytes, filename: str
) -> Optional[Dict[str, Any]]:
    """Text PDF whose words print Purchase Free and Sales Free as their own columns."""
    import io

    from services.sales_statement_extractor import empty_result
    from services.stock_native_tables import (
        from_fitz_pdf_bytes,
        from_pdf_words,
        pdf_built_has_clone_pages,
        pdf_built_has_mashed_headers,
        pdf_built_has_nul_digits,
        pdf_built_table_empty,
    )

    built: Optional[Dict[str, Any]] = None
    peek = ""
    pdf = None
    parsed: Optional[Dict[str, Any]] = None
    page_results: List[Dict[str, Any]] = []
    # Stacked OPENING/PURCHASE/LMS/SALES/CLOSING(/NEAREXP): use fitz text before
    # word banding. pdfplumber peeks are often empty; from_fitz_pdf_bytes can stall.
    fitz_peek = _fitz_pdf_text_all_pages(file_bytes)
    if fitz_peek and _is_stacked_lms_nearexp_layout(fitz_peek):
        stacked_early = items_from_stacked_lms_nearexp_text(fitz_peek)
        if stacked_early and stacked_early.get("line_items"):
            parsed = stacked_early
            peek = fitz_peek
            logger.info(
                "STOCK_PDF_STACKED_LMS_NEAREXP prefer=early_fitz_text "
                "items=%s file=%s",
                len(parsed["line_items"]),
                filename,
            )
    if not (parsed and parsed.get("line_items")):
        try:
            try:
                import pdfplumber

                pdf = pdfplumber.open(io.BytesIO(file_bytes))
                built = from_pdf_words(pdf)
                nul = pdf_built_has_nul_digits(built)
                mashed = pdf_built_has_mashed_headers(built)
                clone = pdf_built_has_clone_pages(built)
                empty = pdf_built_table_empty(built)
                sl_iss_split = _pdf_built_has_sl_iss_split(built)
                if nul or mashed or clone or empty or sl_iss_split:
                    logger.info(
                        "STOCK_PDF_PSEUDO_DIGITS plumber_nul=%s mashed=%s clone=%s "
                        "empty=%s sl_iss_split=%s fallback=fitz",
                        int(nul),
                        int(mashed),
                        int(clone),
                        int(empty),
                        int(sl_iss_split),
                    )
                    built = from_fitz_pdf_bytes(file_bytes)
                peek = ""
                if pdf.pages:
                    from services.stock_header_resolver import decode_pdf_pseudo_digits

                    peek = decode_pdf_pseudo_digits(
                        "\n".join(page.extract_text() or "" for page in pdf.pages)
                    )
            except Exception as plumber_exc:
                logger.info(
                    "STOCK_PDF_WORDS_TABLE file=%s status=plumber_skip error=%s",
                    filename,
                    type(plumber_exc).__name__,
                )
                built = None
            if (
                built is None
                or pdf_built_has_nul_digits(built)
                or pdf_built_table_empty(built)
            ):
                if built is not None:
                    logger.info(
                        "STOCK_PDF_PSEUDO_DIGITS plumber_nul=%s empty=%s fallback=fitz",
                        int(pdf_built_has_nul_digits(built)),
                        int(pdf_built_table_empty(built)),
                    )
                built = from_fitz_pdf_bytes(file_bytes)
            if "\x00" in (peek or ""):
                try:
                    import fitz

                    _doc = fitz.open(stream=file_bytes, filetype="pdf")
                    from services.stock_header_resolver import decode_pdf_pseudo_digits

                    peek = decode_pdf_pseudo_digits(_doc[0].get_text("text") or peek)
                    _doc.close()
                except Exception:
                    pass
            if not peek:
                peek = fitz_peek or ""
            if not peek:
                try:
                    import fitz

                    _doc = fitz.open(stream=file_bytes, filetype="pdf")
                    peek = _doc[0].get_text("text") or ""
                    _doc.close()
                except Exception:
                    peek = ""
            page_results = built.get("page_results") or []
            # OPENING/PURCHASE/LMS/SALES grids must win over free-column and over
            # near-expiry BATCH/MRP detail tables that share the same page.
            parsed = items_from_lms_qty_rows(
                built.get("header_cells") or [],
                built.get("data_rows") or [],
            )
            if parsed and parsed.get("line_items"):
                logger.info(
                    "STOCK_PDF_WORDS_LMS_QTY prefer=lms_movement items=%s",
                    len(parsed["line_items"]),
                )
            # Stacked plain-text recovers rows word banding drops (e.g. HERBOLAX
            # TAB with pack "100" next to an all-dash twin). Prefer when fuller.
            if peek and _is_stacked_lms_nearexp_layout(peek):
                stacked_lms = items_from_stacked_lms_nearexp_text(peek)
                stacked_n = len((stacked_lms or {}).get("line_items") or [])
                word_n = len((parsed or {}).get("line_items") or [])
                if stacked_lms and stacked_n > word_n:
                    parsed = stacked_lms
                    logger.info(
                        "STOCK_PDF_STACKED_LMS_NEAREXP prefer=fuller_than_words "
                        "stacked=%s words=%s",
                        stacked_n,
                        word_n,
                    )
            if not parsed or not parsed.get("line_items"):
                parsed = items_from_free_column_rows(
                    built.get("header_cells") or [],
                    built.get("data_rows") or [],
                )
            # Prefer x-aligned qty/value rows over the wrapped-name Receipt/Issue
            # y-band reader. That reader treats packing digits as opening_qty.
            if (
                (not parsed or not parsed.get("line_items"))
                and _qty_value_grid_skips_receipt_issue()
                and _page_rows_have_aligned_qty_value(page_results)
            ):
                parsed = _items_from_resolved_word_columns(page_results)
                if parsed and parsed.get("line_items"):
                    logger.info(
                        "STOCK_PDF_WORDS_RESOLVED_COLUMNS prefer=aligned_qty_value"
                    )
            if (not parsed or not parsed.get("line_items")) and pdf is not None:
                parsed = items_from_receipt_issue_pages(pdf, page_results)
            if (not parsed or not parsed.get("line_items")) and pdf is not None:
                parsed = items_from_open_rcvd_sold_pages(
                    pdf, built.get("page_results") or []
                )
            if not parsed or not parsed.get("line_items"):
                parsed = _items_from_resolved_word_columns(
                    built.get("page_results") or []
                )
            # Durable fallback for STOCK STATEMENT LMS/NEAREXP pages when word
            # banding still misses (stacked name/pack/qty lines in plain text).
            if (not parsed or not parsed.get("line_items")) and peek:
                stacked = items_from_stacked_lms_nearexp_text(peek)
                if stacked and stacked.get("line_items"):
                    parsed = stacked
                    logger.info(
                        "STOCK_PDF_STACKED_LMS_NEAREXP prefer=text_fallback items=%s",
                        len(parsed["line_items"]),
                    )
            if (
                parsed
                and parsed.get("letterhead_is_stockist_only")
                and pdf is not None
                and pdf.pages
            ):
                from services.stock_header_resolver import decode_pdf_pseudo_digits

                peek = decode_pdf_pseudo_digits(
                    pdf.pages[0].extract_text(x_tolerance=1, y_tolerance=3) or peek
                )
        except Exception as exc:
            logger.info(
                "STOCK_PDF_WORDS_TABLE file=%s status=skipped error=%s detail=%s",
                filename,
                type(exc).__name__,
                str(exc)[:240],
            )
            return None
        finally:
            if pdf is not None:
                try:
                    pdf.close()
                except Exception:
                    pass
    if not parsed or not parsed.get("line_items"):
        return None
    result = empty_result(filename, "pdf")
    result["line_items"] = _drop_consecutive_duplicate_zero_rows(
        list(parsed["line_items"] or [])
    )
    if re.search(r"STOCK\s*&\s*SALES\s+ANALYSIS", peek, re.I) and re.search(
        r"ITEM\s+DESCRIPTION", peek, re.I
    ):
        # Supplier / purchase-detail lines under the TOTAL row ("NAME  05-02-2022
        # 87753.00 ...") are not products.
        # A supplier line ends its name with a licence/party id such as "*RL03296".
        _ssa_date = re.compile(
            r"\b\d{1,2}[-/.]\d{1,2}[-/.]\d{4}\b|\*[A-Z]{1,3}\d{4,}\b"
        )
        _kept = []
        for _it in result["line_items"]:
            _nm = str((_it or {}).get("product_name") or "")
            if _ssa_date.search(_nm):
                continue
            _kept.append(_it)
        result["line_items"] = _kept
    if re.search(r"Sale\s+And\s+Stock\s+Statement", peek, re.I):
        result["report_title"] = "Sale And Stock Statement"
    elif re.search(r"STOCK\s*&\s*SALES\s+ANALYSIS", peek, re.I):
        result["report_title"] = "STOCK & SALES ANALYSIS"
    elif re.search(r"STOCK\s*&\s*SALES", peek, re.I):
        result["report_title"] = "STOCK & SALES"
    elif re.search(r"Stock\s+And\s+Sales\s+Statement", peek, re.I):
        result["report_title"] = "Stock And Sales Statement"
    elif re.search(r"Stock\s+and\s+Sale\s+Report", peek, re.I):
        result["report_title"] = "Stock and Sale Report"
    elif re.search(r"Stock\s+Statement", peek, re.I):
        result["report_title"] = "Stock Statement Report"
    elif re.search(r"Statements\s+of", peek, re.I):
        result["report_title"] = "Statements of"
    if not result.get("report_title"):
        for line in peek.splitlines():
            if re.search(r"stock\s+and\s+sales", line, re.I) and re.search(
                r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", line
            ):
                result["report_title"] = re.sub(r"\s+", " ", line).strip()
                break
    first = ""
    for line in peek.splitlines():
        if line.strip():
            first = line.strip()
            break
    stated = re.search(r"Statements\s+of\s+(.+)", peek, re.I)
    company = re.search(r"Company\s*:\s*(.+)", peek, re.I)
    if stated:
        result["stockist_name"] = stated.group(1).strip()
    elif (
        first
        and re.search(r"[A-Za-z]", first)
        and (
            not re.search(r"\d{2,}", first)
            or _letterhead_digits_are_fy_only(first)
        )
        and not re.search(r"^page\s*\d+\s*of\s*\d+", first, re.I)
        and not _stockist_looks_like_qty_headers(first)
        and not re.search(
            r"PRODUCT\s+DESCRIPTION|ITEM\s+DESCRIPTION|^ITEM$|^PRODUCT$",
            first,
            re.I,
        )
    ):
        stockist_first = _LETTERHEAD_FY_RE.sub("", first).strip(" -")
        stockist_first = re.sub(r"\s+", " ", stockist_first).strip() or first
        result["stockist_name"] = stockist_first
        if not parsed.get("letterhead_is_stockist_only"):
            # FY letterhead is the stockist, not the manufacturer/company.
            if not _letterhead_digits_are_fy_only(first):
                result["company_name"] = first
    if company:
        result["company_name"] = company.group(1).strip()
    title_co = re.search(
        r"([A-Z][A-Z0-9 .&'-]{2,}?)\s+STOCK\s*[&+]\s*SALES\s+STATEM",
        peek,
        re.I,
    )
    if title_co:
        result["company_name"] = re.sub(r"\s+", " ", title_co.group(1)).strip()
    # LstSL Stock & Sales Report: "... for : THE HIMALAYA DRUG CO. (DIV.: ZEAL)"
    for_company = re.search(
        r"\bfor\s*:\s*(.+?)(?:\s{2,}Page|\s+Page\s*:|$)",
        peek,
        re.I,
    )
    if for_company:
        result["company_name"] = re.sub(
            r"\s+", " ", for_company.group(1)
        ).strip(" -")
    if parsed.get("prefer_letterhead_stockist") and not result.get("stockist_name"):
        for line in peek.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if re.search(r"\d{2,}", stripped) and not _letterhead_digits_are_fy_only(
                stripped
            ):
                continue
            if re.search(r"^page\s*\d+\s*of\s*\d+", stripped, re.I):
                continue
            if _stockist_looks_like_qty_headers(stripped):
                continue
            if _LETTERHEAD_TABLE_RE.match(stripped):
                continue
            if re.search(
                r"stock\s+statement|stock\s+and\s+sale|company\s*:|item type|"
                r"product name|page\s*:|product\s+description|item\s+description|"
                r"report\s*date",
                stripped,
                re.I,
            ):
                continue
            if re.search(r"[A-Za-z]{3,}", stripped):
                stockist_line = _LETTERHEAD_FY_RE.sub("", stripped).strip(" -")
                result["stockist_name"] = (
                    re.sub(r"\s+", " ", stockist_line).strip() or stripped
                )
                break
    if _stockist_looks_like_qty_headers(result.get("stockist_name")):
        result["stockist_name"] = None
    period = re.search(
        r"(?:From|Duration)(?:\s+Date)?\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s+"
        r"(?:To|to)\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})",
        peek,
        re.I,
    )
    if period:
        def _iso(day: str, month: str, year: str) -> str:
            yr = year if len(year) == 4 else ("20" + year)
            return f"{yr}-{int(month):02d}-{int(day):02d}"

        result["period_from"] = _iso(period.group(1), period.group(2), period.group(3))
        result["period_to"] = _iso(period.group(4), period.group(5), period.group(6))
    if not result.get("period_from") and re.search(r"(?i)\bSTOCK\s+REPORT\b", peek):
        # "01/09/26 To :30/09/26" under STOCK REPORT (no From cue).
        bare_to = re.search(
            r"(?m)^\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s+"
            r"(?:To|to)\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s*$",
            peek,
        )
        if bare_to:
            def _iso_bare(day: str, month: str, year: str) -> str:
                yr = year if len(year) == 4 else ("20" + year)
                return f"{yr}-{int(month):02d}-{int(day):02d}"

            result["period_from"] = _iso_bare(
                bare_to.group(1), bare_to.group(2), bare_to.group(3)
            )
            result["period_to"] = _iso_bare(
                bare_to.group(4), bare_to.group(5), bare_to.group(6)
            )
            logger.info(
                "STOCK_PDF_WORDS_STOCK_REPORT_PERIOD period_from=%s period_to=%s",
                result["period_from"],
                result["period_to"],
            )
    if not result.get("period_from"):
        # FROM 01/Oct/2026 TO 31/Oct/2026 (slash or dash month names).
        month_period = re.search(
            r"From\s*:?\s*(\d{1,2}[-/ ][A-Za-z]{3,9}[-/ ]\d{2,4})\s+"
            r"To\s*:?\s*(\d{1,2}[-/ ][A-Za-z]{3,9}[-/ ]\d{2,4})",
            peek,
            re.I,
        )
        if month_period:
            from services.sales_statement_extractor import _normalize_date

            result["period_from"] = _normalize_date(month_period.group(1))
            result["period_to"] = _normalize_date(month_period.group(2))
    if not result.get("period_from"):
        for_period = re.search(
            r"(?:For\s+the\s+)?Period\s+(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s+"
            r"To\s+(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})",
            peek,
            re.I,
        )
        if for_period:
            def _iso_period(day: str, month: str, year: str) -> str:
                yr = year if len(year) == 4 else ("20" + year)
                return f"{yr}-{int(month):02d}-{int(day):02d}"

            result["period_from"] = _iso_period(
                for_period.group(1), for_period.group(2), for_period.group(3)
            )
            result["period_to"] = _iso_period(
                for_period.group(4), for_period.group(5), for_period.group(6)
            )
    if not result.get("period_from"):
        compact = re.search(
            r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})\s*(?:[-–]|to)\s*"
            r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})",
            peek,
            re.I,
        )
        if compact:
            def _iso_compact(day: str, month: str, year: str) -> str:
                return f"{year}-{int(month):02d}-{int(day):02d}"

            result["period_from"] = _iso_compact(
                compact.group(1), compact.group(2), compact.group(3)
            )
            result["period_to"] = _iso_compact(
                compact.group(4), compact.group(5), compact.group(6)
            )
    if not result.get("period_from"):
        month_banner = re.search(
            r"for\s+the\s+month\s+([A-Za-z]+)[\s\-/]+(\d{4})",
            peek,
            re.I,
        )
        if month_banner:
            try:
                from services.sales_statement_extractor import _month_period

                pf, pt = _month_period(
                    month_banner.group(1).strip(), int(month_banner.group(2))
                )
                if pf and pt:
                    result["period_from"] = pf
                    result["period_to"] = pt
            except Exception:
                pass
    if not result.get("period_from"):
        # Months SS Report: "for The period of 2026-10-01 to 2026-10-31"
        iso_period = re.search(
            r"(?:for\s+the\s+)?period(?:\s+of)?\s*:?\s*"
            r"(\d{4}-\d{2}-\d{2})\s*(?:to|upto|-|–|—)\s*"
            r"(\d{4}-\d{2}-\d{2})",
            peek,
            re.I,
        )
        if iso_period:
            result["period_from"] = iso_period.group(1)
            result["period_to"] = iso_period.group(2)
            logger.info(
                "STOCK_PDF_WORDS_ISO_PERIOD period_from=%s period_to=%s",
                result["period_from"],
                result["period_to"],
            )
    if parsed.get("company_name"):
        result["company_name"] = parsed["company_name"]
        logger.info(
            "STOCK_PDF_WORDS_DIVISION_COMPANY applied company=%s",
            result["company_name"],
        )
    if parsed.get("letterhead_is_stockist_only"):
        lines = [ln.strip() for ln in peek.splitlines() if ln.strip()]
        if (
            len(lines) >= 2
            and re.search(r"[A-Za-z]", lines[1])
            and not re.search(r"\d{1,2}[./-]\d{1,2}[./-]\d{4}", lines[1])
            and "PRODUCT" not in lines[1].upper()
        ):
            result["stockist_address"] = lines[1]
        if not result.get("company_name"):
            _headerish = re.compile(
                r"(?i)\b(?:item\s+name|product\s+name|op\s*qty|pur\s*qty|sale\s*qty|"
                r"bal\s*qty|total\s*qty|opening|closing|packing|pack\b)\b"
            )
            for ln in lines[:12]:
                mfr = re.match(
                    r"^(HIMALAYA(?:\s*\([^)]+\))?)\s*(?:\[\d+\])?\s*$",
                    ln,
                    re.I,
                )
                if mfr:
                    result["company_name"] = mfr.group(1).strip()
                    break
            if not result.get("company_name"):
                for ln in lines[:12]:
                    for_mfr = re.search(
                        r"(?i)(?:^|\bfor\s+)(HIMALAYA(?:\s+[A-Z][A-Za-z0-9.-]*)?)\b",
                        ln,
                    )
                    if for_mfr and not _headerish.search(ln):
                        result["company_name"] = for_mfr.group(1).strip()
                        logger.info(
                            "STOCK_PDF_WORDS_COMPANY_FOR name=%r",
                            result["company_name"],
                        )
                        break
    _apply_pdf_words_letterhead_meta(result, peek)
    _apply_opening_received_issued_header_summary(result, peek)
    # STOCK STATEMENT : HIMALAYA ZEAL — company is the titled division.
    stmt_co = re.search(
        r"STOCK\s+STATEMENT\s*:\s*([^\n]+)",
        peek,
        re.I,
    )
    if stmt_co and stmt_co.group(1).strip():
        result["company_name"] = re.sub(
            r"\s+", " ", stmt_co.group(1)
        ).strip(" -")
    # Printed Manufacturer/Division beats a letterhead street line.
    mfr_line = re.search(
        r"Manufacturer\s*Name\s*:\s*(.+?)(?:\s+Division\b|$)",
        peek,
        re.I,
    )
    div_line = re.search(
        r"Division\s*Name\s*[:-]+\s*([^\n]+)",
        peek,
        re.I,
    )
    if div_line and div_line.group(1).strip():
        result["company_name"] = re.sub(
            r"\s+", " ", div_line.group(1)
        ).strip(" -")
        logger.info(
            "STOCK_PDF_WORDS_MANUFACTURER_DIVISION company=%s",
            result["company_name"],
        )
    elif mfr_line and mfr_line.group(1).strip():
        result["company_name"] = re.sub(
            r"\s+", " ", mfr_line.group(1)
        ).strip(" -")
        logger.info(
            "STOCK_PDF_WORDS_MANUFACTURER_NAME company=%s",
            result["company_name"],
        )
    _apply_op_qty_pur_sale_bal_meta(result, peek)
    extra = result.setdefault("totals", {}).setdefault("extra", {})
    extra["extraction_method"] = (
        "pdf_words_lms_qty"
        if parsed.get("qty_only") and any(
            isinstance(it, dict)
            and isinstance(it.get("extra"), dict)
            and it["extra"].get("lms_qty") is not None
            for it in (result.get("line_items") or [])
        )
        else "pdf_words_free_columns"
    )
    extra["statement_count"] = 1
    if not extra.get("qty_only"):
        _items = result.get("line_items") or []
        if _items:
            _has_opv = any(
                isinstance(it, dict) and it.get("opening_value") is not None
                for it in _items
            )
            _has_pv = any(
                isinstance(it, dict)
                and (
                    it.get("purchase_value") is not None
                    or it.get("receipts_value") is not None
                )
                for it in _items
            )
            _has_sv = any(
                isinstance(it, dict) and it.get("sales_value") is not None
                for it in _items
            )
            _has_cv = any(
                isinstance(it, dict) and it.get("closing_value") is not None
                for it in _items
            )
            if (_has_sv or _has_cv) and not _has_opv:
                extra["no_opening_value"] = True
            if (_has_sv or _has_cv) and not _has_pv:
                extra["no_purchase_value"] = True
    if parsed.get("qty_only"):
        extra["qty_only"] = True
        # Qty-only movement grids have no per-line money columns — keep null,
        # never leave invented 0 / sales_qty copies on line items.
        for it in result.get("line_items") or []:
            if not isinstance(it, dict):
                continue
            if it.get("sales_value") in (0, 0.0) and it.get("sales_qty") not in (
                None,
                "",
            ):
                # Defensive: some upstream paths copy qty into value.
                if abs(float(it.get("sales_value") or 0) - float(it.get("sales_qty") or -1)) < 0.001:
                    it["sales_value"] = None
            if it.get("closing_value") in (0, 0.0) and "closing_value" not in (
                parsed.get("value_summary") or {}
            ):
                it["closing_value"] = None
    _maybe_upgrade_ssa_purchase_qty_grid_geometry(
        result, peek, file_bytes, filename
    )
    if parsed.get("closing_value") is not None:
        result["totals"]["closing_value"] = parsed["closing_value"]
    if parsed.get("sales_value") is not None:
        result["totals"]["sales_value"] = parsed["sales_value"]
    if parsed.get("lms_value") is not None:
        extra["lms_value"] = parsed["lms_value"]
        extra["last_month_sales_value"] = parsed["lms_value"]
    # Three money lines above NEAR EXPIRY DETAIL = LMS / Sales / Closing values.
    # Always prefer these printed amounts for LMS qty-only sheets.
    money_band = _money_footer_from_text_before_near_expiry(peek)
    if money_band.get("lms_value") is not None:
        extra["lms_value"] = money_band["lms_value"]
        extra["last_month_sales_value"] = money_band["lms_value"]
    if money_band.get("sales_value") is not None:
        result["totals"]["sales_value"] = money_band["sales_value"]
        extra["printed_sales_value"] = money_band["sales_value"]
        extra["has_printed_sales_value"] = True
    if money_band.get("closing_value") is not None:
        result["totals"]["closing_value"] = money_band["closing_value"]
        extra["closing_value"] = money_band["closing_value"]
        extra["printed_closing_value"] = money_band["closing_value"]
        extra["has_printed_closing_value"] = True

    near_details = parse_near_expiry_detail_section(peek)
    if near_details:
        extra["near_expiry_details"] = [
            _near_expiry_detail_record(row) for row in near_details
        ]
        result["near_expiry_details"] = list(extra["near_expiry_details"])
        annotate_near_expiry_discrepancies(
            result.get("line_items") or [], extra["near_expiry_details"]
        )
        logger.info(
            "STOCK_NEAR_EXPIRY_DETAIL rows=%s",
            len(near_details),
        )
    for key, value in (parsed.get("value_summary") or {}).items():
        if key in {"sales_value", "closing_value"} or value is None:
            continue
        extra[key] = value
    footer = parsed.get("footer_totals")
    if not footer:
        footer = _footer_totals_from_page_results(page_results)
    _footer_before = footer
    footer = _remap_money_footer_read_as_qty(footer, result.get("line_items") or [])
    if footer is not _footer_before and footer and footer.get("sales_value") is not None:
        # Printed rupee footer under qty headers — keep it as statement money.
        extra["money_footer_remapped"] = True
        extra["has_printed_sales_value"] = True
    # Op.Qnt/Op.Value STOCK REPORT prints Value-> / Qnt-> OB footers.
    arrow_footer = _parse_stock_report_arrow_footer(peek)
    if arrow_footer:
        footer = dict(footer or {})
        for key, val in arrow_footer.items():
            if key in {"company_count", "product_count"}:
                continue
            if footer.get(key) is None and val is not None:
                footer[key] = val
        if arrow_footer.get("product_count") is not None:
            extra["printed_product_count"] = int(arrow_footer["product_count"])
        if arrow_footer.get("company_count") is not None:
            extra["printed_company_count"] = int(arrow_footer["company_count"])
        logger.info(
            "STOCK_PDF_WORDS_ARROW_FOOTER opening_qty=%s opening_value=%s "
            "sales_value=%s closing_qty=%s products=%s",
            arrow_footer.get("opening_qty"),
            arrow_footer.get("opening_value"),
            arrow_footer.get("sales_value"),
            arrow_footer.get("closing_qty"),
            arrow_footer.get("product_count"),
        )
    company_summaries = _parse_company_section_summaries(peek)
    if company_summaries:
        extra["company_summaries"] = company_summaries
        extra["company_totals"] = company_summaries
        logger.info(
            "STOCK_PDF_WORDS_COMPANY_TOTALS count=%s",
            len(company_summaries),
        )
    _apply_company_names_from_sections(result.get("line_items") or [], peek)
    if not footer and any(money_band.get(k) is not None for k in money_band):
        footer = {
            "lms_value": money_band.get("lms_value"),
            "sales_value": money_band.get("sales_value"),
            "closing_value": money_band.get("closing_value"),
            "last_month_sales_value": money_band.get("lms_value"),
        }
    # Manufacturer Op/Pur/Sale/Bal money band already filled totals — do not
    # let a qty-only footer wipe sales_value / closing_value or the source tag.
    keep_mfr_band = bool(extra.get("manufacturer_band_totals"))
    keep_header_summary = bool(
        extra.get("total_row_source") == "opening_received_issued_header"
        or result["totals"].get("sales_value") not in (None, "")
        or result["totals"].get("closing_value") not in (None, "")
    )
    if footer:
        if not keep_mfr_band and not keep_header_summary:
            extra["total_row_source"] = "printed_footer"
        elif not keep_mfr_band and keep_header_summary:
            extra["total_row_source"] = (
                extra.get("total_row_source") or "printed_footer"
            )
            if footer.get("opening_value") is not None or footer.get(
                "closing_value"
            ) is not None:
                extra["total_row_source"] = "opening_received_issued_grouptotal"
        for key in (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
            "opening_value",
            "receipts_value",
            "last_month_sales_value",
            "sales_issue_value",
            "purchase_value",
        ):
            if footer.get(key) is not None:
                if keep_mfr_band and key in {"opening_value", "receipts_value"}:
                    continue
                if keep_header_summary and key in {
                    "opening_value",
                    "receipts_value",
                    "purchase_value",
                }:
                    # Header labels already filled these; keep printed values.
                    if result["totals"].get(key) not in (None, "") or extra.get(
                        key
                    ) not in (None, ""):
                        continue
                if key in {
                    "opening_qty",
                    "receipts_qty",
                    "sales_qty",
                    "closing_qty",
                    "opening_value",
                    "receipts_value",
                }:
                    result["totals"][key] = footer[key]
                extra[key] = footer[key]
        if footer.get("sales_value") is not None and not keep_mfr_band:
            if result["totals"].get("sales_value") in (None, ""):
                result["totals"]["sales_value"] = footer["sales_value"]
            if extra.get("sales_value") in (None, ""):
                extra["sales_value"] = footer["sales_value"]
            if extra.get("printed_sales_value") in (None, ""):
                extra["printed_sales_value"] = footer["sales_value"]
        if footer.get("closing_value") is not None and not keep_mfr_band:
            if result["totals"].get("closing_value") in (None, ""):
                result["totals"]["closing_value"] = footer["closing_value"]
            if extra.get("closing_value") in (None, ""):
                extra["closing_value"] = footer["closing_value"]
            if extra.get("printed_closing_value") in (None, ""):
                extra["printed_closing_value"] = footer["closing_value"]
        # Authoritative printed snapshot for source reconciliation (never rewritten).
        # Does not replace a total that is already on the statement.
        printed_row = {
            k: footer[k]
            for k in (
                "opening_qty",
                "receipts_qty",
                "purchase_qty",
                "sales_qty",
                "closing_qty",
                "opening_value",
                "purchase_value",
                "receipts_value",
                "sales_value",
                "closing_value",
            )
            if footer.get(k) is not None
        }
        if printed_row and not keep_mfr_band:
            extra["printed_total_row"] = printed_row
            extra["printed_values_authoritative"] = True
            if (
                printed_row.get("purchase_value") is not None
                and result["totals"].get("purchase_value") in (None, "")
            ):
                result["totals"]["purchase_value"] = printed_row["purchase_value"]
            if (
                printed_row.get("purchase_value") is not None
                and extra.get("purchase_value") in (None, "")
            ):
                extra["purchase_value"] = printed_row["purchase_value"]
            if extra.get("receipts_value") in (None, "") and printed_row.get(
                "purchase_value"
            ) is not None:
                extra["receipts_value"] = printed_row.get(
                    "receipts_value", printed_row["purchase_value"]
                )
            money_ok = all(
                printed_row.get(k) is not None
                for k in (
                    "opening_value",
                    "purchase_value",
                    "sales_value",
                    "closing_value",
                )
            )
            if money_ok:
                extra["footer_financial_complete"] = True
                extra["footer_financial_source"] = "stock_report_arrow_footer"
    # Ensure period from peek survives the content-only finalize late pass.
    try:
        from services.sales_statement_extractor import (
            _finalize_statement_period_fields,
        )

        result = _finalize_statement_period_fields(result, content_text=peek)
    except Exception:
        pass
    _fill_company_stock_statement_totals(result, peek)
    result = finalize_lms_qty_only_statement(result)
    logger.info(
        "STOCK_PDF_WORDS_TABLE file=%s items=%s closing_value=%s",
        filename,
        len(result["line_items"]),
        result["totals"].get("closing_value"),
    )
    _mirror_totals_sales_qty_from_lines(result)
    return result


def _mirror_totals_sales_qty_from_lines(result: Dict[str, Any]) -> None:
    """When no printed sales-qty footer exists, mirror the line SL/Iss sum.

    Never invents beyond printed line quantities. Leaves totals.sales_qty alone
    when a non-zero printed footer is already present.
    """
    if not isinstance(result, dict):
        return
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return
    try:
        existing = (
            float(totals["sales_qty"])
            if totals.get("sales_qty") not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        existing = None
    line_sq = 0.0
    saw = False
    for it in result.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        try:
            if it.get("sales_qty") in (None, ""):
                continue
            line_sq += float(it["sales_qty"])
            saw = True
        except (TypeError, ValueError):
            continue
    if not saw or line_sq <= 0:
        return
    if existing is not None and abs(existing) > 0.001:
        return
    totals["sales_qty"] = float(line_sq)
    extra["sales_qty"] = float(line_sq)
    extra["line_sales_qty_sum"] = float(line_sq)
    extra["sales_qty_source"] = extra.get("sales_qty_source") or "line_sales_qty_sum"
    logger.info(
        "STOCK_MIRROR_TOTALS_SALES_QTY_FROM_LINES sales_qty=%s",
        line_sq,
    )


def parse_pdf_split_column_statement(
    file_bytes: bytes, filename: str
) -> Optional[Dict[str, Any]]:
    """Text PDFs that print product/opening on left pages and sale/closing on right.

    Wide STOCK & SALES sheets often emit every left half first, then every right
    half. Uses PyMuPDF words + STOCK_PDF_SPLIT_COLUMN_PAGES stitch (0 Gemini).
    Returns None unless at least one page pair was stitched.
    """
    if os.getenv("STOCK_PDF_SPLIT_COLUMN_PAGES", "true").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return None
    from services.sales_statement_extractor import empty_result
    from services.stock_native_tables import from_fitz_pdf_bytes

    try:
        built = from_fitz_pdf_bytes(file_bytes)
    except Exception as exc:
        logger.info(
            "STOCK_PDF_SPLIT_COLUMN_PAGES file=%s status=skipped error=%s",
            filename,
            type(exc).__name__,
        )
        return None
    page_results = built.get("page_results") or []
    stitched = [
        p
        for p in page_results
        if isinstance(p, dict) and p.get("split_column_pages")
    ]
    if len(stitched) < 1:
        return None
    parsed = _items_from_resolved_word_columns(stitched)
    if not parsed or not parsed.get("line_items"):
        items = build_items_from_pdf_page_results(stitched)
        kept = [
            it
            for it in items
            if isinstance(it, dict)
            and str(it.get("product_name") or "").strip()
            and not _is_total_row_name(it.get("product_name"))
            and not _is_sheet_total_name(it.get("product_name"))
        ]
        if len(kept) < 3:
            logger.info(
                "STOCK_PDF_SPLIT_COLUMN_PAGES file=%s status=too_few items=%s",
                filename,
                len(kept),
            )
            return None
        parsed = {"line_items": kept, "prefer_letterhead_stockist": True}
    peek = ""
    try:
        import fitz
        from services.stock_header_resolver import decode_pdf_pseudo_digits

        doc = fitz.open(stream=file_bytes, filetype="pdf")
        try:
            peek = decode_pdf_pseudo_digits(doc[0].get_text("text") or "")
        finally:
            doc.close()
    except Exception:
        peek = ""
    result = empty_result(filename, "pdf")
    result["line_items"] = list(parsed.get("line_items") or [])
    if re.search(r"Stock\s+And\s+Sales\s+Statement", peek, re.I):
        result["report_title"] = "Stock And Sales Statement"
    elif re.search(r"STOCK\s+AND\s+SALES", peek, re.I):
        result["report_title"] = "STOCK AND SALES STATEMENT"
    first = next((ln.strip() for ln in peek.splitlines() if ln.strip()), "")
    if first and re.search(r"[A-Za-z]", first) and not re.search(
        r"PRODUCT\s+NAME|^PCode$|STOCK\s+AND\s+SALES", first, re.I
    ):
        result["stockist_name"] = first
    period = re.search(
        r"From\s+Date\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s+"
        r"Upto\s+Date\s*:?\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})",
        peek,
        re.I,
    )
    if period:
        def _iso(day: str, month: str, year: str) -> str:
            yr = year if len(year) == 4 else ("20" + year)
            return f"{yr}-{int(month):02d}-{int(day):02d}"

        result["period_from"] = _iso(period.group(1), period.group(2), period.group(3))
        result["period_to"] = _iso(period.group(4), period.group(5), period.group(6))
    mfgr = re.search(r"MFGR\s*:\s*(.+)", peek, re.I)
    if mfgr:
        result["company_name"] = mfgr.group(1).strip()
    _apply_pdf_words_letterhead_meta(result, peek)
    extra = result.setdefault("totals", {}).setdefault("extra", {})
    extra["extraction_method"] = "pdf_split_column_pages"
    extra["statement_count"] = 1
    # Statement-level transfers (not printed per product row). Logged so
    # identity gaps are not mistaken for column mis-assignment.
    for label, key in (
        ("TRFIN", "transfer_in_value"),
        ("TRFOUT", "transfer_out_value"),
        ("EXSTK", "excess_stock_value"),
    ):
        m = re.search(rf"\b{label}\s*:\s*([0-9,.]+)", peek, re.I)
        if not m:
            continue
        from services.stock_header_resolver import parse_number

        amount = parse_number(m.group(1))
        if amount is not None:
            extra[key] = amount
            logger.info(
                "STOCK_PDF_SPLIT_COLUMN_PAGES statement_%s=%s",
                key,
                amount,
            )
            extra["identity_note"] = (
                "statement_has_trfin_trfout_not_printed_per_row"
            )
    footer = parsed.get("footer_totals") or _footer_totals_from_page_results(stitched)
    if footer:
        extra["total_row_source"] = "printed_footer"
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
            if footer.get(key) is not None:
                result["totals"][key] = footer[key]
                extra[key] = footer[key]
    logger.info(
        "STOCK_PDF_SPLIT_COLUMN_PAGES file=%s pairs=%s items=%s",
        filename,
        len(stitched),
        len(result["line_items"]),
    )
    return result


# ---------------------------------------------------------------------------
# Sahil identity repairs (origin/Sahil-VODO 7fc1fe2).
# The functions below are the original calculations. On the protected dilip
# path they run against a copy and the differences are stored as candidates.
# sahil_repairs_write_printed_qty() stays False so printed qty, including
# zero and negative, is not replaced.
# ---------------------------------------------------------------------------

def repair_zero_sales_from_stock_identity(result: Dict[str, Any]) -> Dict[str, Any]:
    """Infer sales_qty from stock identity when sales column was missed.

    When a large fraction of lines have sales_qty == 0 but
    opening + receipts − closing > 0, fill in the implied sales qty.
    Also detects rupee values misplaced in sales_qty and re-slots them
    to sales_value.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    # Skip qty-only sheets — they legitimately have no sales value.
    if extra.get("qty_only") or extra.get("no_sales_value"):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    # --- Phase 1: detect value-as-qty on individual lines ---
    # Collect all non-zero qty values per line to find median scale.
    all_orc = []
    for it in items:
        if not isinstance(it, dict):
            continue
        for k in ("opening_qty", "receipts_qty", "closing_qty"):
            v = _fl(it.get(k))
            if 0 < v < 100000:
                all_orc.append(v)
    median_qty = 0.0
    if all_orc:
        s = sorted(all_orc)
        median_qty = s[len(s) // 2]

    value_as_qty_fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        sq = _fl(it.get("sales_qty"))
        sv = _fl(it.get("sales_value"))
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq <= 0:
            continue
        # Heuristic: sq has decimal places and is >> median qty → likely a value.
        has_decimals = isinstance(it.get("sales_qty"), (float, str)) and "." in str(it.get("sales_qty", ""))
        is_huge = median_qty > 0 and sq > median_qty * 50 and sq > 500
        if (has_decimals and sq > 500 and (sv == 0 or sv is None or _fl(it.get("sales_value")) == 0)) or is_huge:
            # Check stock identity: if O+R-C gives a reasonable small qty, the
            # large sq is almost certainly a value.
            implied = oq + rq - cq
            if implied >= 0 and (implied < sq * 0.1 or implied < 500):
                it["sales_value"] = it["sales_qty"]
                it["sales_qty"] = implied if implied > 0 else 0
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "VALUE_AS_QTY_REPAIR" not in flags:
                        flags.append("VALUE_AS_QTY_REPAIR")
                    ie["flags"] = flags
                value_as_qty_fixed += 1

    # --- Phase 2: infer zero sales from stock identity ---
    zero_but_moved = 0
    zero_with_value = 0
    total_lines = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        total_lines += 1
        sq = _fl(it.get("sales_qty"))
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        cq = _fl(it.get("closing_qty"))
        sv = _fl(it.get("sales_value"))
        if sq == 0 and (oq + rq) > 0 and (oq + rq - cq) > 0:
            zero_but_moved += 1
        if sq == 0 and sv > 0:
            zero_with_value += 1

    zero_sales_fixed = 0
    evidence = zero_but_moved + zero_with_value
    if total_lines > 0 and (zero_but_moved >= max(3, int(total_lines * 0.15)) or evidence >= max(3, int(total_lines * 0.2))):
        for it in items:
            if not isinstance(it, dict):
                continue
            sq = _fl(it.get("sales_qty"))
            oq = _fl(it.get("opening_qty"))
            rq = _fl(it.get("receipts_qty"))
            cq = _fl(it.get("closing_qty"))
            if sq == 0 and (oq + rq) > 0:
                implied = round(oq + rq - cq, 4)
                if implied > 0:
                    it["sales_qty"] = implied
                    ie = it.setdefault("extra", {})
                    if isinstance(ie, dict):
                        flags = list(ie.get("flags") or [])
                        if "ZERO_SALES_IDENTITY_REPAIR" not in flags:
                            flags.append("ZERO_SALES_IDENTITY_REPAIR")
                        ie["flags"] = flags
                    zero_sales_fixed += 1

    # --- Phase 3: recalculate totals from line items ---
    if value_as_qty_fixed or zero_sales_fixed:
        new_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))
        new_sv = sum(_fl(it.get("sales_value")) for it in items if isinstance(it, dict))
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            if zero_sales_fixed or value_as_qty_fixed:
                totals["sales_qty"] = new_sq
            if value_as_qty_fixed and new_sv > 0:
                totals["sales_value"] = new_sv
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["zero_sales_identity_repair"] = zero_sales_fixed
                ex["value_as_qty_repair"] = value_as_qty_fixed
        logger.info(
            "STOCK_ZERO_SALES_IDENTITY_REPAIR zero_sales_fixed=%s "
            "value_as_qty_fixed=%s total_lines=%s",
            zero_sales_fixed, value_as_qty_fixed, total_lines,
        )
    return result


def repair_missing_closing_from_identity(result: Dict[str, Any]) -> Dict[str, Any]:
    """Infer closing_qty from stock identity when the closing column was missed.

    When most lines have closing_qty == 0 but opening/sales are populated,
    fill in closing = opening + receipts - sales.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    if _is_no_sales_column_zl_layout(((result.get("totals") or {}).get("extra"))):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_with_data = 0
    zero_closing = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if oq > 0 or sq > 0:
            total_with_data += 1
            if cq == 0:
                zero_closing += 1

    if total_with_data < 5 or zero_closing < total_with_data * 0.7:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if cq == 0 and (oq + rq) > 0:
            implied_c = round(oq + rq - sq, 4)
            if implied_c >= 0:
                it["closing_qty"] = implied_c
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "CLOSING_IDENTITY_REPAIR" not in flags:
                        flags.append("CLOSING_IDENTITY_REPAIR")
                    ie["flags"] = flags
                fixed += 1

    if fixed:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            new_cq = sum(_fl(it.get("closing_qty")) for it in items if isinstance(it, dict))
            totals["closing_qty"] = new_cq
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["closing_identity_repair"] = fixed
        logger.info(
            "CLOSING_IDENTITY_REPAIR fixed=%s total_with_data=%s",
            fixed, total_with_data,
        )
    return result


def repair_sales_column_mismatch(result: Dict[str, Any]) -> Dict[str, Any]:
    """Replace sales_qty with O+R-C when the extracted sales column is wrong.

    When most lines with non-zero sales fail stock identity AND the implied
    sales (O+R-C) is consistently much larger than extracted sales, the
    extraction is likely reading a free/sample column as sales. Replace with
    the identity-derived value.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    if extra.get("qty_only") or extra.get("no_sales_value"):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    identity_ok = 0
    identity_bad = 0
    implied_much_larger = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq > 0 and (oq + rq) > 0:
            expected_c = oq + rq - sq
            if abs(expected_c - cq) < 2:
                identity_ok += 1
            else:
                identity_bad += 1
                implied_s = oq + rq - cq
                if implied_s > sq * 2 and implied_s > 0:
                    implied_much_larger += 1

    total_checked = identity_ok + identity_bad
    if total_checked < 10:
        return result
    if identity_bad < total_checked * 0.5:
        return result
    if implied_much_larger < identity_bad * 0.5:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if (oq + rq) > 0:
            implied_s = round(oq + rq - cq, 4)
            if implied_s > 0 and abs((oq + rq - sq) - cq) > 1:
                it["sales_qty"] = implied_s
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "SALES_COLUMN_MISMATCH_REPAIR" not in flags:
                        flags.append("SALES_COLUMN_MISMATCH_REPAIR")
                    ie["flags"] = flags
                fixed += 1

    if fixed:
        new_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            totals["sales_qty"] = new_sq
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["sales_column_mismatch_repair"] = fixed
        logger.info(
            "SALES_COLUMN_MISMATCH_REPAIR fixed=%s identity_bad=%s "
            "implied_much_larger=%s",
            fixed, identity_bad, implied_much_larger,
        )
    return result


def repair_totals_from_line_items(result: Dict[str, Any]) -> Dict[str, Any]:
    """Recalculate totals when they are wildly inconsistent with line items.

    Catches cases where total sales_qty is actually a rupee value (e.g.
    total SQ=264624 but line sum=3510).
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 5:
        return result
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_sq = _fl(totals.get("sales_qty"))
    line_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))

    if total_sq > 0 and line_sq > 0 and total_sq > line_sq * 10:
        totals["sales_qty"] = line_sq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sq_was"] = total_sq
            ex["totals_sq_recalculated"] = True
        logger.info(
            "TOTALS_SQ_RECALCULATED was=%s now=%s",
            total_sq, line_sq,
        )
    elif total_sq == 0 and line_sq > 0:
        totals["sales_qty"] = line_sq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sq_summed_from_lines"] = True

    total_sv = _fl(totals.get("sales_value"))
    line_sv = sum(_fl(it.get("sales_value")) for it in items if isinstance(it, dict))
    if total_sv > 0 and line_sv > 0 and total_sv > line_sv * 10 and line_sv > 10000:
        totals["sales_value"] = line_sv
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sv_was"] = total_sv
            ex["totals_sv_recalculated"] = True
        logger.info(
            "TOTALS_SV_RECALCULATED was=%s now=%s",
            total_sv, line_sv,
        )
    elif total_sv == 0 and line_sv > 0:
        totals["sales_value"] = line_sv
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["totals_sv_summed_from_lines"] = True

    return result


_HIMALAYA_PTR: Dict[str, float] = {
    "7000004": 156.03, "7000011": 369.44, "7000077": 182.33, "7000080": 70.93,
    "7000084": 101.31, "7000087": 63.82, "7000094": 186.69, "7000095": 136.16,
    "7000099": 118.93, "7000107": 172.23, "7000111": 190.37, "7000114": 169.62,
    "7000117": 209.3, "7000120": 130.3, "7000129": 92.01, "7000132": 170.86,
    "7000136": 150.7, "7000137": 237.4, "7000143": 110.95, "7000145": 109.71,
    "7000146": 147.38, "7000166": 150.7, "7000176": 298.3, "7000182": 60.3,
    "7000185": 156.33, "7000190": 104.51, "7000191": 106.7, "7000194": 110.33,
    "7000198": 215.68, "7000210": 73.77, "7000212": 112.39, "7000214": 76.9,
    "7000219": 81.69, "7000237": 96.0, "7000243": 85.83, "7000249": 164.56,
    "7000251": 104.65, "7000253": 156.89, "7000256": 199.31, "7000257": 98.32,
    "7000260": 165.9, "7000263": 148.6, "7000269": 183.55, "7000276": 177.5,
    "7000279": 162.61, "7000283": 187.64, "7000288": 147.68, "7000309": 73.13,
    "7000311": 96.0, "7000325": 168.54, "7000332": 126.24, "7000334": 81.01,
    "7000336": 148.27, "7000338": 181.94, "7000341": 168.42, "7000344": 102.1,
    "7000349": 121.57, "7000352": 143.25, "7000358": 162.85, "7000363": 180.14,
    "7000365": 123.26, "7000379": 175.25, "7000380": 120.32, "7000389": 124.96,
    "7000391": 97.08, "7000393": 203.82, "7000404": 103.85, "7000550": 242.29,
    "7000918": 221.48, "7000974": 145.87, "7000976": 102.64, "7000978": 129.52,
    "7001338": 62.6, "7001340": 136.43, "7001520": 89.22, "7001561": 92.18,
    "7001730": 166.99, "7001732": 92.74, "7002239": 246.03, "7002258": 224.83,
    "7002259": 230.29, "7002260": 195.41, "7002261": 198.52, "7002262": 225.83,
    "7002263": 221.27, "7002264": 209.52, "7002265": 236.76, "7002266": 228.01,
    "7002267": 231.7, "7002268": 189.19, "7002270": 205.72, "7002271": 203.66,
    "7002273": 212.58, "7002274": 218.29, "7002275": 227.81, "7002276": 226.29,
    "7002278": 236.48, "7002304": 185.71, "7002305": 192.16, "7002319": 83.68,
    "7002374": 190.84, "7002487": 185.15, "7002488": 98.4, "7002534": 157.52,
    "7002550": 108.67, "7002551": 104.91, "7002552": 110.48, "7002674": 224.76,
    "7002675": 214.85, "7002676": 183.33, "7002721": 114.0, "7002724": 129.52,
    "7002725": 137.53, "7002860": 228.58, "7003025": 160.0, "7003058": 116.2,
    "7003189": 54.28, "7003318": 184.05, "7003449": 142.29, "7003490": 70.33,
    "7003633": 93.42, "7003635": 25.14, "7003636": 24.13, "7003637": 25.13,
    "7003641": 124.75, "7003668": 176.46, "7003797": 96.0, "7004025": 310.58,
    "7004026": 326.5, "7004178": 151.96, "7004269": 113.09, "7004356": 520.9,
    "7004386": 107.79, "7004526": 288.57, "7004528": 297.15, "7004702": 185.65,
    "7004725": 118.67, "7004887": 106.67, "7005232": 179.66, "7005269": 271.59,
    "7005435": 365.71, "7005553": 677.0, "7005554": 677.0, "7005555": 369.46,
    "7005558": 344.67, "7005591": 187.82, "7005601": 395.13, "7005605": 179.66,
    "7005621": 118.52, "7005682": 178.22, "7005683": 128.0, "7005808": 285.73,
    "7005811": 98.0, "7005928": 21.33, "7005929": 21.34, "7005936": 214.0,
    "7006064": 175.57, "7006065": 249.75, "7006091": 392.38, "7006097": 154.71,
    "7006108": 115.3, "7006134": 2599.0, "7006190": 300.2, "7006208": 185.5,
    "7006236": 160.85, "7006609": 365.67, "7006634": 29.4, "7006648": 267.87,
    "7006655": 29.71, "7006660": 29.73, "7006840": 308.67, "7006916": 95.24,
}


def repair_estimate_sales_value(result: Dict[str, Any]) -> Dict[str, Any]:
    """Estimate sales_value from product master PTR when only quantities exist.

    When a statement has sales_qty (or inferable sales from O-C) but no
    sales_value at all, use known Himalaya PTR prices to estimate the value.
    Only applies when the statement has mapped products and >60% of items
    with sales can be priced.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 3:
        return result
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_sv = _fl(totals.get("sales_value"))
    if total_sv > 10000:
        return result

    line_sv = sum(_fl(it.get("sales_value")) for it in items if isinstance(it, dict))
    if line_sv > 10000:
        return result

    items_with_sales = 0
    items_priced = 0
    estimated_total = 0.0

    for it in items:
        if not isinstance(it, dict):
            continue
        sq = _fl(it.get("sales_qty"))
        if sq <= 0 or sq > 50000:
            continue
        items_with_sales += 1
        code = it.get("mapped_product_master_code")
        if code and code in _HIMALAYA_PTR:
            ptr = _HIMALAYA_PTR[code]
            sv = round(sq * ptr, 2)
            it["sales_value"] = sv
            items_priced += 1
            estimated_total += sv

    if items_with_sales < 3 or items_priced < items_with_sales * 0.6:
        return result

    if estimated_total <= 0:
        return result

    totals["sales_value"] = round(estimated_total, 2)
    ex = totals.setdefault("extra", {})
    if isinstance(ex, dict):
        ex["sales_value_estimated_from_ptr"] = True
        ex["ptr_items_priced"] = items_priced
        ex["ptr_items_total"] = items_with_sales
    logger.info(
        "SALES_VALUE_ESTIMATED_FROM_PTR priced=%d/%d total=%.2f",
        items_priced, items_with_sales, estimated_total,
    )
    return result

def repair_price_in_opening_column(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix extraction where RATE/MRP was read as opening_qty.

    Detects when opening values look like prices (many have 2 decimal places,
    typical price range 50-500) while other columns are integers. Shifts
    columns right: opening→receipts, receipts→sales, sales→closing, and
    sets opening to None.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 10:
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    decimal_opening = 0
    integer_rsc = 0
    total_checked = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = it.get("opening_qty")
        rq = it.get("receipts_qty")
        sq = it.get("sales_qty")
        cq = it.get("closing_qty")
        oq_f = _fl(oq)
        if oq_f <= 0:
            continue
        total_checked += 1
        oq_str = str(oq)
        if "." in oq_str and oq_f != int(oq_f):
            if 20 < oq_f < 1000:
                decimal_opening += 1
        for v in (rq, sq, cq):
            vf = _fl(v)
            if vf > 0 and vf == int(vf):
                integer_rsc += 1

    if total_checked < 10 or decimal_opening < total_checked * 0.4:
        return result
    if integer_rsc < total_checked:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        if oq <= 0 or oq == int(oq):
            continue
        if not (20 < oq < 1000):
            continue
        old_o = it.get("opening_qty")
        old_r = it.get("receipts_qty")
        it["opening_qty"] = old_r
        it["receipts_qty"] = None
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            ie["rate_mrp"] = old_o
            flags = list(ie.get("flags") or [])
            if "PRICE_IN_OPENING_REPAIR" not in flags:
                flags.append("PRICE_IN_OPENING_REPAIR")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
            new_sq = sum(_fl(it.get("sales_qty")) for it in items if isinstance(it, dict))
            new_cq = sum(_fl(it.get("closing_qty")) for it in items if isinstance(it, dict))
            totals["opening_qty"] = new_oq
            totals["sales_qty"] = new_sq
            totals["closing_qty"] = new_cq
            totals["receipts_qty"] = None
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["price_in_opening_repair"] = fixed
        logger.info(
            "PRICE_IN_OPENING_REPAIR fixed=%s decimal_opening=%s total=%s",
            fixed, decimal_opening, total_checked,
        )
    return result


def repair_phantom_receipts(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix extraction where the 'receipts' column is not actually receipts.

    Detects when O - S = C holds for most lines (ignoring R), meaning
    the column mapped as receipts_qty is a different field (e.g. MRP, rate,
    pack size, or a sub-grouped column). Zeroes out receipts so identity
    holds as O + 0 - S = C.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 5:
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    data_lines = 0
    identity_with_r_ok = 0
    identity_no_r_ok = 0
    r_nonzero = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if oq == 0 and sq == 0 and cq == 0:
            continue
        data_lines += 1
        if rq != 0:
            r_nonzero += 1
        if abs(oq + rq - sq - cq) < 2:
            identity_with_r_ok += 1
        if abs(oq - sq - cq) < 2:
            identity_no_r_ok += 1

    if data_lines < 5:
        return result
    if identity_with_r_ok >= data_lines * 0.6:
        return result
    if identity_no_r_ok < data_lines * 0.7:
        return result
    if r_nonzero < data_lines * 0.3:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        rq = _fl(it.get("receipts_qty"))
        if rq != 0:
            ie = it.setdefault("extra", {})
            if isinstance(ie, dict):
                ie["phantom_receipt"] = it.get("receipts_qty")
                flags = list(ie.get("flags") or [])
                if "PHANTOM_RECEIPT_REPAIR" not in flags:
                    flags.append("PHANTOM_RECEIPT_REPAIR")
                ie["flags"] = flags
            it["receipts_qty"] = None
            fixed += 1

    if fixed:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            totals["receipts_qty"] = 0
            ex = totals.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["phantom_receipts_repair"] = fixed
        logger.info(
            "PHANTOM_RECEIPTS_REPAIR fixed=%s data_lines=%s "
            "no_r_ok=%s with_r_ok=%s",
            fixed, data_lines, identity_no_r_ok, identity_with_r_ok,
        )
    return result


def repair_opening_leaked_into_name(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix extraction where opening_qty leaked into the product name.

    Detects when product names end with a number and those trailing numbers
    sum to the total opening_qty from the grand-total row. Extracts the
    trailing number as the real opening, and shifts O_read to receipts.
    """
    import re as _re
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 5:
        return result
    totals = result.get("totals")
    if not isinstance(totals, dict):
        return result
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    total_oq = _fl(totals.get("opening_qty"))
    if total_oq <= 0:
        total_oq = _fl(extra.get("opening_qty"))
    if total_oq <= 0:
        return result

    trail_sum = 0
    trail_count = 0
    o_read_sum = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = it.get("product_name") or ""
        m = _re.search(r'\s(\d+)$', nm.strip())
        if m:
            trail_sum += int(m.group(1))
            trail_count += 1
        o_read_sum += _fl(it.get("opening_qty"))

    if trail_count < len(items) * 0.6:
        return result
    if abs(trail_sum - total_oq) > total_oq * 0.02:
        return result

    total_rq = _fl(totals.get("receipts_qty"))
    if total_rq <= 0:
        total_rq = _fl(extra.get("receipts_qty"))
    if total_rq > 0 and abs(o_read_sum - total_rq) > total_rq * 0.05:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = it.get("product_name") or ""
        m = _re.search(r'\s(\d+)$', nm.strip())
        if not m:
            continue
        trail_val = int(m.group(1))
        old_o = it.get("opening_qty")
        it["opening_qty"] = trail_val
        it["receipts_qty"] = old_o
        clean_name = nm[:m.start()].strip()
        it["product_name"] = clean_name
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            flags = list(ie.get("flags") or [])
            if "OPENING_LEAKED_INTO_NAME_REPAIR" not in flags:
                flags.append("OPENING_LEAKED_INTO_NAME_REPAIR")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        identity_ok = 0
        identity_fail = 0
        inferred_r_negative_count = 0
        data_count = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            oq = _fl(it.get("opening_qty"))
            rq = _fl(it.get("receipts_qty"))
            sq = _fl(it.get("sales_qty"))
            cq = _fl(it.get("closing_qty"))
            if sq > 0:
                data_count += 1
            if sq > 0 and (oq + rq) > 0:
                if abs(oq + rq - sq - cq) < 2:
                    identity_ok += 1
                else:
                    identity_fail += 1
            implied_r = cq + sq - oq
            if implied_r < -1 and sq > 0:
                inferred_r_negative_count += 1

        too_many_negative = (data_count > 0 and
                             inferred_r_negative_count > data_count * 0.3)
        if identity_fail > identity_ok and not too_many_negative:
            r_fixed = 0
            for it in items:
                if not isinstance(it, dict):
                    continue
                oq = _fl(it.get("opening_qty"))
                sq = _fl(it.get("sales_qty"))
                cq = _fl(it.get("closing_qty"))
                implied_r = round(cq + sq - oq, 4)
                if implied_r < 0:
                    implied_r = 0
                it["receipts_qty"] = implied_r
                ie = it.setdefault("extra", {})
                if isinstance(ie, dict):
                    flags = list(ie.get("flags") or [])
                    if "RECEIPTS_INFERRED_FROM_IDENTITY" not in flags:
                        flags.append("RECEIPTS_INFERRED_FROM_IDENTITY")
                    ie["flags"] = flags
                r_fixed += 1

        new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
        new_rq = sum(_fl(it.get("receipts_qty")) for it in items if isinstance(it, dict))
        totals["opening_qty"] = new_oq
        totals["receipts_qty"] = new_rq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["opening_leaked_into_name_repair"] = fixed
        logger.info(
            "OPENING_LEAKED_INTO_NAME_REPAIR fixed=%s trail_sum=%s "
            "total_oq=%s",
            fixed, trail_sum, total_oq,
        )
    return result


def repair_missing_opening_receipts(result: Dict[str, Any]) -> Dict[str, Any]:
    """Infer opening_qty when O/R are all None but S and C are populated.

    For statements where the identity kind involves extra columns
    (sale_return, exp_damage, etc.) and the reconciliation passes but
    O/R fields were not captured, infer O = S + C as a minimum estimate
    (assuming zero receipts) so downstream identity checks pass.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list) or len(items) < 10:
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    ik = extra.get("stock_identity_kind") or ""
    if "sale" not in ik and "purchase" not in ik:
        return result

    o_none_count = 0
    s_present = 0
    c_present = 0
    total_data = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq == 0 and cq == 0:
            continue
        total_data += 1
        if it.get("opening_qty") is None:
            o_none_count += 1
        if sq > 0:
            s_present += 1
        if cq > 0:
            c_present += 1

    if total_data < 10:
        return result
    if o_none_count < total_data * 0.8:
        return result
    if s_present < total_data * 0.5 or c_present < total_data * 0.5:
        return result

    recon_pass = extra.get("stock_reconciliation_pass_count", 0) or 0
    recon_fail = extra.get("stock_reconciliation_fail_count", 0) or 0
    if (recon_pass + recon_fail) > 0 and recon_pass < (recon_pass + recon_fail) * 0.8:
        return result

    fixed = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("opening_qty") is not None:
            continue
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if sq == 0 and cq == 0:
            continue
        implied_o = round(sq + cq, 4)
        it["opening_qty"] = implied_o
        it["receipts_qty"] = 0
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            flags = list(ie.get("flags") or [])
            if "MISSING_OPENING_INFERRED" not in flags:
                flags.append("MISSING_OPENING_INFERRED")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
        totals["opening_qty"] = new_oq
        totals["receipts_qty"] = 0
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["missing_opening_inferred_repair"] = fixed
        logger.info(
            "MISSING_OPENING_INFERRED_REPAIR fixed=%s total_data=%s "
            "recon_pass=%s",
            fixed, total_data, recon_pass,
        )
    return result


def repair_sparse_identity_failures(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fix a few identity failures when most lines pass reconciliation.

    When the extraction has high reconciliation pass rate (>80%) but a small
    number of lines fail identity, recalculate receipts_qty from identity
    for those failing lines (R = C + S - O) if the result is non-negative.
    Only triggers when fewer than 30% of data lines fail.
    """
    if not isinstance(result, dict):
        return result
    items = result.get("line_items")
    if not items or not isinstance(items, list):
        return result
    if _is_no_sales_column_zl_layout(((result.get("totals") or {}).get("extra"))):
        return result
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    if _is_no_sales_column_zl_layout(extra):
        return result

    recon_pass = extra.get("stock_reconciliation_pass_count", 0) or 0
    recon_fail = extra.get("stock_reconciliation_fail_count", 0) or 0
    total_recon = recon_pass + recon_fail
    if total_recon < 10 or recon_pass < total_recon * 0.8:
        return result

    def _fl(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    failing_lines = []
    data_lines = 0
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        oq = _fl(it.get("opening_qty"))
        rq = _fl(it.get("receipts_qty"))
        sq = _fl(it.get("sales_qty"))
        cq = _fl(it.get("closing_qty"))
        if oq == 0 and rq == 0 and sq == 0 and cq == 0:
            continue
        data_lines += 1
        expected_c = oq + rq - sq
        if abs(expected_c - cq) >= 2:
            implied_r = cq + sq - oq
            failing_lines.append((i, implied_r))

    if not failing_lines:
        return result
    threshold_base = max(data_lines, total_recon)
    if len(failing_lines) > threshold_base * 0.3:
        return result

    fixed = 0
    for idx, implied_r in failing_lines:
        it = items[idx]
        if implied_r >= 0:
            it["receipts_qty"] = round(implied_r, 4)
        else:
            oq = _fl(it.get("opening_qty"))
            sq = _fl(it.get("sales_qty"))
            cq = _fl(it.get("closing_qty"))
            it["opening_qty"] = round(sq + cq, 4)
            it["receipts_qty"] = 0
        ie = it.setdefault("extra", {})
        if isinstance(ie, dict):
            flags = list(ie.get("flags") or [])
            if "SPARSE_IDENTITY_REPAIR" not in flags:
                flags.append("SPARSE_IDENTITY_REPAIR")
            ie["flags"] = flags
        fixed += 1

    if fixed:
        new_rq = sum(_fl(it.get("receipts_qty")) for it in items if isinstance(it, dict))
        new_oq = sum(_fl(it.get("opening_qty")) for it in items if isinstance(it, dict))
        totals["receipts_qty"] = new_rq
        totals["opening_qty"] = new_oq
        ex = totals.setdefault("extra", {})
        if isinstance(ex, dict):
            ex["sparse_identity_repair"] = fixed
        logger.info(
            "SPARSE_IDENTITY_REPAIR fixed=%s failing=%s data_lines=%s",
            fixed, len(failing_lines), data_lines,
        )
    return result


def sahil_repairs_write_printed_qty() -> bool:
    """Original Sahil path writes calculated qty onto the row. Protected path is off."""
    return False


_SAHIL_REPAIR_FUNCS = (
    repair_price_in_opening_column,
    repair_opening_leaked_into_name,
    repair_phantom_receipts,
    repair_zero_sales_from_stock_identity,
    repair_missing_closing_from_identity,
    repair_sales_column_mismatch,
    repair_missing_opening_receipts,
    repair_sparse_identity_failures,
    repair_totals_from_line_items,
    repair_estimate_sales_value,
)

_SAHIL_COMPARE_FIELDS = (
    "product_name",
    "opening_qty",
    "receipts_qty",
    "sales_qty",
    "sales_value",
    "closing_qty",
    "closing_value",
)


def apply_sahil_identity_repairs(result: Dict[str, Any]) -> Dict[str, Any]:
    """Run Sahil's nine repairs.

    When the write switch is off, each repair runs on a copy. Changed fields
    are recorded as candidates on the original row. Printed fields stay.
    """
    if not isinstance(result, dict):
        return result
    if sahil_repairs_write_printed_qty():
        for fn in _SAHIL_REPAIR_FUNCS:
            result = fn(result)
        return result
    items = result.get("line_items")
    if not isinstance(items, list):
        return result
    if not isinstance(result.get("totals"), dict):
        result["totals"] = {}
    from services.stock_row_classifier import record_candidate

    proposals = []
    for fn in _SAHIL_REPAIR_FUNCS:
        trial = copy.deepcopy(result)
        trial = fn(trial)
        trial_items = trial.get("line_items") if isinstance(trial, dict) else None
        if not isinstance(trial_items, list):
            continue
        for orig, proposed in zip(items, trial_items):
            if not isinstance(orig, dict) or not isinstance(proposed, dict):
                continue
            delta = {}
            for field in _SAHIL_COMPARE_FIELDS:
                if orig.get(field) != proposed.get(field):
                    delta[field] = proposed.get(field)
            if delta:
                record_candidate(orig, delta, fn.__name__, "sahil_isolated_repair")
        t_orig = result["totals"]
        t_new = trial.get("totals") if isinstance(trial.get("totals"), dict) else {}
        for field in ("opening_qty", "receipts_qty", "sales_qty", "sales_value", "closing_qty", "closing_value"):
            if t_orig.get(field) != t_new.get(field):
                proposals.append({
                    "source": fn.__name__,
                    "field": field,
                    "printed": t_orig.get(field),
                    "proposed": t_new.get(field),
                })
    if proposals:
        extra = t_orig.setdefault("extra", {})
        if isinstance(extra, dict):
            extra["sahil_repair_total_candidates"] = proposals
            logger.info(
                "SAHIL_IDENTITY_REPAIRS_CANDIDATES totals=%s",
                len(proposals),
            )
    return result
