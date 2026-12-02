"""Phone-screenshot Excel grid: Item | Pack | Opening | Purchase | Sale* | Closing.

Layout family ``sale_and_stock_analysis_grid``. Fires only when the printed
headers (or the OCR peek) show SALE AND STOCK ANALYSIS with Purchase Free /
Sale Return / Others. Other stockist routes are not modified.

Does not invent a quantity. Sale* is copied from that cell. Footer rupee
totals stay out of line qty fields. A later comparison-backup between readers
is intentionally not wired here.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_LAYOUT = "sale_and_stock_analysis_grid"

# Full names used only to restore a clipped leading character on this layout.
# Pack must match, and the visible text must be a 1–3 character suffix.
_NAME_PACKS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("ACTARIL SOAP", ("75GM",)),
    ("ABANA TAB", ("60S",)),
    ("CONFIDO TAB", ("60S",)),
    ("LIV-52 SYP 200ML", ("200ML",)),
    ("LIV-52 SYP 100ML", ("100ML",)),
    ("LIV-52 TAB", ("100S",)),
    ("HERBOLAX TAB", ("100S",)),
)

_DASH = {"", "-", "—", "–", "null", "none", "n/a", "na"}


def sale_and_stock_analysis_grid_enabled() -> bool:
    """In-code toggle. Default ON. No new environment key."""
    return True


def build_sale_and_stock_analysis_grid_prompt() -> str:
    """Column-anchor prompt used only after the layout detector matches."""
    return (
        "This image is a phone screenshot of an Excel sheet titled "
        "SALE AND STOCK ANALYSIS (WPS or similar). "
        "layout family sale_and_stock_analysis_grid. "
        "Transcribe the grid. Do not calculate, balance, or invent digits.\n"
        "Return JSON with one table. header_rows left to right, one cell per "
        "printed column, even when the header wraps:\n"
        "Item Name, Pack, Opening, Purchase, Purchase Free, "
        "Purchase Return (if printed), Sale* Approx (or Sale* Approved), "
        "Sale Free, Sale Return, Others, Closing.\n"
        "Sale* Approx / Sale* Approved is ONE sales column. If the header "
        "wraps as 'Sale*' over 'Approx' / 'Approved' / 'Appro', still emit a "
        "single header 'Sale*' — do not add an Approx/Appro column (that "
        "shifts Sale Free and Closing left).\n"
        "Keep Purchase Free, Sale Free, Sale Return, and Others as separate "
        "columns even when most cells are dashes. Never drop those columns.\n"
        "rows: every product (including duplicate names with different packs "
        "or blank twin rows), cells exactly column_count, dashes and blanks "
        "are null, never 0. A printed 0 stays 0. Preserve negative Others.\n"
        "Mapping: Opening→opening qty, Purchase→purchase qty (not Sale), "
        "Purchase Free→free inward, Purchase Return→purchase return when "
        "printed, Sale*→sales qty (paid sale only, not Sale Free, not "
        "Closing, not Purchase), Sale Free→sale free, Sale Return→sale "
        "return, Others→signed others, Closing→closing qty.\n"
        "Copy Opening even when it is a small integer. Never force Opening "
        "to 0. Never put the Sale* number into Purchase or receipts.\n"
        "Product names may be clipped on the left edge of the screenshot. "
        "Copy only the visible letters. Do not guess the missing prefix.\n"
        "Do not emit header labels (Item Name, Pack, Opening, …) as products.\n"
        "Rows named Total, Grand Total, Total (HM4), or a left-clipped "
        "'tal (HM4)' / 'and (HM4)' are footer MONEY (large decimals such as "
        "793445.19). Set is_total_row=true. Keep Total and Grand Total as "
        "separate footer rows. Never emit them as products and never put "
        "those decimals into quantity cells.\n"
        "Division banners such as 'HM4' are not products. "
        "Qty cells are small integers. A large decimal is money and belongs "
        "only on the total row.\n"
        "Do not invent sales from Closing minus Opening. If Sale* is blank, "
        "sales is null."
    )


def _excluded_chrome(blob: str) -> bool:
    if re.search(r"\b(?:B\s*VAL|S\s*VAL|BVAL|SVAL)\b", blob, re.I):
        return True
    if re.search(r"\bPharmAssist\b", blob, re.I):
        return True
    # SaleRet as a bare header (not SaleReturn / SaleRetum OCR glue).
    if re.search(r"LstSL|ClosStock|\bSaleRet\b", blob, re.I):
        return True
    if re.search(r"\bOp\.?\s*Stock\b|\bCl\.?\s*Stock\b", blob, re.I):
        return True
    if re.search(
        r"OPENING\s+VALUE|ISSUE\s+VALUE|RECEIPT\s+VALUE|RECEIVE\s+VALUE",
        blob,
        re.I,
    ):
        return True
    if re.search(r"\bVAL(?:UE)?\b", blob, re.I) and re.search(
        r"\bQTY\b", blob, re.I
    ):
        return True
    # OPENING STOCK / CLOSING STOCK qty grids are a different family.
    if re.search(r"\bOPENING\s+STOCK\b|\bCLOSING\s+STOCK\b", blob, re.I):
        return True
    return False


def _has_sale_and_stock_analysis_title(text: str) -> bool:
    """Word-order SALE…STOCK ANALYSIS (not STOCK & SALES ANALYSIS / ORIC)."""
    return bool(
        re.search(r"SALE\s+(?:AND|&)\s+STOCK\s+ANALYSIS", text or "", re.I)
    )


def blocks_ssa_oric_qty_only_reader(text: str) -> bool:
    """True when this chrome must not use OPENING|RECEIPT|ISSUE|CLOSING ORIC.

    Tall phone screenshots otherwise force ORIC and mis-slot Sale*/Purchase
    Free into Issue/Receipt. Title alone is enough to veto; full header match
    also vetoes when the title OCR dropped.
    """
    if not sale_and_stock_analysis_grid_enabled():
        return False
    blob = text or ""
    if not blob.strip():
        return False
    if _has_sale_and_stock_analysis_title(blob):
        return True
    return text_looks_like_sale_and_stock_analysis_grid(blob)


def text_looks_like_sale_and_stock_analysis_grid(text: str) -> bool:
    """True for this Excel phone grid only.

    Requires Opening + Purchase + Sale + Closing, and either the title
    SALE AND STOCK ANALYSIS or the Purchase Free + Sale Return + Others
    header triple. Qty+value, PharmAssist, LstSL, and Op.Stock grids do
    not match.
    """
    if not sale_and_stock_analysis_grid_enabled():
        return False
    blob = text or ""
    if not blob.strip() or _excluded_chrome(blob):
        return False
    title = _has_sale_and_stock_analysis_title(blob)
    has_open = bool(re.search(r"\bOpening\b", blob, re.I))
    has_pur = bool(re.search(r"\bPurchase\b", blob, re.I))
    has_close = bool(re.search(r"\bClos(?:e|ing)\b", blob, re.I))
    # Sale* / SaleFres / SaleRetum — phone OCR often glues Free/Return onto Sale.
    has_sale = bool(
        re.search(r"\bSale\*?\b|\bSaleFre|\bSaleRet|\bSale\s*Appro", blob, re.I)
    )
    purchase_free = bool(re.search(r"Purchase\s*Fre", blob, re.I))
    sale_return = bool(re.search(r"Sale\s*Return|SaleRetum|SaleRet", blob, re.I))
    others = bool(re.search(r"\bOthers\b", blob, re.I))
    # Title alone is enough: ORIC uses STOCK & SALES (different word order).
    if title and (has_open or has_pur or has_close or has_sale or others):
        return True
    if not (has_open and has_pur and has_close and has_sale):
        return False
    if title and (purchase_free or sale_return or others):
        return True
    return bool(purchase_free and sale_return and others)


def headers_look_like_sale_and_stock_analysis_grid(
    headers: Sequence[Any],
) -> bool:
    parts = [str(h or "").strip() for h in (headers or []) if str(h or "").strip()]
    if len(parts) < 6:
        return False
    return text_looks_like_sale_and_stock_analysis_grid(" ".join(parts))


def _cells_look_like_header_row(cells: Sequence[Any]) -> bool:
    parts = [str(c or "").strip() for c in (cells or []) if str(c or "").strip()]
    if len(parts) < 4:
        return False
    blob = " ".join(parts)
    has_item = bool(re.search(r"item\s*name|product", blob, re.I))
    has_open = bool(re.search(r"\bopening\b", blob, re.I))
    has_sale = bool(
        re.search(r"sale\s*\*|sale\s*approx|sale\s*appro|\bsales\b", blob, re.I)
    )
    has_close = bool(re.search(r"\bclos", blob, re.I))
    return has_item and has_open and has_sale and has_close


def _raw_chrome_blob(result: Dict[str, Any]) -> str:
    """Join title, company, headers, and early raw cells for layout detection."""
    parts: List[str] = [
        str(result.get("report_title") or ""),
        str(result.get("company_name") or ""),
        str(result.get("distributor_name") or ""),
    ]
    for item in (result.get("line_items") or [])[:8]:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        for key in ("vision_column_headers", "vision_raw_cells"):
            raw = extra.get(key)
            if isinstance(raw, (list, tuple)):
                parts.extend(str(c or "") for c in raw[:12])
        parts.append(str(item.get("product_name") or ""))
    return " ".join(parts)


def item_chrome_looks_like_sale_and_stock_analysis_grid(item: Dict[str, Any]) -> bool:
    """Per-row chrome check used to block sales_qty→sales_value parking."""
    if not isinstance(item, dict):
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    parts: List[str] = [str(item.get("product_name") or "")]
    for key in ("vision_column_headers", "vision_raw_cells"):
        raw = extra.get(key) if isinstance(extra, dict) else None
        if isinstance(raw, (list, tuple)):
            parts.extend(str(c or "") for c in raw[:12])
    blob = " ".join(parts)
    if re.search(r"sale\s*\*|sale\s*approx|purchase\s*fre|\bothers\b", blob, re.I):
        return True
    if str(extra.get("layout") or "") == _LAYOUT:
        return True
    return False


def _result_headers(result: Dict[str, Any]) -> List[str]:
    # Prefer a Vision data row that is actually the printed header band.
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        cells = extra.get("vision_raw_cells")
        if isinstance(cells, (list, tuple)) and _cells_look_like_header_row(cells):
            return [str(c or "").strip() for c in cells if str(c or "").strip()]
    # Prefer item headers that still say Sale*/Purchase over rewritten Receipt map.
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        raw = (item.get("extra") or {}).get("vision_column_headers")
        if not isinstance(raw, (list, tuple)) or not raw:
            continue
        headers = [str(h or "") for h in raw]
        blob = " ".join(headers)
        if re.search(r"sale\s*\*|sale\s*approx|purchase\s*fre", blob, re.I):
            return headers
        if re.search(r"\bpurchase\b", blob, re.I) and re.search(
            r"\bopening\b", blob, re.I
        ):
            return headers
    extra = ((result.get("totals") or {}).get("extra") or {})
    column_map = extra.get("column_map") or []
    headers: List[str] = []
    if isinstance(column_map, list):
        for col in column_map:
            if isinstance(col, dict) and str(col.get("header_text") or "").strip():
                headers.append(str(col.get("header_text")))
    if headers:
        return headers
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        raw = (item.get("extra") or {}).get("vision_column_headers")
        if isinstance(raw, (list, tuple)) and raw:
            return [str(h or "") for h in raw]
    return []


def result_matches_sale_and_stock_analysis_grid(result: Dict[str, Any]) -> bool:
    if not isinstance(result, dict) or not sale_and_stock_analysis_grid_enabled():
        return False
    extra = ((result.get("totals") or {}).get("extra") or {})
    if str(extra.get("layout") or "") == _LAYOUT:
        return True
    if extra.get("sale_and_stock_analysis_grid"):
        return True
    headers = _result_headers(result)
    if headers_look_like_sale_and_stock_analysis_grid(headers):
        return True
    chrome = _raw_chrome_blob(result)
    if text_looks_like_sale_and_stock_analysis_grid(chrome):
        return True
    # Collapsed Vision read still keeps Sale* Approx on the header data row.
    if re.search(r"sale\s*\*\s*approx|sale\s*approx", chrome, re.I) and re.search(
        r"\bopening\b", chrome, re.I
    ):
        return True
    if re.search(r"item\s*name", chrome, re.I) and re.search(
        r"sale\s*\*", chrome, re.I
    ):
        return True
    title = str(result.get("report_title") or "")
    blob = " ".join([title, " ".join(headers)])
    return text_looks_like_sale_and_stock_analysis_grid(blob)


def _norm_name(value: Any) -> str:
    text = str(value or "").upper().replace("’", "'")
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_pack(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def restore_clipped_leading_name(name: Any, pack: Any) -> Optional[str]:
    """Restore a missing 1–3 character prefix when pack matches one catalog row.

    Returns None when the visible name should be kept.
    """
    observed = _norm_name(name)
    pack_key = _norm_pack(pack)
    if len(observed) < 4 or not pack_key:
        return None
    for full, packs in _NAME_PACKS:
        if pack_key not in packs:
            continue
        if _norm_name(full) == observed:
            return None

    def _hits(needle: str) -> List[str]:
        found: List[str] = []
        if len(needle) < 4:
            return found
        for full, packs in _NAME_PACKS:
            if pack_key not in packs:
                continue
            catalog = _norm_name(full)
            gap = len(catalog) - len(needle)
            if catalog.endswith(needle) and 1 <= gap <= 3:
                found.append(full)
        return found

    direct = _hits(observed)
    if len(direct) == 1:
        return direct[0]
    if direct:
        return None
    if observed and observed[0].isalpha():
        dropped = _hits(observed[1:].strip())
        if len(dropped) == 1:
            return dropped[0]
    return None


def _header_role(text: Any) -> Optional[str]:
    raw = str(text or "").lower().replace("*", " ")
    norm = re.sub(r"[^a-z0-9]+", " ", raw).strip()
    if not norm:
        return None
    if re.search(r"\bval", norm):
        return None
    if "purchase" in norm and re.search(r"\bfre", norm):
        return "free_in"
    if "purchase" in norm and re.search(r"\bre", norm):
        return "purchase_return"
    if re.search(r"\bsale", norm) and "free" in norm:
        return "free_out"
    if re.search(r"\bsale", norm) and "ret" in norm:
        return "sales_return"
    # Wrapped second line under Sale* — not its own quantity column.
    if norm in {
        "appro",
        "approved",
        "approve",
        "approx",
        "approximate",
        "approximation",
    } or norm.startswith("appro"):
        return "ignore"
    if re.search(r"\bsale", norm):
        return "sales"
    if "opening" in norm or norm in {"open", "op"}:
        return "opening"
    # Generic Vision often rewrites Purchase→Receipt / Sale*→Sales on this grid.
    if norm in {"receipt", "receipts", "rcpt", "rcpts", "recd", "received"}:
        return "purchase"
    if "purchase" in norm or norm in {"pur", "purch"}:
        return "purchase"
    if "closing" in norm or norm.startswith("clos"):
        return "closing"
    if norm.startswith("other"):
        return "others"
    if norm in {"pack", "packing", "pk"} or norm.startswith("pack"):
        return "pack"
    if "item" in norm or "product" in norm or norm in {"name", "m on"}:
        return "name"
    return None


def _effective_cell_width(cells: Sequence[Any]) -> int:
    """Last non-empty index + 1. Trailing Vision None pads do not widen the spine."""
    last = -1
    for idx, cell in enumerate(cells or []):
        if cell in (None, ""):
            continue
        if str(cell).strip().lower() in _DASH:
            last = idx
            continue
        last = idx
    return last + 1


def _sale_star_cell_value(cells: Sequence[Any]) -> Any:
    """Sale* cell for collapsed (idx 4) or full 10/11-col (idx 5/6) spines."""
    if not isinstance(cells, (list, tuple)) or len(cells) < 5:
        return None
    width = _effective_cell_width(cells)
    if width <= 8:
        return cells[4] if len(cells) > 4 else None
    if width >= 11:
        return cells[6] if len(cells) > 6 else None
    return cells[5] if len(cells) > 5 else None


_HEADER_PRODUCT_NAMES = {
    "item name",
    "itemname",
    "item",
    "product name",
    "product",
    "pack",
    "packing",
    "opening",
    "purchase",
    "purchase free",
    "purchase return",
    "sale",
    "sale approx",
    "sale approved",
    "sale free",
    "sale return",
    "others",
    "closing",
}


def _is_header_product_name(name: Any) -> bool:
    """True when Vision emitted a column label as a fake product row."""
    text = str(name or "").strip().lower()
    if not text:
        return False
    norm = re.sub(r"[^a-z0-9]+", " ", text).strip()
    if norm in _HEADER_PRODUCT_NAMES:
        return True
    if re.fullmatch(r"sale\s*\*?\s*(?:approx|appro|approved)?", norm):
        return True
    return False


def _footer_looks_like_money(values: Dict[str, float]) -> bool:
    """True when Total/Grand Total cells are rupee-scale, not line qty sums."""
    if not values:
        return False
    nums = [float(v) for v in values.values() if v is not None]
    if not nums:
        return False
    decimal_hits = sum(1 for n in nums if abs(n - int(n)) > 0.001)
    large_decimal = any(abs(n) >= 1000 and abs(n - int(n)) > 0.001 for n in nums)
    return decimal_hits >= 2 or large_decimal


def _role_index(headers: Sequence[Any]) -> Dict[str, int]:
    roles: Dict[str, int] = {}
    for idx, header in enumerate(headers):
        role = _header_role(header)
        if not role or role == "ignore" or role in roles:
            continue
        roles[role] = idx
    needed = {"opening", "purchase", "sales", "closing"}
    if not needed.issubset(roles):
        return {}
    return roles


def _cell_list(item: Dict[str, Any], width: int) -> List[Any]:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    raw = extra.get("vision_raw_cells")
    if isinstance(raw, (list, tuple)) and raw:
        cells = list(raw)
    else:
        physical = extra.get("physical_cells")
        cells = [None] * width
        if isinstance(physical, dict):
            for key, value in physical.items():
                try:
                    idx = int(key)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < width:
                    cells[idx] = value
                elif idx >= width:
                    cells.extend([None] * (idx + 1 - len(cells)))
                    cells[idx] = value
    if len(cells) < width:
        cells.extend([None] * (width - len(cells)))
    return cells


def _parse_cell(value: Any) -> Tuple[str, Optional[float]]:
    """Return ('empty'|'qty'|'money', number)."""
    if value is None or isinstance(value, bool):
        return "empty", None
    if isinstance(value, (int, float)):
        number = float(value)
        if abs(number - int(number)) > 0.001 and abs(number) >= 1000:
            return "money", number
        return "qty", number
    text = str(value).strip()
    if text.lower() in _DASH:
        return "empty", None
    cleaned = text.replace(",", "").replace(" ", "")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return "empty", None
    number = float(cleaned)
    if abs(number - int(number)) > 0.001 and abs(number) >= 1000:
        return "money", number
    return "qty", number


def _is_footer_name(name: Any) -> bool:
    text = str(name or "").strip()
    if not text:
        return False
    if re.match(
        r"(?i)^\s*(?:grand\s+|sub\s+|net\s+)?tot(?:al)?\b",
        text,
    ):
        return True
    if re.match(r"(?i)^\s*(?:tal|rand\s*total|and\s*total)\b", text):
        return True
    if re.search(r"(?i)\(\s*HM\d+\s*\)\s*$", text) and re.search(
        r"(?i)tal|total|grand", text
    ):
        return True
    if re.fullmatch(r"(?i)and(?:\s*\([^)]*\))?", text):
        return True
    if re.match(r"(?i)^vision\s*:?\s*HM\d+\s*$", text):
        return True
    if re.fullmatch(r"(?i)HM\d+", text):
        return True
    return False


def _set_qty(item: Dict[str, Any], field: str, number: Optional[float]) -> None:
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    # Never wipe a printed/OCR-recovered qty with a blank Vision cell.
    if number is None and fs.get(field) == "printed":
        if field in {
            "opening_qty",
            "sales_qty",
            "closing_qty",
            "purchase_qty",
            "receipts_qty",
            "purchase_return_qty",
            "sales_return_qty",
        }:
            if item.get(field) not in (None, ""):
                return
        elif extra.get(field) not in (None, ""):
            return
    if field in {"opening_qty", "sales_qty", "closing_qty", "purchase_qty", "receipts_qty"}:
        item[field] = number
    else:
        extra[field] = number
        if field in {
            "purchase_return_qty",
            "sales_return_qty",
        }:
            item[field] = number
    fs[field] = "printed" if number is not None else "missing"


def _reslot_item(item: Dict[str, Any], roles: Dict[str, int], headers: Sequence[Any]) -> bool:
    cells = _cell_list(item, len(headers))
    if not any(cells):
        return False
    money_hits = 0
    parsed: Dict[str, Tuple[str, Optional[float]]] = {}
    for role, idx in roles.items():
        if idx >= len(cells):
            parsed[role] = ("empty", None)
            continue
        kind, number = _parse_cell(cells[idx])
        parsed[role] = (kind, number)
        if kind == "money":
            money_hits += 1
    name = item.get("product_name")
    if roles.get("name") is not None:
        raw_name = cells[roles["name"]]
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
    if _is_footer_name(name) or money_hits >= 3:
        item["_grid_drop"] = True
        # Footer rows mix large rupees with small decimals (Sale Free 408.40)
        # and printed zeros. Keep every numeric role; do not invent values.
        footer_vals: Dict[str, float] = {}
        for role, (kind, number) in parsed.items():
            if role in {"name", "pack"} or number is None:
                continue
            if kind in {"money", "qty"}:
                footer_vals[role] = float(number)
        if footer_vals:
            item["_grid_money"] = footer_vals
        return True
    if roles.get("name") is not None and isinstance(name, str) and name.strip():
        item["product_name"] = name.strip()
    if roles.get("pack") is not None:
        pack_cell = cells[roles["pack"]]
        if isinstance(pack_cell, str) and pack_cell.strip():
            item["packing"] = pack_cell.strip()

    def _qty(role: str) -> Optional[float]:
        kind, number = parsed.get(role, ("empty", None))
        if kind == "qty":
            return number
        return None

    opening = _qty("opening")
    purchase = _qty("purchase")
    sales = _qty("sales")
    closing = _qty("closing")
    _set_qty(item, "opening_qty", opening)
    _set_qty(item, "purchase_qty", purchase)
    _set_qty(item, "receipts_qty", purchase)
    _set_qty(item, "sales_qty", sales)
    _set_qty(item, "closing_qty", closing)
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    if _qty("free_in") is not None or "free_in" in roles:
        free_in = _qty("free_in")
        # Do not wipe OCR-printed Purchase Free with a blank Vision cell.
        if free_in is not None or fs.get("free_in_qty") != "printed":
            # Purchase Free only — do not park it in free_out/sample aliases.
            extra["free_in_qty"] = free_in
            extra["purchase_free_qty"] = free_in
            fs["free_in_qty"] = "printed" if free_in is not None else "missing"
            fs["purchase_free_qty"] = fs["free_in_qty"]
    if _qty("free_out") is not None or "free_out" in roles:
        free_out = _qty("free_out")
        if free_out is not None or fs.get("sale_free_qty") != "printed":
            # Sale Free belongs in sales_free aliases. Do NOT write free_out_qty:
            # reconciliation treats free_out_qty as SAMPLE and would double-count.
            extra["sale_free_qty"] = free_out
            extra["sales_free_qty"] = free_out
            fs["sale_free_qty"] = "printed" if free_out is not None else "missing"
            fs["sales_free_qty"] = fs["sale_free_qty"]
    if "purchase_return" in roles:
        _set_qty(item, "purchase_return_qty", _qty("purchase_return"))
    if "sales_return" in roles:
        _set_qty(item, "sales_return_qty", _qty("sales_return"))
    if "others" in roles:
        others = _qty("others")
        if others is not None or fs.get("others_qty") != "printed":
            # Signed Others stays on others_qty only. Never copy into
            # other_outward_qty — that alias is read as free_out and cancels Others.
            extra["others_qty"] = others
            fs["others_qty"] = "printed" if others is not None else "missing"
    flags = list(extra.get("flags") or [])
    if "SALE_AND_STOCK_ANALYSIS_GRID_RESLOT" not in flags:
        flags.append("SALE_AND_STOCK_ANALYSIS_GRID_RESLOT")
    extra["flags"] = flags
    extra["layout"] = _LAYOUT
    extra["stock_identity_kind"] = "item_pack_free_return"
    return True


def _restore_names(items: Sequence[Dict[str, Any]]) -> int:
    restored = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        fixed = restore_clipped_leading_name(
            item.get("product_name"), item.get("packing")
        )
        if not fixed:
            continue
        item["product_name"] = fixed
        extra = item.setdefault("extra", {})
        if isinstance(extra, dict):
            extra["name_source"] = "clipped_leading_char"
        restored += 1
    return restored


def ssa_dump_result_is_sale_and_stock_analysis_misfile(
    result: Optional[Dict[str, Any]],
) -> bool:
    """SSA Opening/Receipt/Issue read of a SALE AND STOCK ANALYSIS phone grid.

    Opening is wiped and Sale* sits in receipts, but 0 + receipts − 0 still
    equals closing, so the dump path treats the sheet as valid. Real SSA
    sheets titled STOCK & SALES ANALYSIS, and reads that kept Opening and
    Sale*, do not match.
    """
    if not sale_and_stock_analysis_grid_enabled():
        return False
    if not isinstance(result, dict):
        return False
    title = str(result.get("report_title") or "")
    if not re.search(r"SALE\s+(?:AND|&)\s+STOCK\s+ANALYSIS", title, re.I):
        return False
    dump_hits = 0
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        try:
            if abs(float(extra.get("dump_qty") or 0)) > 0.05:
                dump_hits += 1
        except (TypeError, ValueError):
            continue
    if dump_hits >= 2:
        return False
    return opening_sale_receipt_failure(result)


def opening_sale_receipt_failure(result: Dict[str, Any]) -> bool:
    """#26989 signature: openings and sales wiped, Sale parked in receipts."""
    items = [
        i
        for i in (result.get("line_items") or [])
        if isinstance(i, dict)
        and not _is_footer_name(i.get("product_name"))
        and not _is_header_product_name(i.get("product_name"))
    ]
    if len(items) < 5:
        return False
    open_zero = 0
    sale_zero = 0
    receipt_hit = 0
    for item in items:
        try:
            opening = float(item.get("opening_qty") or 0)
        except (TypeError, ValueError):
            opening = 0.0
        try:
            sales = float(item.get("sales_qty") or 0)
        except (TypeError, ValueError):
            sales = 0.0
        try:
            receipts = float(item.get("receipts_qty") or item.get("purchase_qty") or 0)
        except (TypeError, ValueError):
            receipts = 0.0
        if abs(opening) < 0.01:
            open_zero += 1
        if abs(sales) < 0.01:
            sale_zero += 1
        if receipts > 0.01:
            receipt_hit += 1
    return (
        open_zero / len(items) >= 0.8
        and sale_zero / len(items) >= 0.8
        and receipt_hit >= 3
    )


