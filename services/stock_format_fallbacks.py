"""Format-specific fallbacks for layouts the main readers return nothing for.

Every fallback here is gated twice: the normal result must have no line items,
and the sheet's header row must match one signature exactly (all columns, in
order, nothing extra). A statement another reader can already read never
reaches this module.
"""

from __future__ import annotations

import io
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# xls_purchase-sale-purchase-sale-close-item_756ce8 ("Opeing"/"Retrun" are
# printed that way). Two header rows, with and without the free-qty column.
_LMS_RETURN_HEADER = (
    "productnamepacking", "rate", "opeingstock", "purchaseqty", "salesreturn",
    "lmsqty", "purcretrun", "salesqty", "salesfrqty", "closingqty",
)
# Some MARG exports label the free-sale column "Free Sale / Qty" -> "freesaleqty"
# instead of "SALES / Fr. QTY." -> "salesfrqty". Same column, same position.
_LMS_RETURN_HEADER_FREESALE = tuple(
    "freesaleqty" if k == "salesfrqty" else k for k in _LMS_RETURN_HEADER
)
_LMS_RETURN_HEADERS = {
    _LMS_RETURN_HEADER,
    tuple(k for k in _LMS_RETURN_HEADER if k != "salesfrqty"),
    _LMS_RETURN_HEADER_FREESALE,
}

# "Sales And Stock (Summary)" workbook export.
_IN_OUT_HEADER = (
    "nametodisplay", "strength", "opstock", "instock", "instockvalue",
    "outstock", "outstockvalue", "clstockason", "clvalue",
)

