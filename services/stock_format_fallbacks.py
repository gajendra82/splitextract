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


_CLS_STOCK_HEADER = (
    "particularspkgopenpurchsalessalesmisccls" "closingsales",
    "qtyret" "dcoutstockvaluevalue",
)
_CLS_STOCK_ROLES = (
    "opening", "receipts", "sales_return", "sales", "misc_out", "closing",
    "closing_value", "sales_value",
)


def _read_cls_stock_columns(doc, text, result, new_item):
    """"Stock and sales Statement" printed as Particulars | Pkg | Open. Qty |
    Purch. | Sales Ret. | Sales & DC | Misc. Out | Cls. Stock | Closing Value |
    Sales Value. The general reader takes Sales & DC from the Cls. Stock column
    and swaps the two printed totals; here every column is read where it is printed."""
    pages = []
    for page in doc:
        rows: Dict[int, list] = {}
        for x0, y0, x1, y1, word, *_ in page.get_text("words"):
            rows.setdefault(round((y0 + y1) / 6), []).append((x0, x1, (y0 + y1) / 2, word))
        pages.append([sorted(rows[k]) for k in sorted(rows)])
    # The second header line may print one of its words a hair lower (its own line).
    second = sorted(("qty", "ret", "dc", "out", "stock", "value", "value"))
    def _second(lines):
        return sorted(
            t for line in lines for t in (_key(w) for _, _, _, w in line) if t
        )
    header_ok = any(
        _key(" ".join(w for _, _, _, w in lines[i])) == _CLS_STOCK_HEADER[0]
        and any(
            _second(lines[i + 1:i + 1 + n]) == second
            for n in (1, 2)
        )
        for lines in pages for i in range(len(lines) - 1)
    )
    if not header_ok:
        return None
    # A blank cell prints nothing, so a column is told by where the number ends.
    def _ends(line):
        return [x1 for x0, x1, _y, w in line if x0 >= 195 and _token_value(w) is not None]

    full = [e for lines in pages for line in lines for e in [_ends(line)]
            if len(e) == 8 and all(x0 >= 195 for x0, _x1, _y, _w in line[-8:])]
    if len(full) < 3:
        return None
    edges = [sorted(col)[len(col) // 2] for col in zip(*full)]
    items, grand, category = [], None, 0.0
    for lines in pages:
        last_row = None  # (y, item) of the row a wrapped name continues
        pending = []     # name-only lines seen before the next row
        for line in lines:
            words = [w for _, _, _, w in line]
            flat = _key(" ".join(words))
            nums = [(x0, x1, y, w) for x0, x1, y, w in line if x0 >= 195 and _token_value(w) is not None]
            if flat.startswith("grandtotal") and len(nums) == 2:
                grand = _token_value(nums[1][3])
                continue
            if flat.startswith("categorytotal") and len(nums) == 2:
                category += _token_value(nums[1][3]) or 0.0
                continue
            if "expirybetween" in flat:
                break
            left = [(x0, y, w) for x0, _x1, y, w in line if x0 < 195]
            right_other = [1 for x0, _x1, _y, w in line if x0 >= 195 and _token_value(w) is None]
            if nums and not right_other and left:
                name = " ".join(w for x, _, w in left if x < 148)
                pack = " ".join(w for x, _, w in left if x >= 148)
                if not re.search(r"[A-Za-z]{2,}", name):
                    continue
                cells = {}
                for _x0, x1, _y, w in nums:
                    col = min(range(8), key=lambda i: abs(edges[i] - x1))
                    if abs(edges[col] - x1) > 14 or col in cells:
                        return None
                    cells[col] = _token_value(w)
                values = {role: cells.get(i, 0.0) for i, role in enumerate(_CLS_STOCK_ROLES)}
                item = new_item()
                item["product_name"] = name
                item["packing"] = pack or None
                for role, field in (
                    ("opening", "opening_qty"), ("receipts", "receipts_qty"),
                    ("sales", "sales_qty"), ("closing", "closing_qty"),
                    ("closing_value", "closing_value"), ("sales_value", "sales_value"),
                ):
                    item[field] = values[role]
                item["extra"]["sales_return"] = values["sales_return"]
                item["extra"]["misc_out"] = values["misc_out"]
                gap = (
                    values["opening"] + values["receipts"] + values["sales_return"]
                    - values["sales"] - values["misc_out"] - values["closing"]
                )
                if abs(gap) > 0.5:
                    return None
                y = sum(n[2] for n in nums) / len(nums)
                # A wrapped name prints its second line above or below the row.
                for cy, cname in pending:
                    if abs(cy - y) <= 9 and (last_row is None or abs(cy - y) < abs(cy - last_row[0])):
                        item["product_name"] = f"{name} {cname}".strip()
                    elif last_row is not None and abs(cy - last_row[0]) <= 9:
                        last_row[1]["product_name"] = f"{last_row[1]['product_name']} {cname}".strip()
                pending = []
                items.append(item)
                last_row = (y, item)
            elif left and not nums and not right_other and all(x < 148 for x, _, _ in left):
                if len(words) <= 3 and re.search(r"[A-Za-z]", " ".join(words)):
                    y = sum(y for _, y, _ in left) / len(left)
                    if last_row is None or abs(y - last_row[0]) <= 9 or True:
                        pending.append((y, " ".join(words)))
    printed = grand if grand is not None else (category or None)
    if not items or printed is None:
        return None
    return items, printed


_SEP_AUG_HEADER = "productnameunitcomppackdescopopvalpurcpurcvalsrqtysalesepsaleaugsalesavalclqtyclvalnm60dqty"
_SEP_AUG_ROLES = (
    "opening", "opening_value", "receipts", "receipts_value", "sales_return", "sales",
    "sep_sale", "aug_sale", "sales_value", "closing", "closing_value", "nm60d",
)


def _read_sep_aug_sale_columns(doc, text, result, new_item):
    """"Stock and Sales Statement": Op, Op val, Purc, Purc val, S.R. qty, Sale, Sep sale,
    Aug sale, Sa val, Cl qty, Cl val, NM 60D qty (statement 38884).

    A product's money cells print a few points lower than its quantities and a blank
    cell prints nothing, so a number belongs to the column whose right edge it ends on
    and to the product row (words within one line pitch). Every row has to satisfy
    Op + Purc + S.R. - Sale = Cl and the rows must tie to the printed Totals Sa val."""
    rows_all = []   # (page, [(y, x0, x1, word)]) one per printed product line
    for page_no, page in enumerate(doc):
        words = sorted(
            ((((y0 + y1) / 2), x0, x1, word) for x0, y0, x1, y1, word, *_ in page.get_text("words")),
        )
        rows, anchor = [], None
        for c in words:
            if anchor is None or c[0] - anchor > 6.0:
                rows.append([])
            rows[-1].append(c)
            anchor = c[0]
        rows_all.extend((page_no, sorted(r, key=lambda c: c[1])) for r in rows)
    product_rows, printed = [], None
    for page_no, tokens in rows_all:
        name = [c[3] for c in tokens if c[1] < 175]
        nums = [c for c in tokens if c[1] >= 300 and _token_value(c[3]) is not None]
        if name and name[0].lower() == "totals":
            product_rows.append((None, tokens))
        elif name and len(nums) >= 3 and re.search(r"[A-Za-z]{2,}", " ".join(name)):
            product_rows.append((name, tokens))
    ends = sorted(
        c[2] for name, tokens in product_rows if name is not None
        for c in tokens if c[1] >= 300 and _token_value(c[3]) is not None
    )
    if not ends:
        return None
    groups = [[ends[0]]]
    for e in ends[1:]:
        if e - groups[-1][-1] > 15:
            groups.append([])
        groups[-1].append(e)
    if len(groups) != len(_SEP_AUG_ROLES):
        return None
    edges = [sorted(g)[len(g) // 2] for g in groups]
    items = []
    for name, tokens in product_rows:
        nums = [c for c in tokens if c[1] >= 300]
        if name is None:
            for c in nums:
                if abs(c[2] - edges[8]) <= 8 and _token_value(c[3]) is not None:
                    printed = _token_value(c[3])
            continue
        values = {}
        for _y, _x0, x1, w in nums:
            value = _token_value(w)
            if value is None:
                return None
            col = min(range(len(edges)), key=lambda i: abs(edges[i] - x1))
            if abs(edges[col] - x1) > 8 or col in values:
                return None
            values[col] = value
        v = {role: values.get(i, 0.0) for i, role in enumerate(_SEP_AUG_ROLES)}
        gap = v["opening"] + v["receipts"] + v["sales_return"] - v["sales"] - v["closing"]
        if abs(gap) > 0.5:
            return None
        item = new_item()
        item["product_name"] = " ".join(name)
        item["packing"] = " ".join(c[3] for c in tokens if 175 <= c[1] < 215) or None
        item["opening_qty"] = v["opening"]
        item["receipts_qty"] = v["receipts"]
        item["sales_qty"] = v["sales"]
        item["sales_value"] = v["sales_value"]
        item["closing_qty"] = v["closing"]
        item["closing_value"] = v["closing_value"]
        for key in ("opening_value", "receipts_value", "sales_return", "sep_sale", "aug_sale", "nm60d"):
            item["extra"][key] = v[key]
        items.append(item)
    if len(items) < 5 or printed is None:
        return None
    return items, printed


_PDF_FORMATS = (
    ("pdf_bluefox_stock_sales", ("bluefoxsystems", "stockandsalesfrom", "slno", "salevalue", "balval"), _read_bluefox),
    ("pdf_image_row_sales_stock", ("salesstockstatmentfrom", "totalsaleofperiod"), _read_image_rows),
    ("pdf_stock_report_batch_pages",
     ("particularopqntpurqntslqntselfbrekslvalueissqntclqntclvalue",),
     _read_without_batch_pages),
    ("pdf_cls_stock_sales_dc_columns", ("particulars", "categorytotal", "grandtotal"), _read_cls_stock_columns),
    ("pdf_sep_aug_sale_columns", (_SEP_AUG_HEADER, "totals"), _read_sep_aug_sale_columns),
)


# --------------------------------------------------------------------------- header-driven text tables
#
# Text PDFs whose columns are all printed. The reader is gated on the printed
# header line, word for word and in order. Quantities and money are taken from
# the printed column order, never from arithmetic; the stock identity is only a
# sanity check, and a statement that fails it is left to the normal readers.

_NUMBER = re.compile(r"^-?\d[\d,]*(?:\.\d+)?$")
_PACK_TOKEN = re.compile(
    r"^(?:\d+(?:\.\d+)?[`'\u2019]?(?:S|ML|GM|GMS|G|TAB|TABS|CAP|CAPS|KG|MG|LTR|LT|PCS|STRIP)"
    r"|\d+[*xX]\d+[A-Za-z]*|\d+ ?[`'\u2019]S)$",
    re.IGNORECASE,
)

# role -> line-item field; anything else is kept under extra.
_ROLE_FIELDS = {
    "opening": "opening_qty", "receipts": "receipts_qty", "sales": "sales_qty",
    "sales_value": "sales_value", "closing": "closing_qty", "closing_value": "closing_value",
}


class _TableFormat:
    def __init__(self, method, header, roles, *, required=None, lead=None, plus=(),
                 minus=(), footer=None, header_also=(), join=None,
                 tail=None, footer_roles=None, identity=True, columns=None):
        self.method = method
        self.header = header            # flat key of the whole printed header line
        self.roles = tuple(roles)       # one per printed numeric column, in order
        # Columns that are always printed; the trailing ones may be blank.
        self.required = len(self.roles) if required is None else required
        self.lead = lead                # "serial": first token is a row number
        self.plus = tuple(plus)         # roles that add to the stock identity
        self.minus = tuple(minus)       # roles that take away (besides sales)
        self.footer = footer            # regex of a printed qty totals row, or "numeric"
        self.header_also = tuple(header_also)  # flat keys that must appear elsewhere
        # (flat key of a continuation heading line, roles): the columns that did not fit
        # on the first page are printed later, one 2-number line per product, in row order,
        # ending with their total.
        self.join = join
        # Tokens that must follow the numeric columns (None: not checked). Keeps a numeric
        # word at the end of a product name from being read as a column.
        self.tail = tail
        # Roles of the printed totals row, in printed order (None skips a column).
        self.footer_roles = footer_roles
        # False: no opening column is printed, so the rows can only be checked against
        # the printed totals row, which is then required.
        self.identity = identity
        # (leading header words, packing header word): numbers are assigned to the printed
        # column whose right edge they sit under, so blank cells stay blank.
        self.columns = columns


_TABLE_FORMATS = (
    # "Stock And Sale Report(Month)": Oct2026 is last month's sale, not this month's.
    _TableFormat(
        "pdf_table_opstk_rcpt_lms_sales_adj",
        "productnamepackopstkrcptoct2026salesadjclsstkstockvalsalevalueorderexpstkexp",
        ("opening", "receipts", "lms", "sales", "adj", "closing", "closing_value",
         "sales_value", "order", "exp_stock"),
        required=8, minus=("adj",),
    ),
    # "Stock & Sales Report": serial number, Sep/Oct month sales before this month's Sale.
    _TableFormat(
        "pdf_table_serial_opstk_pur_sep_oct_sale",
        "noproductnamepackopstkpurpurretsepoctsalesretcurstkstkvalsalvalexp",
        ("opening", "receipts", "purchase_return", "lms_sep", "lms_oct", "sales",
         "sales_return", "closing", "closing_value", "sales_value", "exp"),
        required=10, lead="serial", plus=("sales_return",), minus=("purchase_return",),
        footer=r"^Total\b",
    ),
    # "STOCK AND SALES": barcode, then Opening, Purchase, Sale, Other, Closing and values.
    _TableFormat(
        "pdf_table_barcode_opening_sale_other_closing",
        "barcodenamepackopeningpurchasaleotherclosingpvaluesvalueclsvaluelsalelsale",
        ("opening", "receipts", "sales", "other", "closing", "purchase_value",
         "sales_value", "closing_value", "last_sale", "last_sale_value"),
        required=8, lead="code", minus=("other",),
    ),
    # "STOCK REGISTER": AMOUNT-II is the sale value, AMOUNT-I the closing value.
    _TableFormat(
        "pdf_table_item_opening_purchase_sale_amount",
        "itemopeningpurchasesaleamountiiclstockamountinearexpnevalue" "sale",
        ("opening", "receipts", "sales", "sales_value", "closing", "closing_value"),
        footer="numeric",
    ),
    # Stacked-cell MediVision sheet printed row by row: Op Purc Scm S.R. Sale Scm Sa val Cl qty Cl val ...
    _TableFormat(
        "pdf_table_op_purc_scm_sr_sale_saval",
        "productnameunitoppurcscmsrsalescmsavalclqtyclvalnm60dnm90dnmvalneexqty",
        ("opening", "receipts", "scheme_in", "sales_return", "sales", "scheme_out",
         "sales_value", "closing", "closing_value"),
        required=9, plus=("sales_return", "scheme_in"), minus=("scheme_out",),
    ),
    # Wide statement: Opening, Receive and Issue (qty, value) on page 1; the Closing
    # columns follow on the next page, one line per product in the same order.
    _TableFormat(
        "pdf_table_opening_receive_issue_closing_next_page",
        "productdescriptionopeningopeningreceivereceiveissueissue",
        ("opening", "opening_value", "receipts", "receipts_value", "sales", "sales_value"),
        footer=r"^TOTAL\b",
        join=("closingclosing", ("closing", "closing_value")),
    ),
    # MediVision "Stock and Sales Statement" with WSale and P.R. columns.
    _TableFormat(
        "pdf_table_op_purc_scm_sr_sale_scm_wsale_pr",
        "productnameunitopopvalpurcscmpurcvalsrqtysalescmwsalesavalprqtyclqtyclval",
        ("opening", "opening_value", "receipts", "scheme_in", "receipts_value", "sales_return",
         "sales", "scheme_out", "wholesale", "sales_value", "purchase_return", "closing",
         "closing_value"),
        tail=0, plus=("scheme_in", "sales_return"), minus=("scheme_out", "wholesale", "purchase_return"),
    ),
    # "Sales & Stock Statement": Op.Bal. Receipt Total Issue Closing MSR price.
    _TableFormat(
        "pdf_table_opbal_receipt_total_issue_closing_msr",
        "productnamepackingopbalreceipttotalissueclosingmsr",
        ("opening", "receipts", "total", "sales", "closing", "msr"),
        tail=0,
    ),
    # "Sales && Stock Statement Company [Summary]": quantities and amounts, then NOD and expiry.
    _TableFormat(
        "pdf_table_no_product_op_in_out_cl_nod",
        "noproductcompanypackingopqtyopamtnqtyinamtopinqtyopinamtoutqtyoutamtclqtyclamtnodexpdatprofit",
        ("opening", "opening_value", "receipts", "receipts_value", "total", "total_value",
         "sales", "sales_value", "closing", "closing_value"),
        lead="serial", tail=3,
        footer=r"^TOTAL\b",
        footer_roles=(None, "opening_value", "receipts_value", "total_value", "sales_value",
                      "closing_value", None),
    ),
    # "Stock Statment": Code, Item, Packing, then blank-able columns (Sep and Oct are earlier months).
    _TableFormat(
        "pdf_table_code_item_opening_purchase_stockout_sales_stockin",
        "codeitemdescriptionpackingopeningpurchasestockoutsepoctsalesstockinclosingstockvaluesalesvalue",
        ("opening", "receipts", "stock_out", "lms_sep", "lms_oct", "sales", "stock_in",
         "closing", "closing_value", "sales_value"),
        lead="code", columns=(4, "Packing"), plus=("stock_in",), minus=("stock_out",),
        footer=r"^TOTALS\b", footer_roles=("closing_value", "sales_value"),
    ),
    # "STOCK & SALES ANALYSIS": ITEM DESCRIPTION, OPENING, RECEIPT, ISSUE, CLOSING (dash = zero).
    _TableFormat(
        "pdf_table_item_description_opening_receipt_issue_closing",
        "itemdescriptionopeningreceiptissueclosing",
        ("opening", "receipts", "sales", "closing"),
        tail=0, footer=r"^TOTAL\b",
    ),
    # Sayan-style "Stock & Sales Statement": nine stock columns per product.
    _TableFormat(
        "pdf_table_opening_purchased_salesret_replfrom_sold_closing",
        "openingpurchasedsalesreplsoldpurchaserepltogodownclosing",
        ("opening", "receipts", "sales_return", "repl_from", "sales", "purchase_return",
         "repl_to", "breakage", "closing"),
        tail=0, plus=("sales_return", "repl_from"), minus=("purchase_return", "repl_to", "breakage"),
        footer=r"^Value based on Net Rate", footer_roles=(None,) * 9,
    ),
    # "STOCK & SALES ANALYSIS" with only SALE and CLOSING (qty, value) and a re-order column.
    _TableFormat(
        "pdf_table_item_sale_closing_reorder",
        "itemdescriptionqtyvalueqtyvalueorder",
        ("sales", "sales_value", "closing", "closing_value", "reorder"),
        tail=0, identity=False, footer=r"^Total\b",
    ),
    # "Sales & Stock Statement": Op Bal, Pur, Total, Sales, Cl Bal and one more column.
    _TableFormat(
        "pdf_table_name_pack_op_pur_total_sales_cl",
        "productnamepackopbalpurtotalsalescl" "bal",
        ("opening", "receipts", "total", "sales", "closing", "last"),
        lead="serial", tail=0,
    ),
)


def _lines(page) -> List[List[str]]:
    """Words of a page grouped into printed lines, left to right."""
    words = sorted(page.get_text("words"), key=lambda w: (w[1], w[0]))
    lines: List[List[Tuple[float, str, float]]] = []
    anchor = None
    for x0, y0, _x1, y1, text, *_ in words:
        mid = (y0 + y1) / 2
        if anchor is None or abs(mid - anchor) > 3.0:
            lines.append([])
            anchor = mid
        lines[-1].append((x0, text, mid))
    return [[t for _, t, _ in sorted(line)] for line in lines]


def _lines_xy(page) -> List[List[Tuple[float, float, str]]]:
    """Like _lines, keeping each word's left and right edge."""
    words = sorted(page.get_text("words"), key=lambda w: (w[1], w[0]))
    lines: List[List[Tuple[float, float, float, str]]] = []
    anchor = None
    for x0, y0, x1, y1, text, *_ in words:
        mid = (y0 + y1) / 2
        if anchor is None or abs(mid - anchor) > 3.0:
            lines.append([])
            anchor = mid
        lines[-1].append((x0, x1, text))
    return [sorted(line) for line in lines]


def _split_row_columns(line, fmt: "_TableFormat", edges, pack_x):
    """(name, packing, {role: value}) for a row whose cells may be blank, or None."""
    if fmt.lead == "code":
        if not line or not re.search(r"\d", line[0][2]) or len(line[0][2]) < 3:
            return None
        line = line[1:]
    zone = edges[0] - 35
    name, pack, cells = [], [], {}
    for x0, x1, text in line:
        if x0 >= zone and _token_value(text) is not None:
            col = min(range(len(edges)), key=lambda i: abs(edges[i] - x1))
            if abs(edges[col] - x1) > 6 or fmt.roles[col] in cells:
                return False
            cells[fmt.roles[col]] = _token_value(text)
        elif x0 >= zone:
            return False
        else:
            (pack if x0 >= pack_x else name).append(text)
    if not any(re.search(r"[A-Za-z]{2,}", t) for t in name):
        return None
    values = {r: cells.get(r, 0.0) for r in fmt.roles}
    values["__blank__"] = tuple(r for r in fmt.roles if r not in cells)
    return " ".join(name), " ".join(pack) or None, values


def _token_value(token: str) -> Optional[float]:
    if token == "-":
        return 0.0  # a printed dash is a printed zero
    return float(token.replace(",", "")) if _NUMBER.match(token) else None


def _split_row(tokens: List[str], fmt: _TableFormat):
    """(name, packing, {role: value}) or None."""
    if fmt.lead == "serial":
        if not tokens or not tokens[0].isdigit():
            return None
        tokens = tokens[1:]
    elif fmt.lead == "code":  # item code or barcode: letters and digits, one word
        if not tokens or not re.search(r"\d", tokens[0]) or len(tokens[0]) < 3:
            return None
        tokens = tokens[1:]
    for start in range(1, len(tokens) - fmt.required + 1):
        cells = []
        for token in tokens[start:start + len(fmt.roles)]:
            value = _token_value(token)
            if value is None:
                break
            cells.append(value)
        if len(cells) < fmt.required:
            continue
        if fmt.tail is not None and len(tokens) - start - len(cells) != fmt.tail:
            continue
        printed_cells = len(cells)
        cells += [0.0] * (len(fmt.roles) - len(cells))
        name_tokens = tokens[:start]
        if not any(re.search(r"[A-Za-z]{2,}", t) for t in name_tokens):
            continue
        packing = None
        if len(name_tokens) > 2 and _NUMBER.match(name_tokens[-2]) and re.fullmatch(
            r"(?i)GM|GMS|G|ML|TAB|TABS|CAP|CAPS|KG|MG|LTR", name_tokens[-1]
        ):
            packing = " ".join(name_tokens[-2:])
            name_tokens = name_tokens[:-2]
        elif len(name_tokens) > 1 and _PACK_TOKEN.match(name_tokens[-1]):
            packing = name_tokens[-1]
            name_tokens = name_tokens[:-1]
        values = dict(zip(fmt.roles, cells))
        values["__blank__"] = tuple(fmt.roles[printed_cells:])
        return " ".join(name_tokens), packing, values
    # A product with nothing in any column is printed with a few dashes only.
    end = len(tokens)
    while end > 1 and tokens[end - 1] == "-":
        end -= 1
    if end < len(tokens) and end >= 2 and any(re.search(r"[A-Za-z]{2,}", t) for t in tokens[:end]):
        name_tokens = tokens[:end]
        packing = None
        if len(name_tokens) > 1 and _PACK_TOKEN.match(name_tokens[-1]):
            packing = name_tokens[-1]
            name_tokens = name_tokens[:-1]
        return " ".join(name_tokens), packing, {role: 0.0 for role in fmt.roles}
    return None


def _identity_ok(values: Dict[str, float], fmt: _TableFormat) -> bool:
    expected = values["opening"] + values["receipts"] - values["sales"]
    expected += sum(values.get(r, 0.0) for r in fmt.plus)
    expected -= sum(values.get(r, 0.0) for r in fmt.minus)
    return abs(expected - values["closing"]) <= 0.5


def _read_table(doc, fmt: _TableFormat, new_item):
    pages = [_lines(page) for page in doc]
    pages_xy = [_lines_xy(page) for page in doc] if fmt.columns else None
    edges, pack_x = None, None
    flat_all = _key(" ".join(" ".join(line) for lines in pages for line in lines))
    if not all(token in flat_all for token in fmt.header_also):
        return None
    items, rows, footer_tokens = [], [], None
    seen_header = False
    joined, in_join = [], False
    for page_no, lines in enumerate(pages):
        for line_no, tokens in enumerate(lines):
            key = _key(" ".join(tokens))
            if key == fmt.header:
                seen_header = True
                if fmt.columns:
                    xy = pages_xy[page_no][line_no]
                    lead_words, pack_word = fmt.columns
                    edges = [x1 for _, x1, _ in xy[lead_words:]]
                    pack_x = [x0 for x0, _, t in xy if t == pack_word][0] - 3
                continue
            if fmt.join and key == fmt.join[0]:
                in_join = True
                continue
            if in_join:
                cells = [_token_value(t) for t in tokens]
                if len(cells) == len(fmt.join[1]) and None not in cells:
                    joined.append(cells)
                continue
            if not seen_header:
                continue
            if fmt.footer and fmt.footer != "numeric" and re.match(fmt.footer, " ".join(tokens), re.I):
                if fmt.footer_roles:
                    nums = [_token_value(t) for t in tokens]
                    footer_tokens = [v for v in nums if v is not None]
                else:
                    footer_tokens = [None if t == "-" else _token_value(t) for t in tokens[1:]]
                continue
            if fmt.footer == "numeric" and len(tokens) >= 3 and all(_token_value(t) is not None for t in tokens):
                footer_tokens = [_token_value(t) for t in tokens]
                continue
            if fmt.columns:
                row = _split_row_columns(pages_xy[page_no][line_no], fmt, edges, pack_x)
                if row is False:
                    return None
            else:
                row = _split_row(tokens, fmt)
            if row is None:
                continue
            name, packing, values = row
            blank_roles = values.pop("__blank__", ())
            item = new_item()
            item["product_name"] = name
            item["packing"] = packing
            # Quantity cells the page leaves empty: only these may be repaired later.
            item["extra"]["blank_qty_fields"] = [
                _ROLE_FIELDS[r] for r in blank_roles if _ROLE_FIELDS.get(r, "").endswith("_qty")
            ]
            for role, value in values.items():
                field = _ROLE_FIELDS.get(role)
                if field:
                    item[field] = value
                else:
                    item["extra"][role] = value
            items.append(item)
            rows.append(values)
    if fmt.join:
        # Every product has a line, plus the total line; anything else is a misread.
        if len(joined) != len(items) + 1:
            return None
        for item, values, cells in zip(items, rows, joined):
            for role, value in zip(fmt.join[1], cells):
                values[role] = value
                item[_ROLE_FIELDS[role]] = value
        footer_tokens = (footer_tokens or []) + joined[-1]
    identity_ok = sum(_identity_ok(v, fmt) for v in rows) if fmt.identity else len(rows)
    if not seen_header or len(items) < 5 or identity_ok < 0.95 * len(items):
        return None
    if not fmt.identity and not footer_tokens:
        return None
    # A printed totals row, when there is one, has to agree with the rows.
    if footer_tokens:
        all_roles = fmt.footer_roles or fmt.roles + (tuple(fmt.join[1]) if fmt.join else ())
        for role, printed in zip(all_roles, footer_tokens):
            if printed is None:
                continue
            if role is None:
                continue
            field = _ROLE_FIELDS.get(role)
            total = sum(
                (i[field] if field else i["extra"].get(role, 0.0)) or 0.0 for i in items
            )
            if abs(total - printed) > max(1.0, 0.005 * abs(printed)):
                return None
    return items


def _differs(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> bool:
    def totals(rows):
        return tuple(
            round(sum(_num(r.get(k)) or 0.0 for r in rows), 2)
            for k in ("opening_qty", "receipts_qty", "sales_qty", "sales_value", "closing_qty", "closing_value")
        )
    return totals(old) != totals(new)


def _table_format_fallback(result, doc, filename, new_item):
    for fmt in _TABLE_FORMATS:
        if not any(
            _key(" ".join(line)) == fmt.header for page in doc for line in _lines(page)
        ):
            continue
        items = _read_table(doc, fmt, new_item)
        old = result.get("line_items") or []
        if items is None or not _differs(old, items):
            logger.info(
                "STOCK_FORMAT_FALLBACK format=%s file=%s skipped rows=%s",
                fmt.method, filename, None if items is None else len(items),
            )
            return result
        out = dict(result)
        out["line_items"] = items
        totals = dict(out.get("totals") or {})
        totals["sales_value"] = round(sum(i["sales_value"] or 0.0 for i in items), 2)
        totals["closing_value"] = round(sum(i["closing_value"] or 0.0 for i in items), 2) or None
        totals["extra"] = {
            "extraction_method": fmt.method, "format_fallback": fmt.method,
            "sales_qty": round(sum(i["sales_qty"] or 0.0 for i in items), 2),
            "closing_qty": round(sum(i["closing_qty"] or 0.0 for i in items), 2),
        }
        out["totals"] = totals
        logger.info(
            "STOCK_FORMAT_FALLBACK format=%s file=%s rows=%s sales_value=%s",
            fmt.method, filename, len(items), totals["sales_value"],
        )
        return out
    return result


# --------------------------------------------------------------------------- open/pur/return/sales/close

_OPEN_PUR_RETURN_HEADER = "productopenpurreturnpurretsalesclose"
_OPEN_PUR_RETURN_ROLES = ("opening", "receipts", "purchase_return", "purchase_return_2", "sales", "closing")


def _read_open_pur_return_close(doc, new_item):
    """"STOCK STATEMENT" printed PRODUCT | OPEN | PUR. | RETURN | PUR.RET | SALES | CLOSE.

    Blank cells print nothing, so the general reader loses rows. A number belongs to
    the printed heading that starts to its left (numbers are right-aligned under it).
    Every row has to satisfy open + pur - return - pur.ret - sales = close."""
    items = []
    for page in doc:
        rows: Dict[int, list] = {}
        for x0, y0, x1, y1, word, *_ in page.get_text("words"):
            rows.setdefault(round((y0 + y1) / 6), []).append((x0, x1, word))
        lines = [sorted(rows[k]) for k in sorted(rows)]
        starts = None
        for at, line in enumerate(lines):
            if _key(" ".join(w for _, _, w in line)) == _OPEN_PUR_RETURN_HEADER:
                starts = [x0 for x0, _, w in line[1:]]
                break
        if starts is None or len(starts) != 6:
            return None
        for line in lines[at + 1:]:
            name = [w for x0, _, w in line if x0 < 150]
            pack = [w for x0, _, w in line if 150 <= x0 < 195]
            tail = [(x0, x1, w) for x0, x1, w in line if x0 >= 195]
            if not name or not re.search(r"[A-Za-z]{2,}", " ".join(name)):
                continue
            cells: Dict[int, float] = {}
            for _x0, x1, w in tail:
                value = _token_value(w)
                if value is None:
                    return None
                col = max((i for i, st in enumerate(starts) if st <= x1 - 15), default=None)
                if col is None or col in cells:
                    return None
                cells[col] = value
            values = {role: cells.get(i, 0.0) for i, role in enumerate(_OPEN_PUR_RETURN_ROLES)}
            gap = (
                values["opening"] + values["receipts"] - values["purchase_return"]
                - values["purchase_return_2"] - values["sales"] - values["closing"]
            )
            if abs(gap) > 0.5:
                return None
            item = new_item()
            item["product_name"] = " ".join(name)
            item["packing"] = " ".join(pack) or None
            item["opening_qty"] = values["opening"]
            item["receipts_qty"] = values["receipts"]
            item["sales_qty"] = values["sales"]
            item["closing_qty"] = values["closing"]
            item["extra"]["purchase_return"] = values["purchase_return"]
            item["extra"]["purchase_return_2"] = values["purchase_return_2"]
            items.append(item)
    return items if len(items) >= 5 else None


def _open_pur_return_fallback(result, doc, filename, new_item):
    """Replace the old rows only when this layout is printed, every row reconciles and
    the old reader read a different quantity total."""
    if not any(
        _key(" ".join(line)) == _OPEN_PUR_RETURN_HEADER for page in doc for line in _lines(page)
    ):
        return None
    items = _read_open_pur_return_close(doc, new_item)
    if items is None:
        return None
    old = result.get("line_items") or []
    def qty(rows):
        return tuple(
            round(sum(_num(r.get(k)) or 0.0 for r in rows), 2)
            for k in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
        )
    if len(items) < len(old) or qty(items) == qty(old):
        logger.info(
            "STOCK_FORMAT_FALLBACK format=open_pur_return_close file=%s skipped rows=%s old=%s",
            filename, len(items), len(old),
        )
        return None
    out = dict(result)
    out["line_items"] = items
    totals = dict(out.get("totals") or {})
    totals["sales_value"] = None
    totals["closing_value"] = None
    totals["extra"] = {
        "extraction_method": "pdf_table_open_pur_return_pur_ret_sales_close",
        "format_fallback": "pdf_table_open_pur_return_pur_ret_sales_close",
        "sales_qty": round(sum(i["sales_qty"] or 0.0 for i in items), 2),
        "closing_qty": round(sum(i["closing_qty"] or 0.0 for i in items), 2),
    }
    out["totals"] = totals
    logger.info(
        "STOCK_FORMAT_FALLBACK format=open_pur_return_close file=%s rows=%s sales_qty=%s",
        filename, len(items), totals["extra"]["sales_qty"],
    )
    return out


# --------------------------------------------------------------------------- opening/primary/sale/closing

_OPENING_PRIMARY_SALE_HEADER = "itemdescriptionopeningprimarysaleclosing"
_QTY_ROLES = ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")


def _qty_totals(rows) -> Tuple[float, ...]:
    return tuple(round(sum(_num(r.get(k)) or 0.0 for r in rows), 2) for k in _QTY_ROLES)


def _opening_primary_sale_fallback(result, doc, filename, new_item):
    """"STOCK & SALES ANALYSIS" printed ITEM DESCRIPTION | OPENING | PRIMARY | SALE |
    CLOSING, quantities only. All four cells are printed on every row, every row has
    to satisfy opening + primary - sale = closing and the columns have to add up to
    the printed TOTAL row."""
    lines = [line for page in doc for line in _lines(page)]
    if not any(_key(" ".join(line)) == _OPENING_PRIMARY_SALE_HEADER for line in lines):
        return None
    items, printed = [], None
    for line in lines:
        tokens = " ".join(line).split()
        if len(tokens) < 5 or not all(re.fullmatch(r"-?\d+", t) for t in tokens[-4:]):
            continue
        values = [float(t) for t in tokens[-4:]]
        name = " ".join(tokens[:-4])
        if name.upper() == "TOTAL":
            printed = tuple(values)
            continue
        if abs(values[0] + values[1] - values[2] - values[3]) > 0.5:
            return None
        item = new_item()
        item["product_name"] = name
        item["packing"] = None
        item.update(zip(_QTY_ROLES, values))
        item["sales_value"] = item["closing_value"] = None
        items.append(item)
    old = result.get("line_items") or []
    if not items or printed != _qty_totals(items) or _qty_totals(old) == printed:
        return None
    out = dict(result)
    out["line_items"] = items
    totals = dict(out.get("totals") or {})
    totals["sales_value"] = totals["closing_value"] = None
    totals["extra"] = {
        "extraction_method": "pdf_table_item_opening_primary_sale_closing_qty",
        "format_fallback": "pdf_table_item_opening_primary_sale_closing_qty",
        "qty_only": True,
        **dict(zip(_QTY_ROLES, printed)),
    }
    out["totals"] = totals
    logger.info(
        "STOCK_FORMAT_FALLBACK format=item_opening_primary_sale_closing file=%s rows=%s sales_qty=%s",
        filename, len(items), printed[2],
    )
    return out


# --------------------------------------------------------------------------- opening/purchase/LMS/sales/closing/nearexp

# the last heading wraps in the text layer ("NEARE" / "XP")
_LMS_NEAREXP_HEADER = "productopeningpurchaselmssalesclosingneare"


def _lms_nearexp_row_repair(result, doc, filename):
    """PRODUCT | OPENING | PURCHASE | LMS | SALES | CLOSING | NEAREXP prints a dash in
    every empty cell, so each row has six trailing cells. When a row whose name ends
    in its pack word ("... Jar Jar") was read one column off, take that row's cells
    from the print. Every printed row has to balance and match the old rows one to one."""
    extra = (result.get("totals") or {}).get("extra") or {}
    old = result.get("line_items") or []
    if extra.get("extraction_method") != "pdf_words_lms_qty" or not old:
        return None
    lines = [line for page in doc for line in _lines(page)]
    if not any(_key(" ".join(line)).startswith(_LMS_NEAREXP_HEADER) for line in lines):
        return None
    printed = []
    for line in lines:
        tokens = " ".join(line).split()
        if len(tokens) < 7 or not all(re.fullmatch(r"-|-?\d+", t) for t in tokens[-6:]):
            continue
        opening, receipts, _lms, sales, closing, _near = (_token_value(t) for t in tokens[-6:])
        if abs(opening + receipts - sales - closing) > 0.5:
            return None
        printed.append((tokens[:-6], (opening, receipts, sales, closing)))
    if len(printed) != len(old):
        return None
    fixed = {}
    for at, ((name, cells), item) in enumerate(zip(printed, old)):
        got = tuple(_num(item.get(k)) or 0.0 for k in _QTY_ROLES)
        if got == cells:
            continue
        # only the shifted-row shape; any other disagreement means leave the file alone
        if len(name) < 2 or name[-1] != name[-2] or _key(item.get("product_name")) != _key(name[-1]):
            return None
        row = dict(item)
        row.update(zip(_QTY_ROLES, cells))
        row["product_name"], row["packing"] = " ".join(name[:-1]), name[-1]
        fixed[at] = row
    if not fixed:
        return None
    out = dict(result)
    out["line_items"] = [fixed.get(at, item) for at, item in enumerate(old)]
    totals = dict(out.get("totals") or {})
    sums = dict(zip(_QTY_ROLES, _qty_totals(out["line_items"])))
    totals.update({k: v for k, v in sums.items() if k in totals})
    totals["extra"] = {**extra, **{k: v for k, v in sums.items() if k in extra}}
    if "line_sales_qty_sum" in extra:
        totals["extra"]["line_sales_qty_sum"] = sums["sales_qty"]
    out["totals"] = totals
    logger.info("STOCK_FORMAT_FALLBACK format=lms_nearexp_row_repair file=%s rows=%s", filename, len(fixed))
    return out


# --------------------------------------------------------------------------- opening/receipt/issue/closing rows

_ORIC_HEADERS = {
    "itemdescriptionopeningreceiptissueclosing",
    "itemdescriptionopeningreceiptissueclosingmexp",
}
_ORIC_METHODS = {"pdf_words_free_columns", "pack_opening_receipt_issue_mexp"}
_ORIC_CELL = re.compile(r"^(?:-|-?\d+(?:\.\d+)?)$")


def _oric_missing_rows(result, doc, filename, new_item):
    """"STOCK & SALES ANALYSIS" printed ITEM DESCRIPTION | OPENING | RECEIPT | ISSUE |
    CLOSING [M.EXP] drops some rows in the general reader (negative closing, all zero).
    Adds them: every printed row has to balance and every row already read that has a
    quantity has to match a printed row, in order. Those are kept as they are."""
    extra = (result.get("totals") or {}).get("extra") or {}
    old = result.get("line_items") or []
    if extra.get("extraction_method") not in _ORIC_METHODS or not old:
        return None
    lines = [" ".join(line).split() for page in doc for line in _lines(page)]
    if not any(_key("".join(tokens)) in _ORIC_HEADERS for tokens in lines):
        return None
    printed = []
    for tokens in lines:
        if tokens and re.fullmatch(r"\d{1,2}/\d{2}", tokens[-1]):
            tokens = tokens[:-1]
        if len(tokens) < 5 or tokens[0] == "TOTAL" or not all(_ORIC_CELL.match(t) for t in tokens[-4:]):
            continue
        cells = tuple(_token_value(t) for t in tokens[-4:])
        if not re.search(r"[A-Za-z]", " ".join(tokens[:-4])):
            continue
        if abs(cells[0] + cells[1] - cells[2] - cells[3]) > 0.5:
            return None
        printed.append((tokens[:-4], cells))
    # A repeated page heading read as a row: blank cells, no quantity, and no printed
    # product line starts with it. A real product with a blank cell stays.
    names = [_key(" ".join(name)) for name, _ in printed]
    old = [
        r for r in old
        if any(r.get(k) for k in _QTY_ROLES)
        or all(r.get(k) is not None for k in _QTY_ROLES)
        or any(name.startswith(_key(r.get("product_name"))) for name in names)
    ]
    if len(printed) <= len(old):
        return None
    rows, at = [], 0
    for name, cells in printed:
        item = old[at] if at < len(old) else None
        if (
            item is not None
            and tuple(_num(item.get(k)) or 0.0 for k in _QTY_ROLES) == cells
            and _key(" ".join(name)).startswith(_key(item.get("product_name")))
        ):
            rows.append(item)
            at += 1
            continue
        row = new_item()
        pack = name[-1] if len(name) > 1 and _PACK_TOKEN.match(name[-1]) else None
        row["product_name"] = " ".join(name[:-1] if pack else name)
        row["packing"] = pack
        row.update(zip(_QTY_ROLES, cells))
        row["sales_value"] = row["closing_value"] = None
        rows.append(row)
    if at != len(old):
        return None
    # A later step splits a pack off the name once half the rows carry one. Added
    # rows must not tip rows already read over that line and rename them.
    if sum(1 for r in old if r.get("packing")) < 0.5 * len(old):
        for row in old:
            if not row.get("packing"):
                row["extra"] = {**(row.get("extra") or {}), "packing_printed_blank": True}
    out = dict(result)
    out["line_items"] = rows
    totals = dict(out.get("totals") or {})
    sums = dict(zip(_QTY_ROLES, _qty_totals(rows)))
    totals.update({k: v for k, v in sums.items() if k in totals})
    totals["extra"] = {**extra, **{k: v for k, v in sums.items() if k in extra}}
    if "line_sales_qty_sum" in extra:
        totals["extra"]["line_sales_qty_sum"] = sums["sales_qty"]
    out["totals"] = totals
    logger.info(
        "STOCK_FORMAT_FALLBACK format=oric_missing_rows file=%s added=%s", filename, len(rows) - len(old)
    )
    return out


# --------------------------------------------------------------------------- "Stock and Sale" value columns

_PUR_SALE_STOCK_HEADER = "productpackoppurgdintotinsaleclosingpurchasesalestock"
_MONEY_CELL = re.compile(r"^-?\d[\d,]*\.\d{2}$")


def _pur_sale_stock_values(result, doc, filename):
    """"Stock and Sale" printed Product | Pack | Op ... Sale | Closing, then the money
    columns Purchase | Sale | Stock, blank when empty. A lone purchase or stock value
    was read as the sale value; put each amount back under its own heading. Quantities
    are not touched. The Sale column has to add up to the printed Total row."""
    old = result.get("line_items") or []
    ends, rows, printed = None, [], None
    for page in doc:
        for line in _lines_xy(page):
            key = _key("".join(w for _, _, w in line))
            if key == _PUR_SALE_STOCK_HEADER:
                named = {_key(w): x1 for _, x1, w in line}
                sale_x1 = [x1 for _, x1, w in line if _key(w) == "sale"][-1]
                ends = [named.get("purchase") or named["closingpurchase"], sale_x1, named["stock"]]
                continue
            if ends is None:
                continue
            money = [(x1, _num(w)) for _, x1, w in line if _MONEY_CELL.match(w)]
            if key.startswith("total") and len(money) == 3:
                printed = money[1][1]
                continue
            qty = [w for x0, _, w in line if x0 > 140 and x0 < ends[0] - 40 and re.fullmatch(r"-?\d+", w)]
            if len(qty) < 6:
                continue
            cells = [None, None, None]
            for x1, value in money:
                col = min(range(3), key=lambda i: abs(ends[i] + 6 - x1))
                if cells[col] is not None:
                    return None
                cells[col] = value
            rows.append((float(qty[-1]), cells))
    if printed is None or len(rows) != len(old):
        return None
    if abs(sum(c[1] or 0.0 for _, c in rows) - printed) > 1.0 or abs(_value_sum(old) - printed) <= 1.0:
        return None
    items = []
    for (closing, (purchase, sale, stock)), item in zip(rows, old):
        if (_num(item.get("closing_qty")) or 0.0) != closing:
            return None
        row = dict(item)
        row["sales_value"], row["closing_value"] = sale, stock
        row["extra"] = {**(item.get("extra") or {}), "purchase_value": purchase}
        items.append(row)
    out = dict(result)
    out["line_items"] = items
    totals = dict(out.get("totals") or {})
    totals["sales_value"] = printed
    totals["closing_value"] = round(sum(i["closing_value"] or 0.0 for i in items), 2) or None
    out["totals"] = totals
    logger.info("STOCK_FORMAT_FALLBACK format=pur_sale_stock_values file=%s sales_value=%s", filename, printed)
    return out


# --------------------------------------------------------------------------- MediVision "Sa val / Cl val" sheets

def _medivision_columns(line):
    """{role or label: right edge} for a MediVision heading line, else None."""
    words = [(x0, x1, _key(w)) for x0, x1, w in line]
    keys = [k for _, _, k in words]
    if not keys or keys[0] != "product" or "op" not in keys:
        return None
    columns, unit_x0 = {}, None
    at = keys.index("op")
    unit_x0 = next((x0 for x0, _, k in words if k == "unit"), None)
    pairs = {("sa", "val"): "sales_value", ("cl", "qty"): "closing", ("cl", "val"): "closing_value"}
    names = {"op": "opening", "purc": "receipts", "sale": "sales"}
    while at < len(words):
        _, x1, key = words[at]
        follow = words[at + 1] if at + 1 < len(words) else None
        if follow and (key, follow[2]) in pairs:
            columns[pairs[key, follow[2]]] = follow[1]
            at += 2
            continue
        if follow and follow[2] == "sale" and key in _MONTHS:
            columns["lms_" + key] = follow[1]
            at += 2
            continue
        label = names.get(key, key)
        columns[label if label not in columns else f"{label}_{at}"] = x1
        at += 1
    wanted = {"opening", "sales", "sales_value", "closing", "closing_value"}
    if unit_x0 is None or not wanted <= set(columns):
        return None
    return unit_x0, columns


_MEDIVISION_MOVEMENTS = {
    "wsale": "wholesale_qty", "sr": "sales_return_qty", "pr": "purchase_return_qty",
}
_MONTHS = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}


def _medivision_sa_cl_values(result, doc, filename, new_item):
    """"Product Name | Unit | ... | Op | Purc | ... | Sale | ... | Sa val | ... | Cl qty |
    Cl val": blank cells print nothing and every number ends under its own heading.
    Used only when the sales values and closing values both add up to the printed
    Totals row and the old rows' sales values do not."""
    layout, items, printed = None, [], None
    for page in doc:
        for line in _lines_xy(page):
            found = _medivision_columns(line)
            if found:
                layout = found
                continue
            if layout is None:
                continue
            unit_x0, columns = layout
            first = columns["opening"]
            money = [_num(w) for _, _, w in line if _num(w) is not None]
            if line and _key(line[0][2]) == "totals":
                if len(money) >= 2:
                    printed = (money[0], money[1])
                continue
            name = [w for x0, _, w in line if x0 < unit_x0 - 4]
            unit = [w for x0, x1, w in line if x0 >= unit_x0 - 4 and x1 < first - 16]
            if not name or not unit or not re.search(r"[A-Za-z]{2,}", " ".join(name)):
                continue
            cells: Dict[str, float] = {}
            for x0, x1, word in line:
                if x1 < first - 16:
                    continue
                value = _num(word)
                label = min(columns, key=lambda k: abs(columns[k] - x1))
                if value is None or abs(columns[label] - x1) > 8 or label in cells:
                    return None
                cells[label] = value
            item = new_item()
            item["product_name"] = " ".join(name)
            item["packing"] = unit[0]
            item["opening_value"] = item["receipts_value"] = None
            for role in ("opening", "receipts", "sales", "closing"):
                item[_ROLE_FIELDS[role]] = cells.pop(role, 0.0)
            item["sales_value"] = cells.pop("sales_value", 0.0)
            item["closing_value"] = cells.pop("closing_value", 0.0)
            # the names the later identity repairs read
            for label, value in cells.items():
                if label.split("_")[0] == "scm":
                    label = "free_out_qty" if columns[label] > columns["sales"] else "free_in_qty"
                label = _MEDIVISION_MOVEMENTS.get(label, label)
                item["extra"][label] = value
            items.append(item)
    old = result.get("line_items") or []
    if printed is None or len(items) < len(old) or not items or printed[0] <= 0:
        return None
    closing = sum(i["closing_value"] for i in items)
    if (
        abs(_value_sum(items) - printed[0]) > 1.0
        or abs(closing - printed[1]) > 1.0
        or abs(_value_sum(old) - printed[0]) <= 1.0
    ):
        return None
    if not _keep_read_rows(old, items):
        return None
    out = dict(result)
    out["line_items"] = items
    totals = dict(out.get("totals") or {})
    totals["sales_value"], totals["closing_value"] = printed
    # the rest of the finished result's notes (period, request id, method) stay
    totals["extra"] = {
        **(totals.get("extra") or {}),
        "format_fallback": "pdf_table_medivision_sa_cl_values",
        **dict(zip(_QTY_ROLES, _qty_totals(items))),
        "line_sales_value_sum": round(_value_sum(items), 2),
    }
    out["totals"] = totals
    logger.info(
        "STOCK_FORMAT_FALLBACK format=medivision_sa_cl_values file=%s rows=%s sales_value=%s",
        filename, len(items), printed[0],
    )
    return out


def _keep_read_rows(old, items) -> bool:
    """Carry what was already right from ``old`` into the re-read ``items``.

    A matched row keeps its name, pack and code. If its quantities already balance
    they are kept too (the earlier reader adds wholesale issues into sales), so
    only the money changes. False when a row read before has no counterpart.
    """
    def exact(name):
        return _key(name)

    def letters(name):
        return re.sub(r"[0-9]|ml|gm", "", _key(name))

    unused, matched = list(items), []
    for key, same_closing in ((exact, True), (letters, True), (exact, False)):
        for row in old:
            if any(row is done for done, _ in matched):
                continue
            for at, item in enumerate(unused):
                if key(row.get("product_name")) == key(item["product_name"]) and (
                    not same_closing or (_num(row.get("closing_qty")) or 0.0) == item["closing_qty"]
                ):
                    matched.append((row, item))
                    del unused[at]
                    break
    if len(matched) != len(old):
        return False
    for row, item in matched:
        for field in ("product_code", "product_name", "packing"):
            item[field] = row.get(field)
        opening, receipts, sales, closing = (_num(row.get(k)) or 0.0 for k in _QTY_ROLES)
        read = any(row.get(k) for k in _QTY_ROLES)  # an empty old row balances trivially
        if read and abs(opening + receipts - sales - closing) <= 0.5:
            for field in _QTY_ROLES:
                item[field] = row.get(field)
            item["extra"] = dict(row.get("extra") or {})
    return True


def _value_sum(items) -> float:
    return sum(_num(i.get("sales_value")) or 0.0 for i in items)


def pdf_final_value_fallback(
    result: Dict[str, Any], file_bytes: bytes, filename: str
) -> Dict[str, Any]:
    """Runs after every repair, so printed cells stay as printed and a statement the
    finished result already ties is left alone."""
    if result.get("statements"):
        return result
    try:
        import fitz
        from services.sales_statement_extractor import empty_line_item

        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            return _medivision_sa_cl_values(result, doc, filename, empty_line_item) or result
    except Exception:
        logger.exception("STOCK_FORMAT_FALLBACK failed file=%s", filename)
    return result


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
            qty_read = _open_pur_return_fallback(result, doc, filename, empty_line_item)
            if qty_read is not None:
                return qty_read
            qty_read = _opening_primary_sale_fallback(result, doc, filename, empty_line_item)
            if qty_read is not None:
                return qty_read
            repaired = (
                _lms_nearexp_row_repair(result, doc, filename)
                or _oric_missing_rows(result, doc, filename, empty_line_item)
                or _pur_sale_stock_values(result, doc, filename)
            )
            if repaired is not None:
                return repaired
            return _table_format_fallback(result, doc, filename, empty_line_item)
    except Exception:
        logger.exception("STOCK_FORMAT_FALLBACK failed file=%s", filename)
    return result