def _sales_parked_in_value_count(result: Dict[str, Any]) -> int:
    count = 0
    for item in result.get("line_items") or []:
        if not isinstance(item, dict) or _is_footer_name(item.get("product_name")):
            continue
        if _is_header_product_name(item.get("product_name")):
            continue
        try:
            sq = float(item.get("sales_qty") or 0)
        except (TypeError, ValueError):
            sq = 0.0
        try:
            sv = float(item.get("sales_value") or 0)
        except (TypeError, ValueError):
            sv = 0.0
        flags = list((item.get("extra") or {}).get("flags") or [])
        if "SALES_VALUE_PARKED_IN_QTY" in flags or (
            abs(sq) < 0.01 and abs(sv) >= 1.0 and abs(sv - int(sv)) <= 0.001
        ):
            count += 1
    return count


def _collapsed_sale_star_columns(result: Dict[str, Any]) -> bool:
    """True when Sale* Approx chrome exists but Free/Return/Others never appear."""
    chrome = _raw_chrome_blob(result)
    if not re.search(r"sale\s*\*|sale\s*approx|item\s*name", chrome, re.I):
        return False
    has_adj_header = bool(
        re.search(r"purchase\s*fre|sale\s*fre|sale\s*ret|\bothers\b", chrome, re.I)
    )
    # Header row may list only 6 labels while the sheet has 10 — still collapsed.
    non_null_widths: List[int] = []
    for item in result.get("line_items") or []:
        if not isinstance(item, dict) or _is_footer_name(item.get("product_name")):
            continue
        if _is_header_product_name(item.get("product_name")):
            continue
        cells = (item.get("extra") or {}).get("vision_raw_cells")
        if not isinstance(cells, (list, tuple)):
            continue
        non_null_widths.append(sum(1 for c in cells if c not in (None, "", "-")))
    if not non_null_widths:
        return False
    median = sorted(non_null_widths)[len(non_null_widths) // 2]
    if median <= 6 and not has_adj_header:
        return True
    if median <= 6 and re.search(r"sale\s*\*\s*approx", chrome, re.I):
        # Approx header present but adjustment columns never filled.
        return True
    return False


def grid_column_or_sales_failure(result: Dict[str, Any]) -> bool:
    """Retry when Sale* was parked into sales_value or columns collapsed."""
    if opening_sale_receipt_failure(result):
        return True
    if _sales_parked_in_value_count(result) >= 2:
        return True
    if _collapsed_sale_star_columns(result):
        return True
    # Open+Close printed but Sale* blank on several rows (SHALLAKI-style).
    miss = 0
    for item in result.get("line_items") or []:
        if not isinstance(item, dict) or _is_footer_name(item.get("product_name")):
            continue
        if _is_header_product_name(item.get("product_name")):
            continue
        try:
            opening = float(item.get("opening_qty") or 0)
            closing = float(item.get("closing_qty") or 0)
            sales = float(item.get("sales_qty") or 0)
        except (TypeError, ValueError):
            continue
        if abs(opening) > 0.01 and abs(closing) > 0.01 and abs(sales) < 0.01:
            if abs(opening - closing) > 0.01:
                miss += 1
    return miss >= 3


def grid_needs_prompt_retry(
    result: Dict[str, Any],
    *,
    used_dedicated_prompt: bool,
    calls: int,
    budget: int,
) -> bool:
    if calls >= budget:
        return False
    if not result_matches_sale_and_stock_analysis_grid(result):
        return False
    # Collapse / sales_value park warrants a second Vision pass even after the
    # dedicated prompt was already used once.
    park_or_collapse = (
        _sales_parked_in_value_count(result) >= 2
        or _collapsed_sale_star_columns(result)
    )
    if park_or_collapse:
        return True
    if used_dedicated_prompt:
        return False
    return opening_sale_receipt_failure(result)


def prefer_grid_read(current: Dict[str, Any], retry: Dict[str, Any]) -> bool:
    """Keep the dedicated reread when it clears park/collapse/failure."""
    if not isinstance(retry, dict) or not retry.get("line_items"):
        return False
    if grid_column_or_sales_failure(retry) and not grid_column_or_sales_failure(current):
        return False
    if not grid_column_or_sales_failure(retry) and grid_column_or_sales_failure(current):
        return True
    # Prefer more populated Sale* cells.
    def _sale_hits(res: Dict[str, Any]) -> int:
        hits = 0
        for item in res.get("line_items") or []:
            if not isinstance(item, dict):
                continue
            try:
                if abs(float(item.get("sales_qty") or 0)) > 0.01:
                    hits += 1
            except (TypeError, ValueError):
                continue
        return hits

    if _sale_hits(retry) > _sale_hits(current):
        return True
    if opening_sale_receipt_failure(retry):
        return False
    return opening_sale_receipt_failure(current)


def _unpark_sales_qty_from_value(item: Dict[str, Any]) -> bool:
    """Move whole Sale* qtys out of sales_value on this qty-only grid.

    Distinguishes SALES_VALUE_PARKED_IN_QTY (Sale* qty mislabeled as money)
    from SALES_VALUE_PARKED_IN_CLOSING (closing qty parked in sales_value).
    """
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    try:
        sq = item.get("sales_qty")
        sq_f = float(sq) if sq not in (None, "") else 0.0
    except (TypeError, ValueError):
        sq_f = 0.0
    try:
        sv = item.get("sales_value")
        sv_f = float(sv) if sv not in (None, "") else None
    except (TypeError, ValueError):
        sv_f = None
    try:
        cq = item.get("closing_qty")
        cq_f = float(cq) if cq not in (None, "") else 0.0
    except (TypeError, ValueError):
        cq_f = 0.0
    flags = list(extra.get("flags") or [])
    if sv_f is None or abs(sv_f) < 0.01:
        return False
    # Qty-only lines: whole numbers only.
    if abs(sv_f - int(sv_f)) > 0.001:
        return False

    changed = False
    if "SALES_VALUE_PARKED_IN_CLOSING" in flags and abs(cq_f) < 0.01:
        item["closing_qty"] = float(sv_f)
        item["sales_value"] = None
        fs["closing_qty"] = "printed"
        fs["sales_value"] = "missing"
        changed = True
    elif "SALES_VALUE_PARKED_IN_QTY" in flags or (
        abs(sq_f) < 0.01 and "SALES_VALUE_PARKED_IN_CLOSING" not in flags
    ):
        # Confirm against raw Sale* cell when present.
        cells = extra.get("vision_raw_cells")
        sale_cell_ok = True
        if isinstance(cells, (list, tuple)) and len(cells) >= 5:
            # Collapsed spine: idx 4 is Sale*; full 10/11-col uses Sale* near end.
            # Ignore trailing None pads when choosing the index.
            raw_sale = _sale_star_cell_value(cells)
            kind, number = _parse_cell(raw_sale)
            if kind == "qty" and number is not None:
                sale_cell_ok = abs(float(number) - float(sv_f)) <= 0.01
            elif raw_sale not in (None, "", "-") and str(raw_sale).strip().lower() not in _DASH:
                sale_cell_ok = False
            else:
                # Blank Sale* cell — do not invent from a parked closing/money.
                sale_cell_ok = "SALES_VALUE_PARKED_IN_QTY" in flags
        if sale_cell_ok and abs(sq_f) < 0.01:
            item["sales_qty"] = float(sv_f)
            item["sales_value"] = None
            fs["sales_qty"] = "printed"
            fs["sales_value"] = "missing"
            changed = True

    if not changed:
        return False
    if "SALE_AND_STOCK_ANALYSIS_GRID_UNPARK_SALES" not in flags:
        flags.append("SALE_AND_STOCK_ANALYSIS_GRID_UNPARK_SALES")
    flags = [
        f
        for f in flags
        if f
        not in {
            "SALES_VALUE_PARKED_IN_QTY",
            "SALES_VALUE_PARKED_IN_CLOSING",
        }
    ]
    extra["flags"] = flags
    return True


def _sum_sales(items: Sequence[Dict[str, Any]]) -> float:
    total = 0.0
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            total += float(item.get("sales_qty") or 0)
        except (TypeError, ValueError):
            continue
    return total


def _clear_qty_only_line_money(item: Dict[str, Any]) -> bool:
    """Strip non-printed line money on this qty-only grid (zeros + Sale* parks)."""
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    changed = False
    for field in ("sales_value", "closing_value", "opening_value", "purchase_value"):
        val = item.get(field)
        if val in (None, ""):
            if fs.get(field) != "missing":
                fs[field] = "missing"
                changed = True
            continue
        try:
            number = float(val)
        except (TypeError, ValueError):
            continue
        # Zeros and whole qty-shaped leftovers are not line money here.
        if abs(number) < 0.001 or abs(number - int(number)) <= 0.001:
            item[field] = None
            fs[field] = "missing"
            changed = True
    if changed:
        flags = list(extra.get("flags") or [])
        if "SALE_AND_STOCK_ANALYSIS_GRID_CLEAR_LINE_MONEY" not in flags:
            flags.append("SALE_AND_STOCK_ANALYSIS_GRID_CLEAR_LINE_MONEY")
        extra["flags"] = flags
    return changed


def _fallback_headers_from_width(width: int) -> List[str]:
    """Canonical headers when Vision collapsed or rewrote the band."""
    if width >= 11:
        return [
            "Item Name",
            "Pack",
            "Opening",
            "Purchase",
            "Purchase Free",
            "Purchase Return",
            "Sale*",
            "Sale Free",
            "Sale Return",
            "Others",
            "Closing",
        ]
    if width >= 10:
        return [
            "Item Name",
            "Pack",
            "Opening",
            "Purchase",
            "Purchase Free",
            "Sale* Approx",
            "Sale Free",
            "Sale Return",
            "Others",
            "Closing",
        ]
    # Collapsed qty spine Vision often emits.
    return [
        "Item Name",
        "Pack",
        "Opening",
        "Purchase",
        "Sale* Approx",
        "Closing",
    ]


def _absorb_vision_total_rows(result: Dict[str, Any]) -> Dict[str, float]:
    """Peel money from vision_table_total_rows without inventing values."""
    extra = ((result.get("totals") or {}).get("extra") or {})
    rows = extra.get("vision_table_total_rows") or []
    out: Dict[str, float] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("product_name") or "")
        if not _is_footer_name(name):
            continue
        mapping = (
            ("opening", "opening_qty"),
            ("purchase", "receipts_qty"),
            ("sales", "sales_qty"),
            ("closing", "closing_qty"),
            ("free_out", "sale_free_qty"),
            ("sales_return", "sales_return_qty"),
            ("others", "others_qty"),
            ("free_in", "free_in_qty"),
        )
        for role, key in mapping:
            if role in out:
                continue
            val = row.get(key)
            if val is None and key == "receipts_qty":
                val = row.get("purchase_qty")
            try:
                number = float(val) if val not in (None, "") else None
            except (TypeError, ValueError):
                number = None
            if number is None:
                continue
            out[role] = number
        # Extra money sometimes only on sales_value of the total row.
        if "sales" not in out:
            try:
                sv = float(row.get("sales_value")) if row.get("sales_value") not in (None, "") else None
            except (TypeError, ValueError):
                sv = None
            if sv is not None and abs(sv) > 0.01:
                out["sales"] = sv
    return out


