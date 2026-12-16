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
_LMS_RETURN_HEADERS = {
    _LMS_RETURN_HEADER,
    tuple(k for k in _LMS_RETURN_HEADER if k != "salesfrqty"),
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
        if name.lower().startswith("items :"):
            footer["sales_value"] = _num(_cell(row, cols, "salesqty"))
            footer["closing_value"] = _num(_cell(row, cols, "closingqty"))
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


_SPREADSHEET_FORMATS = (
    ("xls_opeing_lms_return", _LMS_RETURN_HEADERS, 2, _read_lms_return),
    ("xlsx_in_out_stock_summary", {_IN_OUT_HEADER}, 1, _read_in_out),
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


# PDF layouts. Each reader must tie its rows back to a total the report prints;
# the result is replaced only when the new rows reconcile and the old ones do not.

_BLUEFOX_COLS = (
    "lms", "op", "pur", "pur_free", "sale", "sale_free", "repl", "br_exp",
    "return", "adj", "sale_value", "sale_free_value", "bal", "bal_value",
)
_IMAGE_ROW = re.compile(
    r"^(.*?)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+\.\d\d)\s+(-?\d+)\s+(-?\d+)"
    r"\s+(-?\d+\.\d\d)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+\.\d\d)\b"
)
_PACK_TAIL = re.compile(
    r"\s+(\d+\s?(?:GM|GMS|ML|G|'S)|\d*LOGE|\d+X\d*[A-Z']*)$", re.IGNORECASE
)


def _amount(pattern: str, text: str) -> Optional[float]:
    match = re.search(pattern, text)
    return float(match.group(1)) if match else None


def _visual_rows(page) -> List[List[str]]:
    """Words grouped by printed line, left to right."""
    rows: Dict[int, list] = {}
    for x0, y0, _x1, _y1, word, *_ in page.get_text("words"):
        rows.setdefault(round(y0), []).append((x0, word))
    return [[w for _, w in sorted(rows[y])] for y in sorted(rows)]


def _read_bluefox(doc, text, result, new_item):
    """BlueFox "Stock And Sales": 14 numeric columns after the product name."""
    pages = [_visual_rows(page) for page in doc]
    printed = _amount(
        r"Sal\.Val\(PTR\+Tax\)\s*:\s*([\d.]+)",
        "\n".join(" ".join(row) for rows in pages for row in rows),
    )
    if printed is None:
        return None
    items = []
    for rows in pages:
        for words in rows:
            if len(words) < 16 or not words[0].isdigit():
                continue
            nums = [_num(w) for w in words[-14:]]
            if any(n is None for n in nums):
                continue
            v = dict(zip(_BLUEFOX_COLS, nums))
            item = new_item()
            item["product_name"] = " ".join(words[1:-14])
            item["opening_qty"] = v["op"]
            item["receipts_qty"] = v["pur"] + v["pur_free"]
            item["sales_qty"] = v["sale"]
            item["sales_value"] = v["sale_value"]
            item["closing_qty"] = v["bal"]
            item["closing_value"] = v["bal_value"]
            item["extra"].update({
                "free_qty": v["sale_free"], "lms_qty": v["lms"],
                "sale_return_qty": v["return"], "adjustment_qty": v["adj"],
            })
            items.append(item)
    return items, printed


def _ocr_pages(doc) -> str:
    import pytesseract
    from PIL import Image

    out = []
    for page in doc:
        png = page.get_pixmap(dpi=300).tobytes("png")
        out.append(pytesseract.image_to_string(
            Image.open(io.BytesIO(png)), config="--psm 6", timeout=120
        ))
    return "\n".join(out)


def _read_image_rows(doc, text, result, new_item):
    """"SALES STOCK STATMENT": heading and totals are text, item rows are images."""
    printed = _amount(r"TOTAL SALE OF PERIOD\s*:\s*([\d.]+)", text)
    if printed is None:
        return None
    items = []
    for line in _ocr_pages(doc).splitlines():
        # OCR prints "42048 .09" for a decimal and "0)" for a zero.
        line = re.sub(r"(\d) ?\. ?(\d\d)\b", r"\1.\2", line.strip())
        match = _IMAGE_ROW.match(re.sub(r"(\d) ?\)", r"\1", line))
        if not match or match.group(1).upper().startswith("TOTAL"):
            continue
        name = match.group(1)
        opening, purchase, other, _total, sale, free, value, _adj, closing, c_value = (
            float(g) for g in match.groups()[1:]
        )
        item = new_item()
        pack = _PACK_TAIL.search(name)
        if pack:
            item["packing"] = pack.group(1)
            name = name[: pack.start()]
        item["product_name"] = name
        item["opening_qty"] = opening
        item["receipts_qty"] = purchase + other
        item["sales_qty"] = sale
        item["sales_value"] = value
        item["closing_qty"] = closing
        item["closing_value"] = c_value
        item["extra"]["free_qty"] = free
        items.append(item)
    return items, printed


def _read_without_batch_pages(doc, text, result, new_item):
    """"STOCK REPORT" followed by batch pages whose batch numbers were read as
    sales value. Keep the rows that carry a stock quantity."""
    printed = _amount(
        r"COMPANY Total\s*:\s*[\d.]+\s+[\d.]+\s+[\d.]+\s+([\d.]+)", text
    )
    if printed is None:
        return None
    items = [
        i for i in result.get("line_items") or []
        if any(i.get(k) for k in ("opening_qty", "closing_qty", "closing_value"))
    ]
    return items, printed


_PDF_FORMATS = (
    ("pdf_bluefox_stock_sales", ("bluefoxsystems", "stockandsalesfrom", "slno", "salevalue", "balval"), _read_bluefox),
    ("pdf_image_row_sales_stock", ("salesstockstatmentfrom", "totalsaleofperiod"), _read_image_rows),
    ("pdf_stock_report_batch_pages",
     ("particularopqntpurqntslqntselfbrekslvalueissqntclqntclvalue",),
     _read_without_batch_pages),
)


def _value_sum(items) -> float:
    return sum(_num(i.get("sales_value")) or 0.0 for i in items)


def pdf_format_fallback(
    result: Dict[str, Any], file_bytes: bytes, filename: str
) -> Dict[str, Any]:
    """Return a re-read result for a known PDF layout, else `result` unchanged."""
    if result.get("statements"):
        return result
    try:
        import fitz
        from services.sales_statement_extractor import empty_line_item

        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            text = "\n".join(page.get_text() for page in doc)
            flat = _key(text)
            for method, tokens, reader in _PDF_FORMATS:
                if not all(token in flat for token in tokens):
                    continue
                read = reader(doc, text, result, empty_line_item)
                if read is None:
                    break
                items, printed = read
                old = result.get("line_items") or []
                if (
                    not items
                    or abs(_value_sum(items) - printed) > 1.0
                    # Old rows already tie out: leave them. The batch-page
                    # reader removes rows, so it acts only when some exist.
                    or (
                        len(items) == len(old)
                        if reader is _read_without_batch_pages
                        else abs(_value_sum(old) - printed) <= 1.0
                    )
                ):
                    logger.info(
                        "STOCK_FORMAT_FALLBACK format=%s file=%s skipped rows=%s "
                        "rows_value=%.2f printed=%.2f",
                        method, filename, len(items), _value_sum(items), printed,
                    )
                    break
                out = dict(result)
                out["line_items"] = items
                totals = dict(out.get("totals") or {})
                totals["sales_value"] = printed
                closing = sum(_num(i.get("closing_value")) or 0.0 for i in items)
                totals["closing_value"] = round(closing, 2) or None
                totals["extra"] = {"extraction_method": method, "format_fallback": method}
                out["totals"] = totals
                logger.info(
                    "STOCK_FORMAT_FALLBACK format=%s file=%s rows=%s sales_value=%s",
                    method, filename, len(items), printed,
                )
                return out
    except Exception:
        logger.exception("STOCK_FORMAT_FALLBACK failed file=%s", filename)
    return result