_PERIOD = re.compile(
    r"from\s+(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\s+(?:to|upto)\s+"
    r"(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})",
    re.IGNORECASE,
)


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _num(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").replace(",", "").strip()
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _columns(rows: List[List[Any]], start: int, depth: int) -> List[Tuple[int, str]]:
    """Non-blank column keys of a header spanning `depth` rows."""
    block = rows[start:start + depth]
    width = max(len(r) for r in block)
    out = []
    for c in range(width):
        key = "".join(_key(r[c]) for r in block if c < len(r))
        if key:
            out.append((c, key))
    return out


def _find_header(rows, signatures, depth) -> Optional[Tuple[int, Dict[str, int]]]:
    for i in range(min(len(rows) - depth + 1, 25)):
        cols = _columns(rows, i, depth)
        if tuple(k for _, k in cols) in signatures:
            return i, {k: c for c, k in cols}
    return None


def _cell(row: List[Any], cols: Dict[str, int], key: str) -> Any:
    idx = cols.get(key)
    return row[idx] if idx is not None and idx < len(row) else None


def _period(rows: List[List[Any]], end: int) -> Tuple[Optional[str], Optional[str]]:
    for row in rows[:end]:
        match = _PERIOD.search(" ".join(str(c) for c in row if c not in (None, "")))
        if match:
            d1, m1, y1, d2, m2, y2 = (int(g) for g in match.groups())
            y1, y2 = (y + 2000 if y < 100 else y for y in (y1, y2))
            return f"{y1:04d}-{m1:02d}-{d1:02d}", f"{y2:04d}-{m2:02d}-{d2:02d}"
    return None, None


def _stockist(rows: List[List[Any]], end: int) -> Optional[str]:
    for row in rows[:end]:
        for cell in row:
            text = str(cell or "").strip()
            if text:
                return text
    return None


def _read_lms_return(rows, header, new_item):
    start, cols = header
    items, footer = [], {}
    for row in rows[start + 2:]:
        name = str(row[cols["productnamepacking"]] or "").strip()
        rate = _num(_cell(row, cols, "rate"))
        # Footer may be a single "Items : N  TOTAL VALUE IN Rs. ..." row, or a
        # split layout where the printed values sit on a "Total Value in Rs."
        # row and the item count on a separate "Items : N" row.
        joined = " ".join(str(c) for c in row if c not in (None, "")).lower()
        if name.lower().startswith("items :") or "total value in rs" in joined:
            sv = _num(_cell(row, cols, "salesqty"))
            cv = _num(_cell(row, cols, "closingqty"))
            if sv is not None:
                footer["sales_value"] = sv
            if cv is not None:
                footer["closing_value"] = cv
            continue
        # Company/group captions carry no rate.
        if not name or rate is None:
            continue
        qty = {k: _num(_cell(row, cols, k)) or 0.0 for k in _LMS_RETURN_HEADER[2:]}
        item = new_item()
        item["product_name"] = name
        item["opening_qty"] = qty["opeingstock"]
        item["receipts_qty"] = qty["purchaseqty"] + qty["salesreturn"]
        item["sales_qty"] = qty["salesqty"]
        item["closing_qty"] = qty["closingqty"]
        item["sales_value"] = round(qty["salesqty"] * rate, 2)
        item["closing_value"] = round(qty["closingqty"] * rate, 2)
        item["extra"].update({
            "rate": rate,
            "purchase_qty": qty["purchaseqty"],
            "sale_return_qty": qty["salesreturn"],
            "purchase_return_qty": qty["purcretrun"],
            "free_qty": qty["salesfrqty"],
            "lms_qty": qty["lmsqty"],
        })
        items.append(item)
    return items, footer


def _read_in_out(rows, header, new_item):
    start, cols = header
    items, footer = [], {}
    for row in rows[start + 1:]:
        name = str(_cell(row, cols, "nametodisplay") or "").strip()
        if name.lower() == "grand total":
            footer["sales_value"] = _num(_cell(row, cols, "outstockvalue"))
            footer["closing_value"] = _num(_cell(row, cols, "clvalue"))
            continue
        opening = _num(_cell(row, cols, "opstock"))
        # A blank OpStock is a real row when the closing stock is printed.
        closing = _num(_cell(row, cols, "clstockason"))
        if not name or (opening is None and closing is None):
            continue
        item = new_item()
        item["product_name"] = name
        item["packing"] = str(_cell(row, cols, "strength") or "").strip() or None
        item["opening_qty"] = opening or 0.0
        item["receipts_qty"] = _num(_cell(row, cols, "instock")) or 0.0
        item["sales_qty"] = _num(_cell(row, cols, "outstock")) or 0.0
        item["sales_value"] = _num(_cell(row, cols, "outstockvalue")) or 0.0
        item["closing_qty"] = closing or 0.0
        item["closing_value"] = _num(_cell(row, cols, "clvalue")) or 0.0
        items.append(item)
    return items, footer


# PRODUCTS / NRV / OPENING-PRIMARY-SALE-CLOSING UNIT (HMRS template). Data rows
# carry unit counts; the TOTAL row prints NRV-weighted values. Sales value is
# SALE UNIT x NRV; the TOTAL row's SALE UNIT cell is the printed sales value.
_PRODUCTS_NRV_HEADER = (
    "products", "nrv", "openingunit", "primaryunit", "saleunit", "closingunit",
)


def _read_products_nrv_units(rows, header, new_item):
    start, cols = header
    items, footer = [], {}
    for row in rows[start + 1:]:
        name = str(_cell(row, cols, "products") or "").strip()
        if name.lower() == "total":
            footer["sales_value"] = _num(_cell(row, cols, "saleunit"))
            footer["closing_value"] = _num(_cell(row, cols, "closingunit"))
            continue
        nrv = _num(_cell(row, cols, "nrv"))
        if not name or nrv is None:
            continue
        sale_u = _num(_cell(row, cols, "saleunit")) or 0.0
        close_u = _num(_cell(row, cols, "closingunit")) or 0.0
        item = new_item()
        item["product_name"] = name
        item["opening_qty"] = _num(_cell(row, cols, "openingunit")) or 0.0
        item["receipts_qty"] = _num(_cell(row, cols, "primaryunit")) or 0.0
        item["sales_qty"] = sale_u
        item["closing_qty"] = close_u
        item["sales_value"] = round(sale_u * nrv, 2)
        item["closing_value"] = round(close_u * nrv, 2)
        item["extra"].update({"rate": nrv})
        items.append(item)
    return items, footer


# MUSKAN / Zendra "Saleable Stock" export. Opn / Rec / Issue / Bal / NearExpiry
# each have a (Q+F) qty column and an Amt column. Issue = sales.
_ZENDRA_SALEABLE_HEADER = (
    "particular", "packing", "opnqf", "opnamtqf", "recqf", "recamtqf",
    "issueqf", "issueamtqf", "balqf", "balamtqf", "nearexpiryqf",
    "nearexpiryamtqf",
)


def _read_zendra_saleable(rows, header, new_item):
    start, cols = header
    items, footer = [], {}
    for row in rows[start + 2:]:
        name = str(_cell(row, cols, "particular") or "").strip()
        low = name.lower()
        if low.startswith("company total") or low.startswith("grand total"):
            sv = _num(_cell(row, cols, "issueamtqf"))
            cv = _num(_cell(row, cols, "balamtqf"))
            if sv is not None:
                footer["sales_value"] = footer.get("sales_value", 0.0) + sv
            if cv is not None:
                footer["closing_value"] = footer.get("closing_value", 0.0) + cv
            continue
        # Section captions ("Company : ...") and blank rows are not products.
        if not name or low.startswith("company") or low.startswith("division"):
            continue
        issue_q = _num(_cell(row, cols, "issueqf"))
        if issue_q is None and _num(_cell(row, cols, "opnqf")) is None:
            continue
        item = new_item()
        item["product_name"] = name
        item["packing"] = str(_cell(row, cols, "packing") or "").strip() or None
        item["opening_qty"] = _num(_cell(row, cols, "opnqf")) or 0.0
        item["receipts_qty"] = _num(_cell(row, cols, "recqf")) or 0.0
        item["sales_qty"] = issue_q or 0.0
        item["sales_value"] = _num(_cell(row, cols, "issueamtqf")) or 0.0
        item["closing_qty"] = _num(_cell(row, cols, "balqf")) or 0.0
        item["closing_value"] = _num(_cell(row, cols, "balamtqf")) or 0.0
        items.append(item)
    return items, footer


# SUKHWANI raw tally dump (MEDNAME / ... / SALE / ... / MRP). Qty-only: MRP is 0
# so no sales value is available; report total SALE qty. Rows without a dosage
# TYPE (TAB/SYP/...) are stockist/town/section captions, not products.
_SUKHWANI_TALLY_HEADER = (
    "medname", "type", "pack", "opening", "purch", "total", "sale", "close",
    "div", "memono", "dateo", "datec", "expdt", "medcd", "cocd", "coname",
    "qty", "free", "taly", "mrp",
)


def _read_sukhwani_tally(rows, header, new_item):
    start, cols = header
    items, footer = [], {}
    for row in rows[start + 1:]:
        name = str(_cell(row, cols, "medname") or "").strip()
        dosage = str(_cell(row, cols, "type") or "").strip()
        if not name or not dosage:
            continue
        sale_q = _num(_cell(row, cols, "sale")) or 0.0
        mrp = _num(_cell(row, cols, "mrp")) or 0.0
        item = new_item()
        item["product_name"] = name
        item["packing"] = str(_cell(row, cols, "pack") or "").strip() or None
        item["opening_qty"] = _num(_cell(row, cols, "opening")) or 0.0
        item["receipts_qty"] = _num(_cell(row, cols, "purch")) or 0.0
        item["sales_qty"] = sale_q
        item["closing_qty"] = _num(_cell(row, cols, "close")) or 0.0
        item["sales_value"] = round(sale_q * mrp, 2)
        item["extra"].update({"dosage_form": dosage, "mrp": mrp})
        items.append(item)
    return items, footer


_SPREADSHEET_FORMATS = (
    ("xls_opeing_lms_return", _LMS_RETURN_HEADERS, 2, _read_lms_return),
    ("xlsx_in_out_stock_summary", {_IN_OUT_HEADER}, 1, _read_in_out),
    ("xlsx_products_nrv_units", {_PRODUCTS_NRV_HEADER}, 1, _read_products_nrv_units),
    ("xls_zendra_saleable_issue", {_ZENDRA_SALEABLE_HEADER}, 2, _read_zendra_saleable),
    ("xls_sukhwani_tally", {_SUKHWANI_TALLY_HEADER}, 1, _read_sukhwani_tally),
)


def spreadsheet_format_fallback(
    result: Dict[str, Any], file_bytes: bytes, filename: str, ext: str
) -> Dict[str, Any]:
    """Return a re-read result for a known layout, else `result` unchanged."""
    if result.get("line_items") or result.get("statements"):
        return result
    from services.sales_statement_extractor import (
        _xls_finalize_result,
        _xls_iter_sheets,
        empty_line_item,
        empty_result,
    )

    try:
        sheets = _xls_iter_sheets(file_bytes, ext)
        for method, signatures, depth, reader in _SPREADSHEET_FORMATS:
            items: List[Dict[str, Any]] = []
            totals: Dict[str, float] = {}
            first = None
            for _name, rows, _formats, hidden in sheets:
                header = None if hidden else _find_header(rows, signatures, depth)
                if header is None:
                    continue
                sheet_items, footer = reader(rows, header, empty_line_item)
                items += sheet_items
                for key, value in footer.items():
                    if value is not None:
                        totals[key] = totals.get(key, 0.0) + value
                first = first or (rows, header[0])
            if not items:
                continue
            out = empty_result(filename, ext.lstrip("."))
            rows, start = first
            out["stockist_name"] = _stockist(rows, start)
            out["period_from"], out["period_to"] = _period(rows, start)
            out["line_items"] = items
            for key, field in (("sales_value", "sales_value"), ("closing_value", "closing_value")):
                line_sum = sum(i[field] for i in items)
                out["totals"][key] = round(totals.get(key, line_sum), 2)
            out["totals"]["extra"].update({
                "extraction_method": method,
                "format_fallback": method,
            })
            logger.info(
                "STOCK_FORMAT_FALLBACK format=%s file=%s rows=%s sales_value=%s",
                method, filename, len(items), out["totals"]["sales_value"],
            )
            return _xls_finalize_result(out)
    except Exception:
        logger.exception("STOCK_FORMAT_FALLBACK failed file=%s", filename)
    return result