def apply_sale_and_stock_analysis_grid(result: Dict[str, Any]) -> Dict[str, Any]:
    """Re-slot printed Sale* / Opening / Closing cells for this layout only.

    Returns the same object unchanged when the detector does not match.
    """
    if not result_matches_sale_and_stock_analysis_grid(result):
        return result
    headers = _result_headers(result)
    roles = _role_index(headers)
    if not roles:
        # Vision rewrote headers to Receipt/Sales — recover from effective width.
        width = 6
        for item in result.get("line_items") or []:
            if not isinstance(item, dict):
                continue
            cells = (item.get("extra") or {}).get("vision_raw_cells")
            if isinstance(cells, (list, tuple)) and len(cells) >= 5:
                width = max(width, _effective_cell_width(cells))
        headers = _fallback_headers_from_width(width)
        roles = _role_index(headers)
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    kept: List[Dict[str, Any]] = []
    footer_money: Dict[str, float] = {}
    footer_rows: List[Dict[str, Any]] = []
    reslotted = 0
    dropped_headers = 0
    unparked = 0
    for item in items:
        if _is_header_product_name(item.get("product_name")):
            dropped_headers += 1
            continue
        # Also drop when raw cells are the header band but name was rewritten.
        raw_cells = (item.get("extra") or {}).get("vision_raw_cells")
        if isinstance(raw_cells, (list, tuple)) and _cells_look_like_header_row(raw_cells):
            dropped_headers += 1
            continue
        if _unpark_sales_qty_from_value(item):
            unparked += 1
        if roles:
            _reslot_item(item, roles, headers)
        if item.pop("_grid_drop", False) or _is_footer_name(item.get("product_name")):
            money = item.pop("_grid_money", None) or {}
            row_vals: Dict[str, float] = {}
            if isinstance(money, dict):
                for role, number in money.items():
                    row_vals[role] = float(number)
                    footer_money.setdefault(role, float(number))
            footer_rows.append(
                {
                    "label": str(item.get("product_name") or "").strip(),
                    "values": row_vals,
                }
            )
            continue
        item.pop("_grid_money", None)
        # Keep duplicate product names as separate physical rows.
        kept.append(item)
        if "SALE_AND_STOCK_ANALYSIS_GRID_RESLOT" in list(
            (item.get("extra") or {}).get("flags") or []
        ):
            reslotted += 1
    restored = _restore_names(kept)
    result["line_items"] = kept
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        totals = {}
        result["totals"] = totals
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra
    # Qty-only movement grid: clear leftover sales_value copies so the
    # universal money guard and financial footer checks cannot re-park Sale*.
    money_cleared = 0
    for item in kept:
        if _clear_qty_only_line_money(item):
            money_cleared += 1
    sales_sum = _sum_sales(kept)
    # Line Sale* qty sum only — never replace with footer money/qty.
    totals["sales_qty"] = sales_sum
    extra["sales_qty"] = sales_sum
    extra["line_sales_qty_sum"] = sales_sum
    extra["layout"] = _LAYOUT
    # Identity uses free_in / sales_free / sales_return / signed others.
    extra["stock_identity_kind"] = "item_pack_free_return"
    extra["sale_and_stock_analysis_grid"] = True
    # No per-line rupee columns — only footer Total/Grand Total money.
    extra["qty_only"] = True
    extra["no_sales_value"] = True
    # Merge Vision-peeled Total/Grand Total money when line peel missed columns.
    for role, number in _absorb_vision_total_rows(result).items():
        footer_money.setdefault(role, float(number))
    if footer_rows:
        extra["footer_rows"] = footer_rows
    money_footer = _footer_looks_like_money(footer_money)
    if footer_money:
        if money_footer:
            # Rupee Total / Grand Total — store as values, not qty fields.
            if footer_money.get("sales") is not None and totals.get("sales_value") is None:
                totals["sales_value"] = footer_money["sales"]
            if (
                footer_money.get("closing") is not None
                and totals.get("closing_value") is None
            ):
                totals["closing_value"] = footer_money["closing"]
            if (
                footer_money.get("opening") is not None
                and extra.get("opening_value") is None
            ):
                extra["opening_value"] = footer_money["opening"]
            if (
                footer_money.get("purchase") is not None
                and extra.get("purchase_value") is None
            ):
                extra["purchase_value"] = footer_money["purchase"]
            _footer_extra_keys = (
                ("free_in", "purchase_free_value"),
                ("free_out", "sale_free_value"),
                ("purchase_return", "purchase_return_value"),
                ("sales_return", "sales_return_value"),
                ("others", "others_value"),
            )
            for role, key in _footer_extra_keys:
                if footer_money.get(role) is not None and extra.get(key) is None:
                    extra[key] = footer_money[role]
            extra["footer_money"] = dict(footer_money)
            extra["footer_totals_are_value"] = True
            # Do not validate money footers against line qty sums.
            extra["skip_footer_vs_line_qty_check"] = True
            extra["footer_financial_complete"] = True
            extra["footer_financial_source"] = "sale_and_stock_analysis_grid_footer"
        else:
            # Integer qty footers stay in footer_qty_totals — never sales_value.
            extra["footer_qty_totals"] = dict(footer_money)
            extra["footer_totals_are_value"] = False
        extra["total_row_source"] = "sale_and_stock_analysis_grid_footer"
    logger.info(
        "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=apply rows=%s "
        "reslotted=%s names_restored=%s header_rows_dropped=%s "
        "sales_unparked=%s money_cleared=%s sales_qty=%s footer_keys=%s "
        "money_footer=%s",
        _LAYOUT,
        len(kept),
        reslotted,
        restored,
        dropped_headers,
        unparked,
        money_cleared,
        sales_sum,
        sorted(footer_money.keys()),
        money_footer,
    )
    return result


def _parse_money_sequence(text: str) -> List[float]:
    found: List[float] = []
    for match in re.finditer(r"-?\d+(?:\.\d+)?", text or ""):
        try:
            found.append(float(match.group(0).replace(",", "")))
        except ValueError:
            continue
    return found


_QTY_SLOT_KEYS_9 = (
    "opening_qty",
    "purchase_qty",
    "free_in_qty",
    "purchase_return_qty",
    "sales_qty",
    "sale_free_qty",
    "sales_return_qty",
    "others_qty",
    "closing_qty",
)
_QTY_SLOT_KEYS_8 = (
    "opening_qty",
    "purchase_qty",
    "free_in_qty",
    "sales_qty",
    "sale_free_qty",
    "sales_return_qty",
    "others_qty",
    "closing_qty",
)
_QTY_SLOT_KEYS_6 = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "sales_return_qty",
    "others_qty",
    "closing_qty",
)


def _ocr_page_row_lines(image_bytes: bytes) -> List[Dict[str, Any]]:
    """Group Tesseract words into y-banded rows with left-ordered tokens."""
    try:
        import io

        import pytesseract
        from PIL import Image, ImageEnhance, ImageOps
    except Exception:
        return []
    try:
        img = Image.open(io.BytesIO(image_bytes))
        data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    except Exception:
        logger.info(
            "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=ocr_rows status=fail",
            _LAYOUT,
        )
        return []
    n = len(data.get("text") or [])
    buckets: Dict[int, List[Tuple[int, str]]] = {}
    for i in range(n):
        text = str(data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data.get("conf", [0])[i])
        except (TypeError, ValueError, IndexError):
            conf = -1.0
        if conf < 0:
            continue
        try:
            top = int(data["top"][i])
            left = int(data["left"][i])
        except (TypeError, ValueError, IndexError):
            continue
        key = None
        for existing in buckets:
            if abs(existing - top) <= 12:
                key = existing
                break
        if key is None:
            key = top
            buckets[key] = []
        buckets[key].append((left, text))
    rows: List[Dict[str, Any]] = []
    width, height = img.size

    def _digit_n(blob: str) -> int:
        return len(re.findall(r"-?\d+(?:\.\d+)?", blob or ""))

    for top in sorted(buckets):
        toks = [t for _, t in sorted(buckets[top], key=lambda pair: pair[0])]
        line = " ".join(toks)
        band_text = line
        # Hi-res only for product-like bands (name + digits). Skip chrome/totals.
        looks_product = bool(
            re.search(r"[A-Za-z]{3,}", line)
            and _digit_n(line) >= 1
            and not re.search(r"(?i)\bgrand\s*total\b|\btotal\s*\(?\s*hm", line)
        )
        if looks_product:
            try:
                y0 = max(0, int(top) - 4)
                y1 = min(height, int(top) + 22)
                crop = img.crop((0, y0, width, y1))
                scale = 4
                crop = crop.resize(
                    (max(1, crop.size[0] * scale), max(1, crop.size[1] * scale))
                )
                gray = ImageOps.grayscale(crop)
                gray = ImageEnhance.Contrast(gray).enhance(2.0)
                hi = pytesseract.image_to_string(gray, config="--psm 6") or ""
                hi = " ".join(hi.split())
                if hi.strip() and _digit_n(hi) >= _digit_n(line):
                    band_text = hi
                    if toks and not re.search(re.escape(toks[0]), band_text, re.I):
                        band_text = f"{line} {band_text}"
            except Exception:
                band_text = line
        rows.append({"y": top, "text": band_text, "tokens": toks})
    return rows


def _qty_tokens_from_ocr_line(line: str, product_name: str) -> List[Optional[float]]:
    """Extract opening…closing qty tokens after the product name on one OCR line.

    Dashes / blank placeholders become None (missing), never 0.
    """
    text = str(line or "")
    name = str(product_name or "").strip()
    if name:
        # Prefer cut after the visible product name (handles leading row #).
        upper = text.upper()
        needle = name.upper()
        idx = upper.find(needle)
        if idx >= 0:
            text = text[idx + len(name) :]
        else:
            # Fuzzy: last alphanumeric chunk of the name.
            parts = [p for p in re.split(r"\s+", needle) if len(p) >= 4]
            for part in reversed(parts):
                idx = upper.find(part)
                if idx >= 0:
                    text = text[idx + len(part) :]
                    break
    # Drop pack-like tokens (60'S, 60°S, 200ML, 1OOML OCR) before qty stream.
    text = re.sub(
        r"(?i)\b\d+(?:[O0]\d*)?\s*(?:ML|GM|MG)\b",
        " ",
        text,
    )
    text = re.sub(
        r"(?i)\b\d+\s*[°º]?['’]?S\b",
        " ",
        text,
    )
    text = re.sub(r"(?i)\b\d+\s*°\s*C\b", " ", text)
    tokens: List[Optional[float]] = []
    for match in re.finditer(
        r"(?i)(-?\d+(?:\.\d+)?)|(-+|—+|–+|\.|:|;)",
        text,
    ):
        if match.group(1) is not None:
            try:
                tokens.append(float(match.group(1).replace(",", "")))
            except ValueError:
                continue
        else:
            tokens.append(None)
    return tokens


def _slot_map_from_qty_tokens(
    tokens: Sequence[Optional[float]],
    *,
    opening: Optional[float] = None,
    closing: Optional[float] = None,
) -> Dict[str, Optional[float]]:
    """Map OCR qty tokens onto the printed column spine for this layout."""
    vals = [t for t in tokens]
    # Drop a leading tiny row-number left of Opening when 10+ tokens.
    if len(vals) >= 10 and vals[0] is not None and abs(float(vals[0])) < 100:
        vals = vals[1:]

    def _as_map(
        keys: Sequence[str],
        body: Sequence[Optional[float]],
        *,
        spine: str,
    ) -> Dict[str, Optional[float]]:
        out = {key: body[idx] for idx, key in enumerate(keys) if idx < len(body)}
        out["_spine"] = spine
        return out

    # Prefer an open…close slice when printed anchors are known.
    if opening is not None and closing is not None:
        try:
            o_idx = next(
                i
                for i, t in enumerate(vals)
                if t is not None and abs(float(t) - float(opening)) <= 0.01
            )
            c_idx = next(
                i
                for i, t in enumerate(vals)
                if t is not None
                and abs(float(t) - float(closing)) <= 0.01
                and i > o_idx
            )
            vals = list(vals[o_idx : c_idx + 1])
        except StopIteration:
            pass
    elif closing is not None and (opening is None or abs(float(opening or 0)) < 0.01):
        # Opening blank: keep a trailing slice that ends on closing.
        try:
            c_idx = next(
                i
                for i in range(len(vals) - 1, -1, -1)
                if vals[i] is not None and abs(float(vals[i]) - float(closing)) <= 0.01
            )
            start = max(0, c_idx - 8)
            vals = list(vals[start : c_idx + 1])
            # Drop a leading pack/OCR "1" left of Purchase.
            if (
                vals
                and vals[0] is not None
                and abs(float(vals[0])) <= 1.0
                and len(vals) > 5
            ):
                vals = vals[1:]
        except StopIteration:
            pass

    # Compact form when OCR drops dash placeholders: Open / Sale / Close.
    compact = [t for t in vals if t is not None]
    if len(vals) >= 9:
        return _as_map(_QTY_SLOT_KEYS_9, vals[:9], spine="full")
    if len(vals) == 8:
        return _as_map(_QTY_SLOT_KEYS_8, vals, spine="full")
    if len(vals) == 6:
        return _as_map(_QTY_SLOT_KEYS_6, vals, spine="compact6")
    if len(vals) == 7:
        return _as_map(
            (
                "opening_qty",
                "purchase_qty",
                "sales_qty",
                "sale_free_qty",
                "sales_return_qty",
                "others_qty",
                "closing_qty",
            ),
            vals,
            spine="full",
        )
    if len(compact) == 3 and (
        opening is None
        or abs(float(compact[0]) - float(opening)) <= 0.01
        or opening in (0, 0.0)
    ):
        return {
            "opening_qty": compact[0],
            "sales_qty": compact[1],
            "closing_qty": compact[2],
            "_spine": "compact3",
        }
    if len(compact) == 4 and opening is not None and closing is not None:
        # Open Pur Sale Close — only when Pur ≠ Sale.
        if abs(float(compact[1]) - float(compact[2])) > 0.01:
            return {
                "opening_qty": compact[0],
                "purchase_qty": compact[1],
                "sales_qty": compact[2],
                "closing_qty": compact[3],
                "_spine": "full",
            }
        return {
            "opening_qty": compact[0],
            "sales_qty": compact[2],
            "closing_qty": compact[3],
            "_spine": "compact3",
        }
    if len(compact) == 5 and (
        opening is None or abs(float(opening or 0)) < 0.01
    ):
        # Blank opening: Pur Sale SRet Others Close
        return {
            "opening_qty": None,
            "purchase_qty": compact[0],
            "sales_qty": compact[1],
            "sales_return_qty": compact[2],
            "others_qty": compact[3],
            "closing_qty": compact[4],
            "_spine": "blank_open5",
        }
    if len(compact) == 6 and opening is not None and closing is not None:
        # Open Sale SFree SRet Others Close (purchase blank)
        if abs(float(compact[0]) - float(opening)) <= 0.01 and abs(
            float(compact[-1]) - float(closing)
        ) <= 0.01:
            return {
                "opening_qty": compact[0],
                "sales_qty": compact[1],
                "sale_free_qty": compact[2],
                "sales_return_qty": compact[3],
                "others_qty": compact[4],
                "closing_qty": compact[5],
                "_spine": "compact6",
            }
    return {}


def _apply_ocr_qty_slots(
    item: Dict[str, Any],
    slots: Dict[str, Optional[float]],
    *,
    full_spine: bool = False,
) -> int:
    """Fill only missing qty fields from OCR slots. Never overwrite printed.

    Compact Open/Sale/Close OCR may only recover Sale*. Purchase / free-in /
    purchase-return require a full 8/9-col spine so Sale* is not copied into
    Purchase.
    """
    if not slots:
        return 0
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return 0
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    filled = 0

    def _missing(field: str) -> bool:
        if fs.get(field) == "printed":
            return False
        if field in {
            "opening_qty",
            "purchase_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
            "sales_return_qty",
            "purchase_return_qty",
        }:
            return item.get(field) in (None, "")
        return extra.get(field) in (None, "") and item.get(field) in (None, "")

    def _write(field: str, number: Optional[float]) -> None:
        nonlocal filled
        if number is None:
            return
        if field in {
            "opening_qty",
            "purchase_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
            "sales_return_qty",
            "purchase_return_qty",
        }:
            item[field] = float(number)
            if field == "purchase_qty":
                item["receipts_qty"] = float(number)
                fs["receipts_qty"] = "printed"
        elif field in {"sale_free_qty", "sales_free_qty"}:
            extra["sale_free_qty"] = float(number)
            extra["sales_free_qty"] = float(number)
            fs["sale_free_qty"] = "printed"
            fs["sales_free_qty"] = "printed"
            filled += 1
            return
        elif field in {"free_in_qty", "purchase_free_qty"}:
            extra["free_in_qty"] = float(number)
            extra["purchase_free_qty"] = float(number)
            fs["free_in_qty"] = "printed"
            fs["purchase_free_qty"] = "printed"
            filled += 1
            return
        elif field == "others_qty":
            extra["others_qty"] = float(number)
            fs["others_qty"] = "printed"
            filled += 1
            return
        else:
            extra[field] = float(number)
        fs[field] = "printed"
        filled += 1

    # Opening: Vision sometimes writes false 0.0 when the OCR cell was blank.
    if "opening_qty" in slots and slots["opening_qty"] is None:
        if item.get("opening_qty") in (0, 0.0):
            item["opening_qty"] = None
            fs["opening_qty"] = "missing"
            filled += 1

    sales_was_missing = _missing("sales_qty")
    sale_slot = slots.get("sales_qty")
    if sale_slot is not None and sales_was_missing:
        _write("sales_qty", sale_slot)
        if item.get("sales_value") not in (None, ""):
            try:
                sv = float(item.get("sales_value"))
            except (TypeError, ValueError):
                sv = None
            if sv is not None and abs(sv - float(sale_slot)) <= 0.01:
                item["sales_value"] = None
                fs["sales_value"] = "missing"

    # Adjustments: only when Sale* was unread (same OCR row) or full spine.
    # Do not overlay noisy OCR adjustments onto rows that already had Sale*.
    if sales_was_missing or full_spine:
        for field in ("sale_free_qty", "sales_return_qty", "others_qty"):
            number = slots.get(field)
            if number is None:
                continue
            if field == "others_qty" and _missing("others_qty"):
                _write("others_qty", number)
            elif field == "sale_free_qty" and _missing("sale_free_qty"):
                _write("sale_free_qty", number)
            elif field == "sales_return_qty" and _missing("sales_return_qty"):
                _write("sales_return_qty", number)

    # Purchase / free-in / purchase-return only from a full header spine.
    # Never copy Sale* into Purchase (common collapsed-OCR failure).
    if full_spine:
        pur = slots.get("purchase_qty")
        sale_now = item.get("sales_qty")
        if sale_now in (None, "") and sale_slot is not None:
            sale_now = sale_slot
        if (
            pur is not None
            and _missing("purchase_qty")
            and (
                sale_now in (None, "")
                or abs(float(pur) - float(sale_now)) > 0.01
            )
        ):
            _write("purchase_qty", pur)
        for field in ("free_in_qty", "purchase_return_qty"):
            number = slots.get(field)
            if number is None:
                continue
            if field == "free_in_qty" and _missing("free_in_qty"):
                _write("free_in_qty", number)
            elif field == "purchase_return_qty" and _missing("purchase_return_qty"):
                _write("purchase_return_qty", number)

    if filled:
        flags = list(extra.get("flags") or [])
        if "SALE_AND_STOCK_ANALYSIS_GRID_OCR_QTY" not in flags:
            flags.append("SALE_AND_STOCK_ANALYSIS_GRID_OCR_QTY")
        extra["flags"] = flags
        extra["layout"] = _LAYOUT
        extra["stock_identity_kind"] = "item_pack_free_return"
    return filled


def enrich_sale_and_stock_analysis_qty_from_image(
    result: Dict[str, Any],
    image_bytes: Optional[bytes],
) -> Dict[str, Any]:
    """Recover blank Sale*/purchase/adjustment cells from source-image OCR.

    Source-grounded only: copies digits from the matching OCR row. Never
    invents Sale* from Opening−Closing. Duplicate product rows stay separate.
    """
    if not isinstance(result, dict) or not image_bytes:
        return result
    if not result_matches_sale_and_stock_analysis_grid(result):
        return result
    rows = _ocr_page_row_lines(image_bytes)
    if not rows:
        return result
    filled_rows = 0
    filled_fields = 0
    for item in result.get("line_items") or []:
        if not isinstance(item, dict) or _is_footer_name(item.get("product_name")):
            continue
        if _is_header_product_name(item.get("product_name")):
            continue
        name = str(item.get("product_name") or "").strip()
        if not name:
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
        needs = (
            item.get("sales_qty") in (None, "")
            or fs.get("sales_qty") == "missing"
            or item.get("purchase_qty") in (None, "")
            or fs.get("purchase_qty") == "missing"
            or extra.get("others_qty") in (None, "")
            or extra.get("sale_free_qty") in (None, "")
            or item.get("sales_return_qty") in (None, "")
        )
        # Always try blank twin rows and open/close-only collapsed spines.
        try:
            open_v = float(item.get("opening_qty")) if item.get("opening_qty") not in (None, "") else None
            close_v = float(item.get("closing_qty")) if item.get("closing_qty") not in (None, "") else None
        except (TypeError, ValueError):
            open_v = close_v = None
        if not needs and not (
            open_v is not None and close_v is not None and item.get("sales_qty") in (None, "")
        ):
            # Still allow adjustment fill when open/close/sale already present.
            if not (
                item.get("sales_qty") not in (None, "")
                and (
                    extra.get("others_qty") in (None, "")
                    or extra.get("sale_free_qty") in (None, "")
                    or item.get("sales_return_qty") in (None, "")
                )
            ):
                continue
        name_key = _norm_name(name)
        best = None
        best_score = 0
        for row in rows:
            row_key = _norm_name(row.get("text"))
            if not row_key or not name_key:
                continue
            # Prefer exact product phrase so 100ML does not steal a 200ML band.
            if name_key in row_key:
                score = 1000 + len(name_key)
                if score > best_score:
                    best = row
                    best_score = score
                continue
            name_toks = [t for t in name_key.split() if t not in {"CAP", "TAB", "SYP"}]
            row_toks = set(row_key.split())
            overlap = len(set(name_toks) & row_toks)
            need = max(2, len(name_toks) - 1)
            if overlap >= need and overlap > best_score:
                best = row
                best_score = overlap
        if not best:
            continue
        tokens = _qty_tokens_from_ocr_line(str(best.get("text") or ""), name)
        slots = _slot_map_from_qty_tokens(
            tokens,
            opening=open_v if open_v not in (0, 0.0) else None,
            closing=close_v,
        )
        spine = str(slots.pop("_spine", "") or "")
        got = _apply_ocr_qty_slots(
            item,
            slots,
            full_spine=spine in {"full", "blank_open5"},
        )
        if got:
            filled_rows += 1
            filled_fields += got
            # Prefer pack from name when Vision packed the wrong size (100ML→60'S).
            pack = str(item.get("packing") or "")
            if "100ML" in name.upper() and "60" in pack.upper():
                item["packing"] = "100ML"
            if "200ML" in name.upper() and pack and "200" not in pack.upper():
                item["packing"] = "200ML"
    if filled_rows:
        totals = result.setdefault("totals", {})
        if isinstance(totals, dict):
            tex = totals.setdefault("extra", {})
            if isinstance(tex, dict):
                tex["layout"] = _LAYOUT
                tex["sale_and_stock_analysis_grid"] = True
                tex["qty_only"] = True
                tex["no_sales_value"] = True
                tex["stock_identity_kind"] = "item_pack_free_return"
                sales_sum = _sum_sales(
                    [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
                )
                totals["sales_qty"] = sales_sum
                tex["sales_qty"] = sales_sum
                tex["line_sales_qty_sum"] = sales_sum
        logger.info(
            "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=ocr_qty "
            "rows_filled=%s fields_filled=%s sales_qty=%s",
            _LAYOUT,
            filled_rows,
            filled_fields,
            _sum_sales(
                [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
            ),
        )
    return result


def enrich_sale_and_stock_analysis_footer_from_image(
    result: Dict[str, Any],
    image_bytes: Optional[bytes],
) -> Dict[str, Any]:
    """Fill Sale Free / Sale Return / Others footer money from page OCR.

    Only runs for this layout when those columns are still missing. Never
    overwrites already-printed footer values. Never invents from line sums.
    """
    if not isinstance(result, dict) or not image_bytes:
        return result
    if not result_matches_sale_and_stock_analysis_grid(result):
        return result
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return result
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return result
    need = (
        extra.get("sale_free_value") is None
        or extra.get("sales_return_value") is None
        or extra.get("others_value") is None
    )
    if not need:
        return result
    try:
        from services.stock_native_resolver import _image_footer_ocr_text

        blob = _image_footer_ocr_text(image_bytes) or ""
    except Exception:
        blob = ""
    if not blob.strip():
        return result
    # Prefer a single Total (HM*) line so Grand Total does not duplicate slots.
    lines = [ln for ln in blob.splitlines() if re.search(r"total", ln, re.I)]
    preferred = next(
        (
            ln
            for ln in lines
            if re.search(r"total\s*\(?\s*hm|\(\s*hm\d+\s*\)", ln, re.I)
        ),
        None,
    )
    scan = preferred or (lines[0] if lines else blob)
    # Drop division tokens like (HM4) so "4" is not a leading false amount.
    scan = re.sub(r"\(\s*HM\d+\s*\)", " ", scan, flags=re.I)
    scan = re.sub(r"\bHM\d+\b", " ", scan, flags=re.I)
    nums = _parse_money_sequence(scan)
    # Keep printed zeros — they are Purchase Free / Purchase Return slots.
    # Drop a leading tiny integer left by chrome (e.g. stray "4").
    while nums and abs(nums[0]) < 10 and abs(nums[0] - int(nums[0])) <= 0.001:
        nums = nums[1:]
    if len(nums) < 6:
        return result
    mapped: Dict[str, float] = {}
    if len(nums) >= 9:
        # Open Pur PFree PRet Sale SaleFree SaleRet Others Close
        keys = (
            "opening",
            "purchase",
            "free_in",
            "purchase_return",
            "sales",
            "free_out",
            "sales_return",
            "others",
            "closing",
        )
        for key, number in zip(keys, nums[:9]):
            mapped[key] = float(number)
    elif len(nums) >= 8:
        # Open Pur PFree Sale SaleFree SaleRet Others Close
        keys = (
            "opening",
            "purchase",
            "free_in",
            "sales",
            "free_out",
            "sales_return",
            "others",
            "closing",
        )
        for key, number in zip(keys, nums[:8]):
            mapped[key] = float(number)
    elif len(nums) >= 6:
        mapped["opening"] = float(nums[0])
        mapped["purchase"] = float(nums[1])
        mapped["sales"] = float(nums[2])
        mapped["free_out"] = float(nums[3])
        mapped["sales_return"] = float(nums[4])
        mapped["closing"] = float(nums[-1])
        if len(nums) >= 7:
            mapped["others"] = float(nums[5])
    else:
        return result

    if mapped.get("sales") is not None and totals.get("sales_value") is None:
        totals["sales_value"] = mapped["sales"]
    if mapped.get("closing") is not None and totals.get("closing_value") is None:
        totals["closing_value"] = mapped["closing"]
    role_to_extra = (
        ("opening", "opening_value"),
        ("purchase", "purchase_value"),
        ("free_in", "purchase_free_value"),
        ("purchase_return", "purchase_return_value"),
        ("free_out", "sale_free_value"),
        ("sales_return", "sales_return_value"),
        ("others", "others_value"),
    )
    for role, key in role_to_extra:
        if mapped.get(role) is not None and extra.get(key) is None:
            extra[key] = mapped[role]
    extra["footer_totals_are_value"] = True
    extra["skip_footer_vs_line_qty_check"] = True
    extra["footer_financial_complete"] = True
    extra["footer_financial_source"] = "sale_and_stock_analysis_grid_footer_ocr"
    extra["footer_money"] = {
        **dict(extra.get("footer_money") or {}),
        **mapped,
    }
    extra["total_row_source"] = "sale_and_stock_analysis_grid_footer_ocr"
    logger.info(
        "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=footer_ocr keys=%s",
        _LAYOUT,
        sorted(mapped.keys()),
    )
    return result


def maybe_retry_sale_and_stock_analysis_grid(
    result: Dict[str, Any],
    image_bytes: bytes,
    *,
    request_id: str,
    calls: int,
    budget: int,
    used_dedicated_prompt: bool,
) -> Tuple[Dict[str, Any], int]:
    """One stricter Vision read when this grid was mis-slotted. No-op otherwise."""
    result = enrich_sale_and_stock_analysis_footer_from_image(result, image_bytes)
    result = enrich_sale_and_stock_analysis_qty_from_image(result, image_bytes)
    if not grid_needs_prompt_retry(
        result,
        used_dedicated_prompt=used_dedicated_prompt,
        calls=calls,
        budget=budget,
    ):
        return result, 0
    if not image_bytes:
        return result, 0
    logger.info(
        "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=retry request_id=%s",
        _LAYOUT,
        request_id,
    )
    from services.stock_vision_table import (
        extract_stock_table_vision,
        map_vision_table,
    )

    raw = extract_stock_table_vision(
        [image_bytes],
        {
            "label": "sale_and_stock_analysis_grid",
            "prompt": build_sale_and_stock_analysis_grid_prompt(),
            "request_id": request_id,
        },
    )
    if not isinstance(raw, dict) or raw.get("error"):
        return result, 1
    mapped = map_vision_table(raw, request_id=request_id)
    trial_items = list(mapped.get("line_items") or [])
    if not trial_items:
        return result, 1
    trial = dict(result)
    trial["line_items"] = trial_items
    totals = dict(result.get("totals") or {})
    extra = dict((result.get("totals") or {}).get("extra") or {})
    if mapped.get("column_map"):
        extra["column_map"] = mapped["column_map"]
    totals["extra"] = extra
    trial["totals"] = totals
    trial = apply_sale_and_stock_analysis_grid(trial)
    if not prefer_grid_read(result, trial):
        logger.info(
            "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=retry_kept_original",
            _LAYOUT,
        )
        return result, 1
    extra = trial.setdefault("totals", {}).setdefault("extra", {})
    extra["sale_and_stock_analysis_grid_retry"] = True
    extra["gemini_calls"] = calls + 1
    logger.info(
        "SALE_AND_STOCK_ANALYSIS_GRID layout=%s stage=retry_accepted rows=%s "
        "sales_qty=%s",
        _LAYOUT,
        len(trial.get("line_items") or []),
        extra.get("sales_qty"),
    )
    return trial, 1
