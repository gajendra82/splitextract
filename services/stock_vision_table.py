"""Schema-agnostic Vision table reader (Phase 2b).

Phase 2b-1: pure mapper + extract_stock_table_vision.
Phase 2b-2: run_vision_table_path wires into extract_sales_statement behind
STOCK_VISION_TABLE (default ON).
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.stock_header_resolver import (
    CANONICAL_FIELDS,
    assign_cells,
    normalize_header,
    parse_number,
    parse_qty_with_stock_marker,
    resolve_columns,
)
from services.stock_row_classifier import (
    RowStatus,
    apply_closing_derived,
    classify_row,
    expected_closing,
    read_row_fields,
)

logger = logging.getLogger(__name__)

# Re-export for callers.
CANONICAL = CANONICAL_FIELDS

_TOP_LEVEL_QTY = {
    "opening_qty": "opening_qty",
    "purchase_qty": "receipts_qty",
    "sales_qty": "sales_qty",
    "closing_qty": "closing_qty",
    "sales_value": "sales_value",
    "closing_value": "closing_value",
    "opening_value": "opening_value",
}

_EXTRA_FIELDS = {
    "lms": "lms",
    "sales_return_qty": "sale_return",
    "purchase_return_qty": "purchase_return",
    "expiry_damage_qty": "exp_damage",
    "total_qty": "total_stock",
    "free_in_qty": "free_in_qty",
    "free_out_qty": "free_out_qty",
    "other_outward_qty": "other_outward_qty",
    "order_qty": "order_qty",
    "rate": "unit_rate",
    "batch": "batch",
    "purchase_value": "purchase_value",
}

# Left-to-right qty/value pairs for STOCK & SALES ANALYSIS style sheets.
_QTY_VALUE_LAYOUT_FIELDS: Tuple[str, ...] = (
    "opening_qty",
    "opening_value",
    "purchase_qty",
    "purchase_value",
    "sales_qty",
    "sales_value",
    "closing_qty",
    "closing_value",
)

# Pack|Rate|Prev*|Opening|Receipt|Sales|Sales RTN|Sale Value|Purchase R|Others|Closing|Cl Value
# (qty mid-band + sale/closing money — not OpQty|OpVal pairs).
_OPEN_RCPT_SALE_VALUE_CLOSE_FIELDS: Tuple[str, ...] = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "sales_return_qty",
    "sales_value",
    "purchase_return_qty",
    "other_outward_qty",
    "closing_qty",
    "closing_value",
)

# Same grid with a Free column between Sales and Sales RTN (printed Free).
_OPEN_RCPT_SALE_VALUE_CLOSE_WITH_FREE: Tuple[str, ...] = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "free_out_qty",
    "sales_return_qty",
    "sales_value",
    "purchase_return_qty",
    "other_outward_qty",
    "closing_qty",
    "closing_value",
)

_OPEN_RCPT_SALE_VALUE_CLOSE_NO_RTN: Tuple[str, ...] = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "sales_value",
    "purchase_return_qty",
    "other_outward_qty",
    "closing_qty",
    "closing_value",
)

_OPEN_RCPT_SALE_SVALUE_TRUNC: Tuple[str, ...] = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "sales_value",
)

# ORIC qty-only grid + trailing Closing Value + Sales Value (6 columns):
# Op | Rec/Pur | Sales | Closing | Cl Val | Sale Val
_ORIC_QTY_CLOSE_VALUE_SALE_VALUE: Tuple[str, ...] = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "closing_qty",
    "closing_value",
    "sales_value",
)


def _cell_layout_repair_enabled() -> bool:
    return os.getenv("STOCK_VISION_CELL_LAYOUT_REPAIR", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _data_header_layout_repair_enabled() -> bool:
    """When Vision puts a data row in header_rows, force cell-layout remap.

    Continuation pages often omit the OPENING/RECEIVE/ISSUE/CLOSING band;
    Gemini then copies the first product row into headers and invents free_in.
    Default ON — only fires when headers look like data, never invents digits.
    """
    return os.getenv(
        "STOCK_VISION_DATA_HEADER_LAYOUT_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _prefer_carry_on_data_headers_enabled() -> bool:
    """Prefer prior-page carry_header when this page's headers look like data."""
    return os.getenv(
        "STOCK_VISION_PREFER_CARRY_ON_DATA_HEADERS", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _align_blank_code_holds_item_enabled() -> bool:
    """STOCK_VISION_ALIGN_BLANK_CODE_ITEM — Code column holds SKU when Code blank.

    Default ON. On Code|ITEM|PACKING|LMS1|OP.STK grids Vision often parks the
    product name in Code and packing in ITEM, leaving PACKING null — so
    product_name becomes \"60 S\". Kill switch: false.
    """
    return os.getenv(
        "STOCK_VISION_ALIGN_BLANK_CODE_ITEM", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _align_cells_blank_code_holds_item(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
) -> Tuple[List[Any], bool]:
    """Realign when Code holds the SKU and ITEM holds packing.

    Printed layout: Code (often blank) | ITEM | PACKING | …
    Vision emission: [ITEM_NAME, PACK, null, LMS1, …]
    After fix:       [null, ITEM_NAME, PACK, LMS1, …]
    """
    if not _align_blank_code_holds_item_enabled():
        return list(cells or []), False
    if not cells or not columns:
        return list(cells or []), False
    by_idx: Dict[int, str] = {}
    for col in columns:
        if not isinstance(col, dict):
            continue
        try:
            idx = int(col.get("col_index"))
        except (TypeError, ValueError):
            continue
        by_idx[idx] = str(col.get("canonical") or "ignore")
    if by_idx.get(0) != "product_code":
        return list(cells), False
    if by_idx.get(1) != "product_name":
        return list(cells), False
    if by_idx.get(2) != "pack":
        return list(cells), False
    out = list(cells)
    while len(out) < 3:
        out.append(None)
    c0 = out[0]
    c1 = out[1]
    c2 = out[2]
    kind0 = _classify_layout_cell(c0)
    kind1 = _classify_layout_cell(c1)
    kind2 = _classify_layout_cell(c2)
    # Code must look like a product, not a catalogue code / empty.
    if kind0 != "product":
        return out, False
    c0_text = str(c0 or "").strip()
    if re.fullmatch(r"\d{4,}", c0_text):
        return out, False
    # ITEM holds packing, or ITEM is also empty (SKU-only row).
    if kind1 not in {"pack", "empty"} and str(c1 or "").strip():
        return out, False
    pack_empty = c2 is None or str(c2).strip() == ""
    lms_in_pack = kind2 in {"number", "serial_or_small_int"}
    if not pack_empty and not lms_in_pack:
        return out, False
    pack_val = c1 if kind1 == "pack" else None
    if pack_empty:
        # [NAME, PACK|null, null, LMS1, …] → [null, NAME, PACK, LMS1, …]
        out = [None, c0, pack_val] + out[3:]
    else:
        # [NAME, PACK, LMS1, …] (Vision omitted empty Code) → insert leading null
        out = [None, c0, pack_val] + out[2:]
    logger.info(
        "VISION_TABLE ALIGN_BLANK_CODE_ITEM name=%r pack=%r lms_in_pack=%s",
        str(c0)[:60],
        pack_val,
        lms_in_pack,
    )
    return out, True


def _closing_money_in_qty_repair_enabled() -> bool:
    """When Closing QTY cell holds money and VALUE is empty, re-slot — default ON."""
    return os.getenv(
        "STOCK_VISION_CLOSING_MONEY_IN_QTY_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sales_money_in_qty_repair_enabled() -> bool:
    """When SALES qty holds SL.VALUE and the value cell is blank/0 — default ON.

    Kill switch: STOCK_VISION_SALES_MONEY_IN_QTY_REPAIR=false.
    """
    return os.getenv(
        "STOCK_VISION_SALES_MONEY_IN_QTY_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sales_value_scale_repair_enabled() -> bool:
    """When SL.VALUE lost its decimal (2457.00 → 245700) — default ON.

    Kill switch: STOCK_VISION_SALES_VALUE_SCALE_REPAIR=false.
    """
    return os.getenv(
        "STOCK_VISION_SALES_VALUE_SCALE_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


_STOCK_HEADER_HINT_RE = re.compile(
    r"\b("
    r"product|particular|item|description|name|"
    r"opening|op\.?|open|"
    r"receipt|receive|rcv|purchase|purch|"
    r"issue|sale|sales|sold|"
    r"closing|close|cls|bal|balance|"
    r"qty|quantity|qnty|value|val|amt|amount|"
    r"free|scheme|total|stock|expiry|pack|rate"
    r")\b",
    re.I,
)


def _vision_header_cells_look_like_data(
    header_cells: Sequence[Any],
) -> bool:
    """True when header_rows are a product/number data row, not stock labels.

    Continuation crops often omit the real header band; Vision copies the first
    data row into header_rows (e.g. 'LIV 52 SYP 100ML', '147', '13898.85', …).
    Also catches short qty-only rows: product + pack + ≥2 numbers (len ≥ 4).
    """
    texts: List[str] = []
    for cell in header_cells or []:
        if isinstance(cell, dict):
            texts.append(str(cell.get("text") or cell.get("header_text") or "").strip())
        else:
            texts.append(str(cell or "").strip())
    # Keep blanks: a continuation crop often copies only
    # "PRODUCT" | "60'T" | "" | "" | "" into header_rows.
    raw_texts = list(texts)
    texts = [t for t in texts if t]
    if (
        len(raw_texts) >= 4
        and 1 <= len(texts) <= 3
        and sum(1 for t in texts if _STOCK_HEADER_HINT_RE.search(t)) <= 1
        and any(_classify_layout_cell(t) == "product" for t in texts)
        and any(_loose_pack_token(t) for t in texts)
        and not any(
            _classify_layout_cell(t) in {"number", "serial_or_small_int"}
            for t in texts
        )
    ):
        return True
    if len(texts) < 4:
        return False
    hint_hits = sum(1 for t in texts if _STOCK_HEADER_HINT_RE.search(t))
    kinds = [_classify_layout_cell(t) for t in texts]
    numeric_hits = sum(
        1 for k in kinds if k in {"number", "serial_or_small_int"}
    )
    product_hits = sum(1 for k in kinds if k == "product")
    pack_hits = sum(1 for k in kinds if k == "pack")
    # Real headers: Opening/Receive/Issue/Closing/Product/Qty/Value…
    if hint_hits >= 3:
        return False
    # Data masquerading as header: mostly numbers, optional product name.
    if numeric_hits >= 4 and hint_hits <= 1:
        return True
    if product_hits >= 1 and numeric_hits >= 4 and hint_hits <= 2:
        return True
    # Short SSA-style row used as header: NAME | 60'S | 87 | 75 | 12
    if (
        len(texts) >= 4
        and product_hits >= 1
        and numeric_hits >= 2
        and pack_hits >= 1
        and hint_hits <= 1
    ):
        return True
    # NAME | 147 | 210 | 169 | 188 (no pack cell, qty-only)
    if (
        len(texts) >= 4
        and product_hits >= 1
        and numeric_hits >= 3
        and hint_hits <= 1
    ):
        return True
    return False


def _header_texts_list(header_cells: Sequence[Any]) -> List[str]:
    texts: List[str] = []
    for cell in header_cells or []:
        if isinstance(cell, dict):
            texts.append(str(cell.get("text") or cell.get("header_text") or "").strip())
        else:
            texts.append(str(cell or "").strip())
    return texts


def _vision_header_cells_look_like_zl_opening_bal_year_month(
    header_cells: Sequence[Any],
) -> bool:
    """Agency|Code|Name|Mrp|Rate(+Ob)|Primary|Closing|Year|Month|Div data-as-header.

    Portal Opening_bal dumps scrolled past the real header band; Vision copies
    the first product row into header_rows. Trailing Year|Month|Div (ZA/ZL/…)
    fingerprints this family — not Medica OPSTK or Busy SSA.
    """
    texts = [t for t in _header_texts_list(header_cells) if t]
    if len(texts) < 8:
        return False
    year_i = month_i = div_i = None
    for i, t in enumerate(texts):
        if year_i is None and re.fullmatch(r"20\d{2}", t):
            year_i = i
            continue
        if year_i is not None and month_i is None and re.fullmatch(r"1[0-2]|[1-9]", t):
            month_i = i
            continue
        if (
            year_i is not None
            and month_i is not None
            and div_i is None
            and re.fullmatch(r"[A-Za-z]{2}", t)
        ):
            div_i = i
            break
    if year_i is None or month_i is None or div_i is None:
        return False
    if not (year_i < month_i < div_i):
        return False
    # Must look like agency + material code + product + mrp ahead of Year.
    head = texts[:year_i]
    if len(head) < 5:
        return False
    has_code = any(re.fullmatch(r"\d{5,}", t) for t in head)
    has_product = any(_classify_layout_cell(t) == "product" for t in head)
    has_mrp = any(re.fullmatch(r"\d{2,4}", t) for t in head)
    has_rate = any(
        _split_rate_opening_glued_token(t) is not None
        or re.fullmatch(r"-?\d+\.\d+", t)
        for t in head
    )
    return bool(has_code and has_product and has_mrp and has_rate)


def _zl_opening_bal_year_month_column_map(column_count: int) -> List[Dict[str, Any]]:
    """Canonical map for Agency|Code|Name|Mrp|Secondaryrate|Ob|Primary|Cb|Year|Month|Div."""
    labels = [
        ("ignore", "Customer name"),
        ("product_code", "Material code"),
        ("product_name", "Material name"),
        ("rate", "Mrp"),
        ("ignore", "Secondaryrate"),
        ("opening_qty", "Opening balqty"),
        ("purchase_qty", "Primary qty"),
        ("closing_qty", "Closing balqty"),
        ("ignore", "Year"),
        ("ignore", "Month"),
        ("ignore", "Div"),
    ]
    width = max(8, min(int(column_count or 0), len(labels)))
    return [
        {
            "col_index": i,
            "canonical": labels[i][0],
            "header_text": labels[i][1],
            "source": "zl_opening_bal_year_month_repair",
        }
        for i in range(width)
    ]


_NAME_PACK_FOUR_QTY_SOURCE = "name_pack_op_rcpt_sale_close_repair"
_DASH_QTY_CELL_RE = re.compile(r"^[-–—]+$")


def _qty_or_printed_dash(text: Any) -> bool:
    s = str(text or "").strip()
    if not s or _DASH_QTY_CELL_RE.fullmatch(s):
        return True
    return bool(re.fullmatch(r"-?\d+", s))


def _vision_header_cells_look_like_name_pack_four_qty(
    header_cells: Sequence[Any],
) -> bool:
    """Name|Pack|Opening|Receipt|Sales|Closing used as the header row.

    Continuation pages omit the column titles. The first product line is
    copied into header_rows. Four qty cells (digits or a printed hyphen) after
    a pack token fingerprint this grid. A 3-qty row means a hyphen column was
    dropped, so this stays false and does not lock a shifted map.
    """
    texts = _header_texts_list(header_cells)
    if len(texts) < 6:
        return False
    if any(str(t or "").strip() for t in texts[6:]):
        return False
    if _classify_layout_cell(texts[0]) != "product":
        return False
    if not _loose_pack_token(texts[1]):
        return False
    qty = [str(t or "").strip() for t in texts[2:6]]
    if not all(_qty_or_printed_dash(t) for t in qty):
        return False
    if any(re.search(r"\d+\.\d+", str(t or "")) for t in texts[:6]):
        return False
    if any(re.fullmatch(r"20\d{2}", str(t or "").strip()) for t in texts[:6]):
        return False
    return True


def _name_pack_four_qty_column_map(column_count: int) -> List[Dict[str, Any]]:
    """Canonical map for Name|Pack|Opening|Receipt|Sales|Closing."""
    labels = [
        ("product_name", "Product"),
        ("pack", "Pack"),
        ("opening_qty", "Opening"),
        ("purchase_qty", "Receipt"),
        ("sales_qty", "Sales"),
        ("closing_qty", "Closing"),
    ]
    width = 6 if int(column_count or 0) >= 6 else len(labels)
    width = min(width, len(labels))
    return [
        {
            "col_index": i,
            "canonical": labels[i][0],
            "header_text": labels[i][1],
            "source": _NAME_PACK_FOUR_QTY_SOURCE,
        }
        for i in range(width)
    ]


def _name_pack_row_texts(row: Any) -> List[str]:
    if isinstance(row, dict):
        raw = row.get("cells") or []
    elif isinstance(row, list):
        raw = row
    else:
        return []
    texts: List[str] = []
    for cell in raw:
        if isinstance(cell, dict):
            texts.append(str(cell.get("text") or "").strip())
        elif cell is None:
            texts.append("")
        else:
            texts.append(str(cell).strip())
    return texts


def _name_pack_four_qty_source_indexes(rows: Sequence[Any]) -> List[int]:
    """Indexes of Name, Pack, Opening, Receipt, Sales, Closing.

    A wider read inserts a blank or repeated-pack column after Pack and a
    blank slot before Closing. The four qty columns are the ones where
    opening + receipt − sales equals closing on the most product rows.
    Blank and hyphen cells count as zero only for that choice.
    """
    texts = [
        t
        for t in (_name_pack_row_texts(r) for r in (rows or []))
        if t and _classify_layout_cell(t[0]) == "product"
    ]
    straight = [0, 1, 2, 3, 4, 5]
    if len(texts) < 2:
        return straight
    width = max(len(t) for t in texts)
    if width <= 6:
        return straight
    numeric: List[int] = []
    n = float(len(texts))
    for idx in range(2, width):
        hits = 0
        for t in texts:
            tok = t[idx] if idx < len(t) else ""
            if re.fullmatch(r"-?\d+", tok):
                hits += 1
        if hits / n >= 0.08:
            numeric.append(idx)
    if len(numeric) < 4:
        return straight
    if len(numeric) == 4:
        return [0, 1] + numeric

    def _score(combo: Sequence[int]) -> int:
        ok = 0
        for t in texts:
            vals: List[int] = []
            bad = False
            for idx in combo:
                tok = t[idx] if idx < len(t) else ""
                if not tok or _DASH_QTY_CELL_RE.fullmatch(tok):
                    vals.append(0)
                elif re.fullmatch(r"-?\d+", tok):
                    vals.append(int(tok))
                else:
                    bad = True
                    break
            if bad:
                continue
            if vals[0] + vals[1] - vals[2] == vals[3]:
                ok += 1
        return ok

    ranked = [
        (_score(combo), combo) for combo in itertools.combinations(numeric, 4)
    ]
    ranked.sort(key=lambda item: item[0], reverse=True)
    best_score, best = ranked[0]
    second = ranked[1][0] if len(ranked) > 1 else -1
    if best_score >= 3 and best_score > second:
        return [0, 1] + list(best)
    return straight


def _collapse_name_pack_four_qty_cells(
    cells: Sequence[Any], indexes: Sequence[int]
) -> List[Any]:
    """Keep the six printed cells chosen for this grid; drop phantom columns."""
    if not indexes or list(indexes[:6]) == [0, 1, 2, 3, 4, 5]:
        return list(cells)
    src = list(cells)
    out: List[Any] = []
    for idx in list(indexes)[:6]:
        out.append(src[idx] if 0 <= int(idx) < len(src) else None)
    return out


def _rows_look_like_name_pack_four_qty(rows: Sequence[Any]) -> bool:
    """True when body lines are product, pack, then qty or hyphen cells."""
    hits = 0
    for row in rows or []:
        texts = _name_pack_row_texts(row)
        if len(texts) < 4:
            continue
        if _classify_layout_cell(texts[0]) != "product":
            continue
        if not _loose_pack_token(texts[1]):
            continue
        tail = texts[2:]
        if any(re.search(r"\d+\.\d+", t) for t in tail if t):
            return False
        if not any(re.fullmatch(r"-?\d+", t) for t in tail):
            continue
        if not all(
            _qty_or_printed_dash(t) or _loose_pack_token(t) for t in tail
        ):
            continue
        hits += 1
    return hits >= 2


def _promote_product_header_rows(
    header_rows: Sequence[Any],
) -> List[Dict[str, Any]]:
    """Turn product lines parked in header_rows into body rows.

    Headerless grids come back with every product in header_rows and an empty
    rows array. Real column-title headers (Opening / Qty) are left alone.
    """
    body: List[Dict[str, Any]] = []
    product_n = 0
    for hr in header_rows or []:
        texts = _name_pack_row_texts(hr if isinstance(hr, list) else {"cells": hr})
        if len(texts) < 2:
            continue
        kind = _classify_layout_cell(texts[0])
        if kind not in {"product", "total"}:
            continue
        second = texts[1]
        if second and not (
            _loose_pack_token(second)
            or _qty_or_printed_dash(second)
            or _classify_layout_cell(second) in {"pack", "empty", "number", "serial_or_small_int"}
        ):
            continue
        if kind == "product":
            product_n += 1
        body.append(
            {
                "row_index": len(body),
                "cells": texts,
                "is_total_row": kind == "total",
            }
        )
    if product_n < 2:
        return []
    return body


def _loose_pack_token(text: Any) -> bool:
    """Pack token including OCR forms like 60'T / 10'C / 100 'T.

    Used only to spot a data row copied into headers. The qty-column peel
    still uses ``_classify_layout_cell`` so a pack sitting in OPENING does
    not shift ISSUE/CLOSING on a header-aligned row.
    """
    s = str(text or "").strip()
    if not s:
        return False
    if _classify_layout_cell(s) == "pack":
        return True
    return bool(
        re.fullmatch(
            r"\d+\s*'+\s*[TtCcSs]?|\d+\s*'?\s*[TtCc]",
            s,
        )
    )


def _classify_layout_cell(text: Any) -> str:
    """Classify a printed cell for column-layout inference."""
    s = str(text or "").strip()
    if not s or s in {"-", "—", "–", ".", ".."}:
        return "empty"
    if re.match(r"^\s*TOTAL\b", s, re.I):
        return "total"
    compact = s.replace(",", "").replace(" ", "")
    if re.fullmatch(r"\d{1,4}", compact):
        return "serial_or_small_int"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", compact):
        if "." in compact:
            return "number"
        # Larger integers still count as numeric qty/value cells.
        try:
            return "serial_or_small_int" if abs(int(compact)) < 1000 else "number"
        except Exception:
            return "number"
    # Pack tokens printed beside product (SSA qty-only / dump layouts).
    # Includes 100G, 200 GM, 20,S, 65+10, 3*10, 60'S, 30', 100ML.
    # Bare "30'" / "60'" (apostrophe-only tablet pack) must peel so OPENING
    # is not shifted and CLOSING is not filled with ISSUE VALUE money.
    # STOCK_VISION_RATE_PACK_PEEL (default ON) also matches RATE-column packs
    # like 30,S CAP / 1PACK / L SIZE / JAR that otherwise shift OPENING left.
    # GH = common phone-OCR slip for GM (ALITHEA 30GH etc.).
    pack_core = (
        r"\d+\s*(?:GM|GMS|GR|GH|ML|MG|TAB|TABS|CAP|CAPS|PCS?|NOS?|KG|G)\.?"
        r"|\d+\s*'"  # 30' / 60' tablet pack (OCR of 60'S without S)
        r"|\d+\s*[,']?\s*[Ss]\.?"
        r"|\d+\s*[xX*×+]\s*\d+(?:\s*'?S)?"
        r"|\d+\s*\+\s*\d+"
    )
    if _rate_pack_peel_enabled():
        pack_core = (
            r"\d+\s*(?:GM|GMS|GR|GH|ML|MG|TAB|TABS|CAP|CAPS|PCS?|NOS?|KG|G|L|LTR|LITRE)\.?"
            r"|\d+\s*'"  # 30' / 60' tablet pack
            r"|\d+\s*[,']?\s*[Ss]\.?(?:\s*(?:CAP|CAPS|TAB|TABS|TABLETS?))?"
            r"|\d+\s*[xX*×+]\s*\d+(?:\s*'?S)?(?:\s*(?:TAB|TABS|CAP|CAPS|ML|GM|G))?"
            r"|\d+\s*\+\s*\d+"
            r"|\d+\s*PACKS?"
            r"|(?:XXL|XL|L|M|S)\s*SIZE"
            r"|(?:JAR|BOX|TUBE|BOTTLE|SACHET|AMP(?:OULE)?|VIAL)"
        )
    if re.fullmatch(rf"(?:{pack_core})", s, re.I):
        return "pack"
    # Box-count glued onto pack: "1 60'S", "1 200ML", "1 30GM".
    if re.fullmatch(rf"\d{{1,3}}\s+(?:{pack_core})", s, re.I):
        return "pack"
    if re.search(r"[A-Za-z]{3,}", s):
        return "product"
    return "other"


def _majority_kind(votes: List[str]) -> Optional[str]:
    if not votes:
        return None
    counts: Dict[str, int] = {}
    for v in votes:
        if v in {"empty", "other"}:
            continue
        counts[v] = counts.get(v, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


_SALE_CLOSING_LAYOUT_FIELDS: Tuple[str, ...] = (
    "sales_qty",
    "sales_value",
    "closing_qty",
    "closing_value",
)

_QTY_ONLY_ORIC_FIELDS: Tuple[str, ...] = (
    "opening_qty",
    "purchase_qty",
    "sales_qty",
    "closing_qty",
)


def _num_idxs_look_qty_value_paired(
    rows: Sequence[Dict[str, Any]],
    num_idxs: Sequence[int],
) -> bool:
    """True when alternate numeric cols look like money (qty/value pairs)."""
    if len(num_idxs) < 4:
        return False
    moneyish = 0
    qtyish = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        for vi in (1, 3):
            if vi >= len(num_idxs):
                continue
            idx = int(num_idxs[vi])
            if idx >= len(cells):
                continue
            raw = cells[idx]
            if raw is None or str(raw).strip() == "":
                continue
            if _looks_money(raw, raw_text=str(raw)):
                moneyish += 1
            elif _looks_small_qty(raw) or _classify_layout_cell(raw) in {
                "number",
                "serial_or_small_int",
            }:
                qtyish += 1
    return moneyish > qtyish and moneyish >= 2


def _layout_numeric_role(rows: Sequence[Dict[str, Any]], col_idx: int) -> str:
    """'v' when the column is mostly rupees, 'q' when it is mostly whole qty."""
    money = 0
    qty = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if col_idx >= len(cells):
            continue
        raw = cells[col_idx]
        if raw is None:
            continue
        text = str(raw).strip()
        if text in {"", "-", "—", "–", "0", "0.0", "0.00"}:
            continue
        if _looks_money(raw, raw_text=text):
            money += 1
        else:
            parsed = parse_number(raw, allow_internal_spaces=True)
            if parsed is not None and _looks_small_qty(parsed):
                qty += 1
    if money > qty and money >= 1:
        return "v"
    if qty > money and qty >= 1:
        return "q"
    return "?"


def _total_qty_between_pairs_index(
    rows: Sequence[Dict[str, Any]],
    num_idxs: Sequence[int],
) -> Optional[int]:
    """Index of a Total qty sitting between receipt value and issue qty.

    Nine numeric columns laid out as qty, value, qty, value, qty, qty, value,
    qty, value. The first of the two adjacent qty columns is Total when it
    equals opening + receipt and the next qty is the issue that closes.
    """
    if not _closing_qty_from_header_enabled():
        return None
    if len(num_idxs) != 9:
        return None
    roles = [_layout_numeric_role(rows, int(i)) for i in num_idxs]
    if roles != ["q", "v", "q", "v", "q", "q", "v", "q", "v"]:
        return None
    checked = 0
    total_hits = 0
    close_hits = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])

        def _cell(pos: int) -> Optional[float]:
            idx = int(num_idxs[pos])
            if idx >= len(cells):
                return None
            parsed = parse_number(cells[idx], allow_internal_spaces=True)
            if parsed is None:
                return None
            return float(parsed)

        opening = _cell(0)
        receipt = _cell(2)
        total = _cell(4)
        issue = _cell(5)
        closing = _cell(7)
        if None in (opening, receipt, total, issue, closing):
            continue
        checked += 1
        if abs((opening + receipt) - total) <= 0.51:
            total_hits += 1
        if abs((opening + receipt - issue) - closing) <= 0.51:
            close_hits += 1
    if checked < 2:
        return None
    need = max(2, int(0.6 * checked))
    if total_hits < need or close_hits < need:
        return None
    logger.info(
        "VISION_TABLE cell_layout_skip_total_qty col=%s hits=%s/%s",
        int(num_idxs[4]),
        total_hits,
        checked,
    )
    return int(num_idxs[4])


def _col_looks_unit_rate(rows: Sequence[Dict[str, Any]], col_idx: int) -> bool:
    """True when a column is mostly unit rates (decimals in a PTR-like band)."""
    hits = 0
    seen = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if col_idx >= len(cells):
            continue
        raw = cells[col_idx]
        if raw is None or str(raw).strip() in {"", "-", "—", "–", "0", "0.0", "0.00"}:
            continue
        seen += 1
        try:
            v = abs(float(str(raw).replace(",", "")))
        except (TypeError, ValueError):
            continue
        # Unit PTR/PTS style: paisa decimals in a typical rate band.
        if abs(v - int(v)) > 0.001 and 1.0 <= v < 1000.0:
            hits += 1
        elif _looks_money(raw, raw_text=str(raw)) and 1.0 <= v < 1000.0:
            hits += 1
    return seen >= 2 and hits >= max(2, int(0.6 * seen))


def _strip_trailing_empty_num_idxs(
    rows: Sequence[Dict[str, Any]],
    num_idxs: Sequence[int],
) -> List[int]:
    """Drop trailing numeric slots that are empty/zero on most product rows.

    Mixed Vision truncations sometimes park a rare Cl Value in the last slot
    while most rows are blank there — treat that as sparse and strip so
    Opening|Receipt|Sales|Sale Value can align.
    """
    idxs = [int(i) for i in num_idxs]
    product_rows = sum(
        1
        for row in (rows or [])
        if isinstance(row, dict) and not row.get("is_total_row")
    )
    # Small samples: only strip fully empty tails. Larger pages: strip sparse
    # tails (mixed Vision truncations parking a rare Cl Value in the last slot).
    if product_rows >= 8:
        min_fill = max(2, int(0.35 * product_rows))
    else:
        min_fill = 1
    while idxs:
        nonempty = 0
        for row in rows or []:
            if not isinstance(row, dict) or row.get("is_total_row"):
                continue
            cells = list(row.get("cells") or [])
            if idxs[-1] >= len(cells):
                continue
            raw = cells[idxs[-1]]
            if raw is None or str(raw).strip() in {"", "-", "—", "–", "0", "0.0", "0.00"}:
                continue
            nonempty += 1
        if nonempty == 0:
            idxs = idxs[:-1]
            continue
        # At most one sparse trailing Cl Value from mixed truncation.
        if (
            product_rows >= 8
            and nonempty < min_fill
            and (
                _layout_numeric_role(rows, idxs[-1]) == "v"
                or _col_has_sale_or_close_money(rows, idxs[-1])
            )
        ):
            idxs = idxs[:-1]
        break
    return idxs


def _peel_rate_and_prev_num_idxs(
    rows: Sequence[Dict[str, Any]],
    num_idxs: Sequence[int],
) -> Tuple[List[int], List[int], List[int]]:
    """Split numeric cols into (rate_idxs, prev/lms_idxs, movement_idxs)."""
    idxs = _strip_trailing_empty_num_idxs(rows, num_idxs)
    rate_idxs: List[int] = []
    prev_idxs: List[int] = []
    if not idxs:
        return rate_idxs, prev_idxs, []
    if _col_looks_unit_rate(rows, idxs[0]):
        rate_idxs.append(idxs[0])
        idxs = idxs[1:]
    targets = {
        len(_OPEN_RCPT_SALE_VALUE_CLOSE_WITH_FREE),
        len(_OPEN_RCPT_SALE_VALUE_CLOSE_FIELDS),
        len(_OPEN_RCPT_SALE_VALUE_CLOSE_NO_RTN),
        len(_OPEN_RCPT_SALE_SVALUE_TRUNC),
    }
    # Prev Last Sale / Previous Sale sit between Rate and Opening (qty-like).
    # Allow up to 4 peels so Rate + 2 prev + Free mid-band can hit len=10.
    peeled = 0
    while idxs and peeled < 4 and len(idxs) not in targets:
        smaller = [t for t in targets if t < len(idxs)]
        if not smaller:
            break
        # Before Rate is known, do not peel a money/rate column into Prev.
        if not rate_idxs and (
            _layout_numeric_role(rows, idxs[0]) == "v"
            or _col_looks_unit_rate(rows, idxs[0])
        ):
            break
        # After Rate, mixed pack/no-pack pages put rates in later slots for a
        # minority of rows — still peel toward Opening|…|Sale Value.
        prev_idxs.append(idxs[0])
        idxs = idxs[1:]
        peeled += 1
    return rate_idxs, prev_idxs, idxs


def _col_mostly_zero_or_empty(
    rows: Sequence[Dict[str, Any]],
    col_idx: int,
    *,
    min_frac: float = 0.6,
) -> bool:
    """True when most product rows are blank/zero in this column (Free/RTN)."""
    seen = 0
    empty = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if col_idx >= len(cells):
            continue
        seen += 1
        raw = cells[col_idx]
        if raw is None or str(raw).strip() in {"", "-", "—", "–", "0", "0.0", "0.00"}:
            empty += 1
    if seen < 2:
        return seen > 0 and empty == seen
    return empty >= max(2, int(min_frac * seen))


def _movement_looks_free_aware(
    rows: Sequence[Dict[str, Any]],
    move_idxs: Sequence[int],
) -> bool:
    """Sales|Free|Sales RTN|Sale Value mid-band (Free mostly empty, Sale Value money)."""
    if len(move_idxs) != len(_OPEN_RCPT_SALE_VALUE_CLOSE_WITH_FREE):
        return False
    sale_i, free_i, srtn_i, sval_i = (
        move_idxs[2],
        move_idxs[3],
        move_idxs[4],
        move_idxs[5],
    )
    if not _col_has_sale_or_close_money(rows, sval_i):
        return False
    # Free / Sales RTN must not be the money column.
    if _col_has_sale_or_close_money(rows, free_i):
        return False
    if _col_has_sale_or_close_money(rows, srtn_i):
        return False
    # Free is sparse; require a high empty ratio so a no-Free Sales digit
    # parked in this slot (e.g. sale=1) does not look like Free.
    if not _col_mostly_zero_or_empty(rows, free_i, min_frac=0.85):
        return False
    # Sales should carry at least as many non-empty cells as Free.
    sale_fill = 0
    free_fill = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        for idx, bucket in ((sale_i, "sale"), (free_i, "free")):
            if idx >= len(cells):
                continue
            raw = cells[idx]
            if raw is None or str(raw).strip() in {
                "",
                "-",
                "—",
                "–",
                "0",
                "0.0",
                "0.00",
            }:
                continue
            if bucket == "sale":
                sale_fill += 1
            else:
                free_fill += 1
    return sale_fill >= free_fill


def _try_open_rcpt_sale_value_close_layout(
    rows: Sequence[Dict[str, Any]],
    num_idxs: Sequence[int],
) -> Optional[Tuple[List[int], List[int], List[int], Tuple[str, ...]]]:
    """Map Opening|Receipt|Sales|…|Sale Value|…|Closing|Cl Value mid-bands.

    Returns (rate_idxs, prev_idxs, movement_idxs, field_tuple) or None.
    Does not invent digits.
    """
    if not _pack_rate_sale_value_layout_enabled():
        return None
    rate_idxs, prev_idxs, movement = _peel_rate_and_prev_num_idxs(rows, num_idxs)
    if len(movement) < 4:
        return None
    # Prefer not to steal classic OpQty|OpVal paired grids.
    if _num_idxs_look_qty_value_paired(rows, movement):
        return None
    n_free = len(_OPEN_RCPT_SALE_VALUE_CLOSE_WITH_FREE)
    n9 = len(_OPEN_RCPT_SALE_VALUE_CLOSE_FIELDS)
    # Prefer Free-aware exact width first — taking last-9 of a Free grid
    # parks Opening in lms and Sales under Free (sales_qty→0).
    if len(movement) == n_free and _col_has_closing_money(rows, movement[-1]):
        if _movement_looks_free_aware(rows, movement):
            return (
                rate_idxs,
                prev_idxs,
                list(movement),
                _OPEN_RCPT_SALE_VALUE_CLOSE_WITH_FREE,
            )
        # Peel stopped early on a no-Free grid — drop one lead into prev.
        return (
            rate_idxs,
            prev_idxs + [movement[0]],
            list(movement[1:]),
            _OPEN_RCPT_SALE_VALUE_CLOSE_FIELDS,
        )
    if len(movement) > n_free:
        use = list(movement[-n_free:])
        lead = list(movement[:-n_free])
        if _col_has_closing_money(rows, use[-1]) and _movement_looks_free_aware(
            rows, use
        ):
            return (
                rate_idxs,
                prev_idxs + lead,
                use,
                _OPEN_RCPT_SALE_VALUE_CLOSE_WITH_FREE,
            )
    if len(movement) == n9:
        if not _col_has_closing_money(rows, movement[-1]):
            return None
        return rate_idxs, prev_idxs, list(movement), _OPEN_RCPT_SALE_VALUE_CLOSE_FIELDS
    if len(movement) > n9:
        use = list(movement[-n9:])
        lead = list(movement[:-n9])
        if not _col_has_closing_money(rows, use[-1]):
            return None
        return rate_idxs, prev_idxs + lead, use, _OPEN_RCPT_SALE_VALUE_CLOSE_FIELDS
    if len(movement) == len(_OPEN_RCPT_SALE_VALUE_CLOSE_NO_RTN):
        if not _col_has_closing_money(rows, movement[-1]):
            return None
        return rate_idxs, prev_idxs, list(movement), _OPEN_RCPT_SALE_VALUE_CLOSE_NO_RTN
    if len(movement) == len(_ORIC_QTY_CLOSE_VALUE_SALE_VALUE):
        # ORIC qty grid + trailing Cl Val + Sale Val.
        # Last 2 columns must look like money; first 4 must look qty-only.
        if _col_has_sale_or_close_money(rows, movement[-2]) or _col_has_sale_or_close_money(rows, movement[-1]):
            # Verify first 4 do NOT look like money (they should be small ints).
            first_4_money = sum(
                1 for ci in movement[:4]
                if _col_has_sale_or_close_money(rows, ci, min_abs=100.0)
            )
            if first_4_money == 0:
                return rate_idxs, prev_idxs, list(movement), _ORIC_QTY_CLOSE_VALUE_SALE_VALUE
    if len(movement) == len(_OPEN_RCPT_SALE_SVALUE_TRUNC):
        # Truncated Vision rows: Opening|Receipt|Sales|Sale Value (last is money).
        if not _col_has_sale_or_close_money(rows, movement[-1]):
            return None
        if _col_looks_unit_rate(rows, movement[0]):
            return None
        return rate_idxs, prev_idxs, list(movement), _OPEN_RCPT_SALE_SVALUE_TRUNC
    return None


def _col_has_closing_money(rows: Sequence[Dict[str, Any]], col_idx: int) -> bool:
    return _col_has_sale_or_close_money(rows, col_idx, min_abs=1.0)


def _col_has_sale_or_close_money(
    rows: Sequence[Dict[str, Any]],
    col_idx: int,
    *,
    min_abs: float = 1.0,
) -> bool:
    hits = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if col_idx >= len(cells):
            continue
        raw = cells[col_idx]
        if raw is None or str(raw).strip() in {"", "-", "—", "–", "0", "0.0", "0.00"}:
            continue
        if _looks_money(raw, raw_text=str(raw)):
            hits += 1
            continue
        try:
            v = abs(float(str(raw).replace(",", "")))
        except (TypeError, ValueError):
            continue
        # Whole-rupee sale/closing values (1103, 6382, 7642).
        if v >= max(min_abs, 100.0) and abs(v - int(v)) <= 0.001:
            hits += 1
    return hits >= 1


def _pack_rate_sale_value_layout_enabled() -> bool:
    """STOCK_VISION_PACK_RATE_SALE_VALUE_LAYOUT — Opening/Receipt/Sale Value grid.

    Default ON. Fixes data-as-header continuation pages where Pack|Rate|Prev*
    precede Opening and Sale Value / Cl Value sit after Sales (not OpVal pairs).
    Kill switch: false.
    """
    return os.getenv(
        "STOCK_VISION_PACK_RATE_SALE_VALUE_LAYOUT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _infer_qty_value_canons_from_rows(
    rows: Sequence[Dict[str, Any]],
    column_count: int,
    header_texts: Optional[Sequence[Any]] = None,
) -> Optional[List[str]]:
    """Infer canonical column roles from cell contents (left-to-right geometry).

    Detects optional leading serial + product + optional pack, then assigns
    qty/value pairs. Exactly two pairs (no Opening/Receipt geometry) map to
    SALE+CLOSING. Four qty-only columns map opening→receipt→issue→closing.
    Four pairs map opening→purchase→sales→closing.

    When header_texts are provided, Rate / NRV / Age columns are reserved and
    never consume an opening→…→closing layout slot.
    """
    if column_count < 4:
        return None
    from services.stock_header_resolver import (
        ALIASES as _HEADER_ALIASES,
        _is_rate,
        normalize_header,
    )

    _non_qty_aliases = {
        normalize_header(a) for a in _HEADER_ALIASES.get("non_stock_qty", [])
    }
    headers = [normalize_header(h) for h in (header_texts or [])]

    def _header_rate_or_non_qty(col_i: int) -> Optional[str]:
        if col_i >= len(headers):
            return None
        ht = headers[col_i]
        if not ht:
            return None
        if _is_rate(ht):
            return "rate"
        tokens = set(ht.split())
        if ht in _non_qty_aliases or bool(tokens & _non_qty_aliases):
            return "ignore"
        return None

    votes: List[List[str]] = [[] for _ in range(column_count)]
    product_rows = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if len(cells) < column_count:
            cells = cells + [None] * (column_count - len(cells))
        kinds = [_classify_layout_cell(cells[i]) for i in range(column_count)]
        if "total" in kinds:
            continue
        if "product" not in kinds:
            continue
        product_rows += 1
        for i, kind in enumerate(kinds):
            votes[i].append(kind)
    if product_rows < 2:
        return None

    maj = [_majority_kind(v) for v in votes]
    # Find product column (first product majority).
    product_idx = next((i for i, k in enumerate(maj) if k == "product"), None)
    if product_idx is None:
        return None

    canons = ["ignore"] * column_count
    canons[product_idx] = "product_name"

    # Leading serial column immediately left of product.
    if product_idx > 0 and maj[product_idx - 1] in {
        "serial_or_small_int",
        "number",
    }:
        # Prefer serial when most values are small ints without decimals.
        serial_votes = votes[product_idx - 1]
        serial_like = sum(1 for k in serial_votes if k == "serial_or_small_int")
        if serial_like >= max(2, int(0.6 * len(serial_votes))):
            canons[product_idx - 1] = "ignore"  # serial
            # keep ignore; reason applied by caller

    # Pack immediately right of product.
    num_start = product_idx + 1
    if product_idx + 1 < column_count and maj[product_idx + 1] == "pack":
        canons[product_idx + 1] = "pack"
        num_start = product_idx + 2
    elif (
        product_idx + 2 < column_count
        and maj[product_idx + 1] == "serial_or_small_int"
        and not _col_looks_unit_rate(rows, product_idx + 1)
        and _col_looks_unit_rate(rows, product_idx + 2)
    ):
        # Bare pack qtys like "60"/"30" classify as small-int; next col is Rate.
        # Do not treat a Rate-majority column as pack (mixed pack/no-pack pages).
        canons[product_idx + 1] = "pack"
        num_start = product_idx + 2

    # Collect remaining columns that look numeric (or empty placeholders).
    # Skip Rate/NRV/Age headers so they never become opening_qty.
    num_idxs: List[int] = []
    for i in range(num_start, column_count):
        reserved = _header_rate_or_non_qty(i)
        if reserved is not None:
            canons[i] = reserved
            logger.info(
                "VISION_TABLE cell_layout skip rate/non_qty col=%s canon=%s",
                i,
                reserved,
            )
            continue
        kind = maj[i]
        if kind in {"number", "serial_or_small_int", None}:
            # None = mostly empty — still a placeholder column in the grid.
            nonempty = [k for k in votes[i] if k not in {"empty", "other"}]
            if kind is None and not nonempty:
                # Trailing all-empty columns after dump — stop.
                if num_idxs and len(num_idxs) >= 8:
                    break
                continue
            num_idxs.append(i)
        elif kind == "pack":
            # stray pack-like — skip
            continue
        elif kind == "product":
            # second product col — stop numeric region
            break
        else:
            if len(num_idxs) >= 8:
                break

    total_between = _total_qty_between_pairs_index(rows, num_idxs)
    if total_between is not None:
        canons[total_between] = "total_qty"
        num_idxs = [i for i in num_idxs if i != total_between]

    # Pack|Rate|Prev*|Opening|Receipt|Sales|Sale Value|…|Closing|Cl Value
    # before classic OpQty|OpVal / ORIC guesses (continuation data-as-headers).
    sale_value_layout = _try_open_rcpt_sale_value_close_layout(rows, num_idxs)
    if sale_value_layout is not None:
        rate_idxs, prev_idxs, move_idxs, fields = sale_value_layout
        for col_i in rate_idxs:
            canons[col_i] = "rate"
        for col_i in prev_idxs:
            canons[col_i] = "lms"
        for fi, col_i in enumerate(move_idxs):
            canons[col_i] = fields[fi]
        assigned = {c for c in canons if c != "ignore"}
        if "opening_qty" in assigned and "sales_value" in assigned:
            logger.info(
                "VISION_TABLE cell_layout_pack_rate_sale_value "
                "rate=%s prev=%s move=%s fields=%s",
                rate_idxs,
                prev_idxs,
                [(i, canons[i]) for i in move_idxs],
                list(fields),
            )
            return canons

    # Four numeric columns: either qty/value SALE+CLOSING or qty-only ORIC.
    if len(num_idxs) == 4:
        if _num_idxs_look_qty_value_paired(rows, num_idxs):
            for fi, col_i in enumerate(num_idxs[:4]):
                canons[col_i] = _SALE_CLOSING_LAYOUT_FIELDS[fi]
            assigned = {c for c in canons if c != "ignore"}
            if (
                "product_name" in assigned
                and "sales_qty" in assigned
                and "closing_qty" in assigned
            ):
                logger.info(
                    "VISION_TABLE cell_layout_sale_closing num_cols=%s cols=%s",
                    len(num_idxs),
                    [(i, canons[i]) for i in num_idxs[:4]],
                )
                return canons
            return None
        for fi, col_i in enumerate(num_idxs[:4]):
            canons[col_i] = _QTY_ONLY_ORIC_FIELDS[fi]
        assigned = {c for c in canons if c != "ignore"}
        if (
            "product_name" in assigned
            and "opening_qty" in assigned
            and "closing_qty" in assigned
        ):
            logger.info(
                "VISION_TABLE cell_layout_qty_only_oric num_cols=%s cols=%s",
                len(num_idxs),
                [(i, canons[i]) for i in num_idxs[:4]],
            )
            return canons
        return None

    # Five numeric columns with money pairs → SALE+CLOSING (+ trailing dump).
    if len(num_idxs) == 5:
        if not _num_idxs_look_qty_value_paired(rows, num_idxs):
            return None
        for fi, col_i in enumerate(num_idxs[:4]):
            canons[col_i] = _SALE_CLOSING_LAYOUT_FIELDS[fi]
        assigned = {c for c in canons if c != "ignore"}
        if (
            "product_name" in assigned
            and "sales_qty" in assigned
            and "closing_qty" in assigned
        ):
            logger.info(
                "VISION_TABLE cell_layout_sale_closing num_cols=%s cols=%s",
                len(num_idxs),
                [(i, canons[i]) for i in num_idxs[:4]],
            )
            return canons
        return None

    if len(num_idxs) < 6:
        return None

    # Leading Rate column (e.g. 84.15, 108.06…) before OpQty|OpVal|PurQty|…
    # Do not start _QTY_VALUE_LAYOUT_FIELDS on Rate — peel Rate so the 4 pairs align.
    qty_val_idxs = list(num_idxs)
    _lead_roles = (
        [_layout_numeric_role(rows, int(i)) for i in qty_val_idxs[:8]]
        if len(qty_val_idxs) >= 9
        else []
    )
    _shifted_roles = (
        [_layout_numeric_role(rows, int(i)) for i in qty_val_idxs[1:9]]
        if len(qty_val_idxs) >= 9
        else []
    )
    if (
        len(qty_val_idxs) >= 9
        and _col_looks_unit_rate(rows, qty_val_idxs[0])
        and not _num_idxs_look_qty_value_paired(rows, qty_val_idxs[:8])
        and (
            _num_idxs_look_qty_value_paired(rows, qty_val_idxs[1:9])
            or (
                _shifted_roles == ["q", "v", "q", "v", "q", "v", "q", "v"]
                and _lead_roles != ["q", "v", "q", "v", "q", "v", "q", "v"]
            )
        )
    ):
        canons[qty_val_idxs[0]] = "rate"
        qty_val_idxs = qty_val_idxs[1:]
        logger.info(
            "VISION_TABLE cell_layout_peel_rate_before_pairs rate_col=%s pairs=%s",
            num_idxs[0],
            qty_val_idxs[:8],
        )

    # Assign up to 8 qty/value fields; optional 9th dump stays ignore.
    for fi, col_i in enumerate(qty_val_idxs[:8]):
        canons[col_i] = _QTY_VALUE_LAYOUT_FIELDS[fi]

    # Require opening + at least one of purchase/sales/closing.
    assigned = {c for c in canons if c != "ignore"}
    if "opening_qty" not in assigned or "product_name" not in assigned:
        return None
    if not assigned & {"purchase_qty", "sales_qty", "closing_qty"}:
        return None
    return canons


def _product_col_looks_like_serial(
    columns: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
) -> bool:
    product_cols = [
        int(c["col_index"])
        for c in columns
        if isinstance(c, dict) and c.get("canonical") == "product_name"
    ]
    if not product_cols:
        return False
    pci = product_cols[0]
    serial_hits = 0
    product_hits = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if pci >= len(cells):
            continue
        kind = _classify_layout_cell(cells[pci])
        if kind == "serial_or_small_int":
            serial_hits += 1
        elif kind == "product":
            product_hits += 1
    return serial_hits >= 3 and serial_hits > product_hits


def _pack_token_parked_in_qty_column(
    columns: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
) -> bool:
    """True when packing tokens sit in the first qty column (missing pack header)."""
    qty_idx = next(
        (
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict)
            and c.get("canonical")
            in {"opening_qty", "purchase_qty", "sales_qty", "closing_qty"}
        ),
        None,
    )
    if qty_idx is None:
        return False
    # Prefer opening_qty specifically when present.
    for c in columns:
        if isinstance(c, dict) and c.get("canonical") == "opening_qty":
            try:
                qty_idx = int(c["col_index"])
            except (TypeError, ValueError):
                pass
            break
    pack_hits = 0
    numbered = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if qty_idx >= len(cells):
            continue
        kind = _classify_layout_cell(cells[qty_idx])
        if kind == "pack":
            pack_hits += 1
        elif kind in {"number", "serial_or_small_int"}:
            numbered += 1
    return pack_hits >= 2 and pack_hits >= numbered


def _ssa_pack_shift_guard_enabled() -> bool:
    """STOCK_VISION_SSA_PACK_SHIFT_GUARD — skip pack_shift on SSA purchase grids."""
    return os.getenv("STOCK_VISION_SSA_PACK_SHIFT_GUARD", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _vision_first_enabled() -> bool:
    """STOCK_VISION_FIRST — Vision qty authoritative for post-processing gates."""
    return os.getenv("STOCK_VISION_FIRST", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _banner_qty_reattach_enabled() -> bool:
    """STOCK_VISION_BANNER_QTY_REATTACH — reattach qty from skipped division banners."""
    return os.getenv("STOCK_VISION_BANNER_QTY_REATTACH", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _ssa_garbled_pack_repair_enabled() -> bool:
    """STOCK_VISION_SSA_GARBLED_PACK — treat OCR 60S→608 as pack on SSA grids."""
    return os.getenv("STOCK_VISION_SSA_GARBLED_PACK", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _ssa_focused_reread_enabled() -> bool:
    """STOCK_VISION_SSA_FOCUSED_REREAD — tight high-res crops for neighbor qty steals.

    Default ON. DUMP+SEP/AUG SSA qty|value photos often park LMS into sales_qty
    or shift receipt-heavy rows; focused crops re-read those rows by geometry.
    Kill switch: STOCK_VISION_SSA_FOCUSED_REREAD=false.
    """
    return os.getenv("STOCK_VISION_SSA_FOCUSED_REREAD", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _maybe_stamp_vision_first_snapshot(item: Dict[str, Any]) -> None:
    """Preserve mapped Vision qty before remap/OCR/recon when Vision-first is on."""
    if not _vision_first_enabled() or not isinstance(item, dict):
        return
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return
    snap = {
        "product_name": item.get("product_name"),
        "packing": item.get("packing"),
        "opening_qty": item.get("opening_qty"),
        "receipts_qty": item.get("receipts_qty"),
        "sales_qty": item.get("sales_qty"),
        "closing_qty": item.get("closing_qty"),
    }
    extra["vision_snapshot"] = snap
    logger.info(
        "VISION_FIRST_SNAPSHOT product=%r opening=%s sales=%s closing=%s",
        str(snap.get("product_name") or "")[:60],
        snap.get("opening_qty"),
        snap.get("sales_qty"),
        snap.get("closing_qty"),
    )


def _headers_look_like_medica_opstk_grid(columns: Sequence[Dict[str, Any]]) -> bool:
    """Medica Ultimate: OPSTK|PURCH|SALE|SALE VAL|IN/OT|STOCK|STK VAL.

    Not the compact OPSTK|OPV|PURC|PURCV qty|value pair grid. Used to keep
    continuation pages from forcing cell_layout_qty_value (which parks SALE
    under purchase and STK VAL under closing_qty).
    """
    blob = " ".join(
        str(c.get("header_text") or "")
        for c in (columns or [])
        if isinstance(c, dict)
    ).upper()
    if not blob.strip():
        return False
    compact = re.sub(r"[\s.]+", "", blob)
    has_opstk = "OPSTK" in compact
    has_purch = "PURCH" in compact
    has_sale_val = "SALEVAL" in compact or "SALESVALUE" in compact
    has_in_ot = "IN/OT" in blob or "INOT" in compact or "IN/OUT" in blob
    has_stk_val = "STKVAL" in compact or "STOCKVALUE" in compact or "STKVA" in compact
    has_sale = bool(re.search(r"\bSALE\b", blob))
    has_stock = bool(re.search(r"\bSTOCK\b", blob))
    # Compact OPSTK/OPV grids have OPV/PURCV/SALEV — leave those to BOX repair.
    if re.search(r"\bOPV\b|\bPURCV\b|\bSALEV\b|\bSTOCKV\b", blob):
        return False
    return bool(
        has_opstk
        and has_purch
        and has_sale
        and has_sale_val
        and has_in_ot
        and (has_stock or has_stk_val)
    )


def _fit_carry_columns_to_count(
    carry_cols: Sequence[Dict[str, Any]],
    column_count: int,
) -> List[Dict[str, Any]]:
    """Left-align prior-page columns onto this page's column_count."""
    by_idx = {
        int(c.get("col_index") or 0): dict(c)
        for c in (carry_cols or [])
        if isinstance(c, dict)
    }
    out: List[Dict[str, Any]] = []
    for i in range(max(0, int(column_count or 0))):
        if i in by_idx:
            item = dict(by_idx[i])
            item["col_index"] = i
            out.append(item)
        else:
            out.append(
                {
                    "col_index": i,
                    "header_text": "",
                    "canonical": "ignore",
                    "confidence": 0.0,
                    "is_value": False,
                    "reason": "medica_carry_pad",
                    "source": "carry",
                }
            )
    return out


def _headers_look_like_ssa_purchase_qty_grid(columns: Sequence[Dict[str, Any]]) -> bool:
    """OPENING/PURCHASES/…/TOTAL/SALES/CLOSING qty grid (no PACKING header).

    Pack size sits under ITEM DESCRIPTION on these sheets. Treating pack tokens
    in the opening column as a missing PACK header shifts TOTAL→sales and
    destroys the map — skip pack_shift for this layout.
    """
    from services.stock_header_resolver import normalize_header

    texts = [
        normalize_header(c.get("header_text") or "")
        for c in (columns or [])
        if isinstance(c, dict)
    ]
    if not texts:
        return False
    # MR Report OPENING STK|PUR FREE|SALE FREE|VALUE — not SSA purchase qty.
    blob = " ".join(texts)
    if re.search(r"pur\s*free|purchase\s*free|sale\s*free|sales\s*free", blob) and (
        re.search(r"opening\s*stk|opening\s*value|opening\s*stock", blob)
        or re.search(r"closing\s*value|closing\s*stock", blob)
    ):
        return False
    markers = 0
    if any("opening" in t for t in texts):
        markers += 1
    if any("purchase" in t for t in texts):
        markers += 1
    if any(t == "total" or "total stock" in t or "total stk" in t for t in texts):
        markers += 1
    if any(t in {"sale", "sales"} or t.startswith("sale ") for t in texts):
        markers += 1
    if any("closing" in t for t in texts):
        markers += 1
    if any("return" in t or t in {"repl", "others", "other"} for t in texts):
        markers += 1
    return markers >= 4


def _headers_look_like_ssa_oric_qty_grid(columns: Sequence[Dict[str, Any]]) -> bool:
    """Qty-only OPENING / RECEIPT|ISSUE|SALE / CLOSING (dashes common)."""
    from services.stock_header_resolver import normalize_header

    texts = [
        normalize_header(c.get("header_text") or "")
        for c in (columns or [])
        if isinstance(c, dict)
    ]
    if not texts:
        return False
    has_open = any("opening" in t or t in {"op", "opn", "opstk"} for t in texts)
    has_close = any("closing" in t or t in {"close", "cl", "bal"} for t in texts)
    has_mid = any(
        any(token in t for token in ("receipt", "issue", "sale", "purch"))
        for t in texts
    )
    # Exclude VALUE bands — those use the purchase-grid / pair path.
    if any("val" in t for t in texts):
        return False
    return bool(has_open and has_close and has_mid)


def _headers_look_like_ssa_qty_value_dump(columns: Sequence[Dict[str, Any]]) -> bool:
    """OPENING/RECEIPT/ISSUE/CLOSING × QTY|VALUE (+ DUMP/SEP LMS)."""
    blob = " ".join(
        str(c.get("header_text") or "")
        for c in (columns or [])
        if isinstance(c, dict)
    ).upper()
    if not blob.strip():
        return False
    if not re.search(r"VALUE", blob):
        return False
    hits = sum(
        1
        for pat in (r"OPEN", r"RECE", r"ISSUE", r"CLOS", r"\bDUMP\b", r"\bQTY\b")
        if re.search(pat, blob)
    )
    return hits >= 3

def _missing_box_before_opstk_enabled() -> bool:
    """STOCK_VISION_MISSING_BOX_BEFORE_OPSTK — insert ignore BOX when Vision drops it.

    Default ON. Compact OPSTK|OPV|PURC|PURCV|SALE|SALEV|STOCK|STOCKV grids print
    a BOX case-size column between Pack and OPSTK; omitting it left-shifts every
    qty/value. Kill switch: STOCK_VISION_MISSING_BOX_BEFORE_OPSTK=false.
    """
    return os.getenv(
        "STOCK_VISION_MISSING_BOX_BEFORE_OPSTK", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _headers_are_opstk_opv_pair_grid(columns: Sequence[Dict[str, Any]]) -> bool:
    """True for compact OPSTK/OPV/…/STOCK/STOCKV paired headers (BOX optional)."""
    texts = [
        re.sub(r"\s+", "", normalize_header(c.get("header_text") or ""))
        for c in columns
        if isinstance(c, dict)
    ]
    joined = " ".join(texts)
    compact = "".join(texts)
    if "box" in texts:
        return False
    has_pair = (
        ("opstk" in texts or "opstk" in compact)
        and ("opv" in texts or re.search(r"(?:^|[^a-z])opv(?:[^a-z]|$)", joined))
        and ("purcv" in texts or "purcv" in compact)
        and ("salev" in texts or "salev" in compact)
        and ("stockv" in texts or "stockv" in compact)
    )
    return bool(has_pair)


def _box_shift_votes_on_opstk_grid(
    columns: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
) -> Tuple[int, int]:
    """Return (shift_hits, checked) when OPV money sits under PURC after a BOX miss."""
    oq_idx = next(
        (
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict) and c.get("canonical") == "opening_qty"
        ),
        None,
    )
    if oq_idx is None:
        return 0, 0
    hits = 0
    checked = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        # Need BOX + OPSTK + OPV under current oq, oq+1, oq+2.
        if oq_idx + 2 >= len(cells):
            continue
        box_raw = cells[oq_idx]
        opstk_raw = cells[oq_idx + 1]
        opv_raw = cells[oq_idx + 2]
        box_n = parse_number(box_raw, allow_internal_spaces=True)
        opstk_n = parse_number(opstk_raw, allow_internal_spaces=True)
        opv_n = parse_number(opv_raw, allow_internal_spaces=True)
        if box_n is None or opstk_n is None or opv_n is None:
            continue
        checked += 1
        box_whole = abs(box_n - int(box_n)) <= 0.001
        opstk_whole = abs(opstk_n - int(opstk_n)) <= 0.001
        opv_money = abs(opv_n - int(opv_n)) > 0.001 or (
            opv_n >= 100 and opstk_n < opv_n
        )
        if box_whole and opstk_whole and opv_money and opstk_n < 5000:
            hits += 1
    return hits, checked


def _repair_missing_box_before_opstk(
    columns: List[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """When Vision drops BOX before OPSTK, shift qty/value canons one slot right.

    Does not invent digits — only remaps headers so printed BOX sits on ignore
    and OPSTK..STOCKV line up with the cells Vision already emitted.
    """
    if not _missing_box_before_opstk_enabled():
        return columns
    if not _headers_are_opstk_opv_pair_grid(columns):
        return columns
    if any(
        isinstance(c, dict)
        and re.sub(r"\s+", "", normalize_header(c.get("header_text") or ""))
        == "box"
        for c in columns
    ):
        return columns
    hits, checked = _box_shift_votes_on_opstk_grid(columns, rows)
    if checked < 2 or hits < max(2, int(0.6 * checked)):
        return columns

    ordered = sorted(
        [dict(c) for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    oq_pos = next(
        (i for i, c in enumerate(ordered) if c.get("canonical") == "opening_qty"),
        None,
    )
    if oq_pos is None:
        return columns

    tail = [c.get("canonical") for c in ordered[oq_pos:]]
    ordered[oq_pos]["canonical"] = "ignore"
    ordered[oq_pos]["is_value"] = False
    ordered[oq_pos]["confidence"] = 0.9
    ordered[oq_pos]["reason"] = "missing_box_before_opstk"
    ordered[oq_pos]["source"] = "box_shift"
    if not str(ordered[oq_pos].get("header_text") or "").strip():
        ordered[oq_pos]["header_text"] = "BOX"

    for offset, canon in enumerate(tail):
        dest = oq_pos + 1 + offset
        if dest >= len(ordered):
            break
        ordered[dest]["canonical"] = canon
        ordered[dest]["is_value"] = str(canon).endswith("_value")
        ordered[dest]["confidence"] = 0.85
        ordered[dest]["reason"] = "missing_box_before_opstk"
        ordered[dest]["source"] = "box_shift"

    errors.append("MISSING_BOX_BEFORE_OPSTK")
    logger.info(
        "VISION_TABLE MISSING_BOX_BEFORE_OPSTK hits=%s/%s cols=%s",
        hits,
        checked,
        [(c.get("col_index"), c.get("header_text"), c.get("canonical")) for c in ordered],
    )
    return ordered


def _headers_look_like_ssa_ori_amount_grid(columns: Sequence[Dict[str, Any]]) -> bool:
    """Opening/Receipt/Issues/Closing with Sales/Closing amount (Box optional)."""
    from services.stock_header_resolver import normalize_header

    texts = [
        normalize_header(c.get("header_text") or "")
        for c in (columns or [])
        if isinstance(c, dict)
    ]
    if not texts:
        return False
    if any(t == "box" for t in texts):
        return False
    # Pack|Rate|Previous Last Sale|Opening|Receipt|Sales|Free|Sale Value|Cl Value
    # is not a missing-BOX SSA grid — zero rows falsely vote for a one-slot shift.
    if any(
        "previous last sale" in t
        or t in {"previous sale", "prev sale", "prev last sale"}
        or t in {"sale value", "cl value", "sales rtn", "purchase rtn", "nonmove qty"}
        or t == "free"
        for t in texts
    ):
        return False
    has_open = any("opening" in t or t in {"op", "opn"} for t in texts)
    has_receipt = any("receipt" in t for t in texts)
    has_issue = any("issue" in t or "sale" in t for t in texts)
    has_close = any("closing" in t or t in {"close", "cl"} for t in texts)
    has_amount = any(
        "amount" in t or t.endswith("value") or "val" in t for t in texts
    )
    return bool(has_open and has_receipt and has_issue and has_close and has_amount)


def _box_shift_votes_on_ori_amount_grid(
    columns: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
) -> Tuple[int, int]:
    """Vote when opening cells are Box=1 and Op+Rc−Sa≈Cl after a one-slot shift."""
    oq_idx = next(
        (
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict) and c.get("canonical") == "opening_qty"
        ),
        None,
    )
    if oq_idx is None:
        return 0, 0
    hits = 0
    checked = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        # Need Box + Opening + Receipt + Issues + Closing under oq..oq+4.
        if oq_idx + 4 >= len(cells):
            continue
        nums = [
            parse_number(cells[oq_idx + i], allow_internal_spaces=True)
            for i in range(5)
        ]
        if any(n is None for n in nums):
            continue
        box_n, open_n, rec_n, sale_n, close_n = nums  # type: ignore[misc]
        checked += 1
        # Real case-size BOX is a small positive whole; blank/zero openings on
        # Pack|Rate grids must not count as a missing BOX vote.
        box_whole = abs(box_n - int(box_n)) <= 0.001 and 1 <= box_n <= 24
        if not box_whole:
            continue
        # All-zero movement rows always "balance" — ignore them.
        if open_n == 0 and rec_n == 0 and sale_n == 0 and close_n == 0:
            continue
        # Shifted identity: Opening+Receipt−Issues ≈ Closing
        if abs((open_n + rec_n - sale_n) - close_n) <= 0.51:
            hits += 1
    return hits, checked


def _repair_missing_box_before_opening(
    columns: List[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """When Vision drops BOX before Opening, shift qty/value canons one slot right."""
    if not _missing_box_before_opstk_enabled():
        return columns
    if not _headers_look_like_ssa_ori_amount_grid(columns):
        return columns
    hits, checked = _box_shift_votes_on_ori_amount_grid(columns, rows)
    if checked < 2 or hits < max(2, int(0.6 * checked)):
        return columns

    ordered = sorted(
        [dict(c) for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    oq_pos = next(
        (i for i, c in enumerate(ordered) if c.get("canonical") == "opening_qty"),
        None,
    )
    if oq_pos is None:
        return columns

    tail = [c.get("canonical") for c in ordered[oq_pos:]]
    ordered[oq_pos]["canonical"] = "ignore"
    ordered[oq_pos]["is_value"] = False
    ordered[oq_pos]["confidence"] = 0.9
    ordered[oq_pos]["reason"] = "missing_box_before_opening"
    ordered[oq_pos]["source"] = "box_shift"
    if not str(ordered[oq_pos].get("header_text") or "").strip():
        ordered[oq_pos]["header_text"] = "BOX"

    for offset, canon in enumerate(tail):
        dest = oq_pos + 1 + offset
        if dest >= len(ordered):
            break
        ordered[dest]["canonical"] = canon
        ordered[dest]["is_value"] = str(canon).endswith("_value")
        ordered[dest]["confidence"] = 0.85
        ordered[dest]["reason"] = "missing_box_before_opening"
        ordered[dest]["source"] = "box_shift"

    errors.append("MISSING_BOX_BEFORE_OPENING")
    logger.info(
        "VISION_TABLE MISSING_BOX_BEFORE_OPENING hits=%s/%s cols=%s",
        hits,
        checked,
        [(c.get("col_index"), c.get("header_text"), c.get("canonical")) for c in ordered],
    )
    return ordered


def _missing_item_before_pack_repair_enabled() -> bool:
    """STOCK_VISION_MISSING_ITEM_BEFORE_PACK — unlabeled ITEM under PACK header.

    Default ON. Qty-only FREE/P.RETURN grids sometimes omit ITEM chrome; Vision
    labels col0 as PACK while cells remain name|pack|opening|…|sale|…|closing.
    SALE/CLOSING stay put — only remint leading canons. Kill switch: false.
    """
    return os.getenv(
        "STOCK_VISION_MISSING_ITEM_BEFORE_PACK", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _missing_item_before_pack_votes(
    columns: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
) -> Tuple[int, int]:
    """Hits/checked when col0 looks like product and col1 looks like pack."""
    ordered = sorted(
        [c for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    if len(ordered) < 7:
        return 0, 0
    if any(c.get("canonical") == "product_name" for c in ordered):
        return 0, 0
    if str(ordered[0].get("canonical") or "") != "pack":
        return 0, 0
    if str(ordered[1].get("canonical") or "") != "opening_qty":
        return 0, 0
    if str(ordered[2].get("canonical") or "") not in {
        "purchase_qty",
        "receipts_qty",
    }:
        return 0, 0
    sale_idxs = [
        int(c.get("col_index") or 0)
        for c in ordered
        if str(c.get("canonical") or "") == "sales_qty"
    ]
    # Leading remap covers indices 0..5; SALE must sit at index ≥6.
    if not sale_idxs or min(sale_idxs) < 6:
        return 0, 0
    pack_i = int(ordered[0].get("col_index") or 0)
    open_i = int(ordered[1].get("col_index") or 0)
    hits = 0
    checked = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if pack_i >= len(cells) or open_i >= len(cells):
            continue
        k0 = _classify_layout_cell(cells[pack_i])
        if k0 in {"empty", "total"}:
            continue
        checked += 1
        k1 = _classify_layout_cell(cells[open_i])
        if k0 == "product" and k1 == "pack":
            hits += 1
    return hits, checked


def _repair_missing_item_before_pack(
    columns: List[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """When ITEM has no header, Vision starts at PACK over name|pack|opening cells.

    Remints canons on cols 0..5 only: product_name|pack|opening|purchase|free|pret.
    SALE/CLOSING indices stay put so printed sale/closing qty are not shifted.
    """
    if not _missing_item_before_pack_repair_enabled():
        return columns
    if not _column_map_item_pack_free_return(columns):
        return columns
    hits, checked = _missing_item_before_pack_votes(columns, rows)
    if checked < 2 or hits < max(2, int(0.6 * checked)):
        return columns

    ordered = sorted(
        [dict(c) for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    left = [c.get("canonical") for c in ordered[:6]]
    ordered[0]["canonical"] = "product_name"
    ordered[0]["is_value"] = False
    ordered[0]["confidence"] = 0.9
    ordered[0]["reason"] = "missing_item_before_pack"
    ordered[0]["source"] = "missing_item_before_pack"
    if not str(ordered[0].get("header_text") or "").strip():
        ordered[0]["header_text"] = "ITEM"
    for i in range(1, 6):
        ordered[i]["canonical"] = left[i - 1]
        ordered[i]["is_value"] = False
        ordered[i]["confidence"] = 0.85
        ordered[i]["reason"] = "missing_item_before_pack"
        ordered[i]["source"] = "missing_item_before_pack"

    errors.append("MISSING_ITEM_BEFORE_PACK")
    logger.info(
        "VISION_TABLE MISSING_ITEM_BEFORE_PACK hits=%s/%s cols=%s",
        hits,
        checked,
        [
            (c.get("col_index"), c.get("header_text"), c.get("canonical"))
            for c in ordered
        ],
    )
    return ordered


def _shift_pack_out_of_qty_headers(
    columns: List[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """When packing tokens sit in opening_qty, insert pack and shift qty/value right.

    Does not invent cell values — only repairs the header→column map so printed
    pack tokens are not parsed as quantities.
    """
    if not _cell_layout_repair_enabled():
        return columns
    if _ssa_pack_shift_guard_enabled() and _headers_look_like_ssa_purchase_qty_grid(
        columns
    ):
        logger.info(
            "VISION_TABLE pack_shift_skipped reason=ssa_purchase_qty_grid cols=%s",
            [
                (c.get("col_index"), c.get("header_text"), c.get("canonical"))
                for c in columns
                if isinstance(c, dict)
            ][:16],
        )
        return columns
    if not _pack_token_parked_in_qty_column(columns, rows):
        return columns
    if any(c.get("canonical") == "pack" for c in columns if isinstance(c, dict)):
        return columns

    ordered = sorted(
        [dict(c) for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    oq_pos = next(
        (i for i, c in enumerate(ordered) if c.get("canonical") == "opening_qty"),
        None,
    )
    if oq_pos is None:
        return columns

    # Canonicals from opening_qty onward shift one column to the right.
    tail = [c.get("canonical") for c in ordered[oq_pos:]]
    ordered[oq_pos]["canonical"] = "pack"
    ordered[oq_pos]["is_value"] = False
    ordered[oq_pos]["confidence"] = 0.9
    ordered[oq_pos]["reason"] = "pack_shift_from_qty"
    ordered[oq_pos]["source"] = "cell_layout"

    for offset, canon in enumerate(tail):
        dest = oq_pos + 1 + offset
        if dest >= len(ordered):
            break
        ordered[dest]["canonical"] = canon
        ordered[dest]["is_value"] = str(canon).endswith("_value")
        ordered[dest]["confidence"] = 0.85
        ordered[dest]["reason"] = "pack_shift_from_qty"
        ordered[dest]["source"] = "cell_layout"

    errors.append("PACK_SHIFT_FROM_QTY")
    logger.info(
        "VISION_TABLE pack_shift_from_qty cols=%s",
        [(c.get("col_index"), c.get("canonical")) for c in ordered],
    )
    return ordered


def _repair_ssa_sale_return_before_repl(
    columns: List[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """Bare SALE before REPL./OTHERS is SALE RETURN when a later SALES exists.

    Vision word-splits SALE RETURN → SALE and maps it to sales_qty, so the
    real SALES column after TOTAL STOCK is ignored or zero-filled.
    """
    if not _ssa_pack_shift_guard_enabled():
        return columns
    if not _headers_look_like_ssa_purchase_qty_grid(columns):
        return columns
    from services.stock_header_resolver import normalize_header

    ordered = sorted(
        [dict(c) for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    canons = [str(c.get("canonical") or "") for c in ordered]
    texts = [normalize_header(c.get("header_text") or "") for c in ordered]
    # Need a true SALES label after TOTAL, not only the early SALE fragment.
    sales_positions = [
        i
        for i, (canon, ht) in enumerate(zip(canons, texts))
        if canon == "sales_qty" or ht in {"sale", "sales"}
    ]
    if len(sales_positions) < 2:
        return columns
    first = sales_positions[0]
    if first + 1 >= len(ordered):
        return columns
    nxt = texts[first + 1]
    if not (
        nxt.startswith("repl")
        or nxt in {"others", "other", "return", "rtn"}
        or "return" in nxt
    ):
        return columns
    # Later sales label should sit at/after TOTAL STOCK.
    has_total = any(
        t == "total" or "total stock" in t or "total stk" in t for t in texts
    )
    if not has_total:
        return columns
    later_after_total = False
    seen_total = False
    for i, ht in enumerate(texts):
        if ht == "total" or "total stock" in ht or "total stk" in ht:
            seen_total = True
            continue
        if seen_total and i in sales_positions and i != first:
            later_after_total = True
            break
        if seen_total and ht in {"sales", "sale"} and i != first:
            later_after_total = True
            break
    if not later_after_total:
        return columns
    ordered[first]["canonical"] = "sales_return_qty"
    ordered[first]["is_value"] = False
    ordered[first]["confidence"] = 0.85
    ordered[first]["reason"] = "ssa_sale_return_before_repl"
    ordered[first]["source"] = "ssa_header_repair"
    errors.append("SSA_SALE_RETURN_BEFORE_REPL")
    logger.info(
        "VISION_TABLE ssa_sale_return_before_repl col_index=%s header_text=%r",
        ordered[first].get("col_index"),
        ordered[first].get("header_text"),
    )
    # Rebuild list preserving original object identity by col_index order.
    by_idx = {int(c.get("col_index") or 0): c for c in ordered}
    return [by_idx[k] for k in sorted(by_idx)]


def _repair_ssa_missing_sales_after_total(
    columns: List[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """When Vision drops the SALES header after TOTAL STOCK, recover sales_qty.

    Printed order is … TOTAL STOCK | SALES | PURCHASE RETURN | … CLOSING.
    Fragmented headers sometimes emit TOTAL then PURCHASE/REPL with no SALES
    label, so the sales digits land on ignore and sales_qty stays missing.
    """
    if not _ssa_pack_shift_guard_enabled():
        return columns
    if not _headers_look_like_ssa_purchase_qty_grid(columns):
        return columns
    ordered = sorted(
        [dict(c) for c in columns if isinstance(c, dict)],
        key=lambda c: int(c.get("col_index") or 0),
    )
    canons = [str(c.get("canonical") or "") for c in ordered]
    if "sales_qty" in canons or "total_qty" not in canons:
        return columns
    try:
        total_pos = canons.index("total_qty")
    except ValueError:
        return columns
    for pos in range(total_pos + 1, min(total_pos + 3, len(ordered))):
        from services.stock_header_resolver import normalize_header

        ht = normalize_header(ordered[pos].get("header_text") or "")
        canon = str(ordered[pos].get("canonical") or "")
        # Do not steal a real closing column.
        if "closing" in ht or canon == "closing_qty":
            break
        if canon in {"ignore", "purchase_qty", "purchase_return_qty", "purchase_value"} or ht in {
            "purchase",
            "purchases",
            "sale",
            "sales",
            "repl",
            "others",
            "other",
        }:
            ordered[pos]["canonical"] = "sales_qty"
            ordered[pos]["is_value"] = False
            ordered[pos]["confidence"] = 0.8
            ordered[pos]["reason"] = "ssa_missing_sales_after_total"
            ordered[pos]["source"] = "ssa_sales_repair"
            errors.append("SSA_MISSING_SALES_AFTER_TOTAL")
            logger.info(
                "VISION_TABLE ssa_missing_sales_after_total col_index=%s "
                "header_text=%r",
                ordered[pos].get("col_index"),
                ordered[pos].get("header_text"),
            )
            return ordered
    return columns


def _group_wise_row_closing_shift_enabled() -> bool:
    """Reuse STOCK_HEADER_GROUP_WISE_SEQUENCE for per-row Free-column collapse."""
    return os.getenv("STOCK_HEADER_GROUP_WISE_SEQUENCE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _columns_use_group_wise_sequence(columns: Sequence[Dict[str, Any]]) -> bool:
    if any(
        isinstance(c, dict)
        and c.get("reason")
        in {"group_wise_sales_sequence", "group_wise_opvalue_sequence"}
        for c in columns
    ):
        return True
    return _columns_look_like_group_wise_opvalue_layout(columns)


def _columns_look_like_group_wise_opvalue_layout(
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """True for OpValue|Pur|Free|Val|Rtn|Sales|Free|Val|Cl|ClVal grids.

    Pairing may already assign purchase_qty/value + sales_qty/value without
    setting reason=group_wise_opvalue_sequence; row repairs still need the
    Free/Rtn mid-span.
    """
    canons = {
        str(c.get("canonical") or "")
        for c in columns
        if isinstance(c, dict)
    }
    return {
        "opening_value",
        "purchase_qty",
        "purchase_value",
        "purchase_return_qty",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    }.issubset(canons) and bool(canons & {"free_in_qty", "free_out_qty"})


def _nonzero_field_number(raw: Any) -> Optional[float]:
    if raw is None or str(raw).strip() in {"", "-", "—", "–"}:
        return None
    parsed = parse_number(raw, allow_internal_spaces=True)
    if parsed is None:
        return None
    try:
        val = float(parsed)
    except (TypeError, ValueError):
        return None
    if abs(val) < 1e-9:
        return None
    return val


def _field_looks_qty_text(raw: Any) -> bool:
    """Integer-like qty text (allows large wholes such as 1200 / 2031)."""
    if raw is None or str(raw).strip() in {"", "-", "—", "–"}:
        return False
    parsed = parse_number(raw, allow_internal_spaces=True)
    if parsed is None:
        return False
    try:
        val = float(parsed)
    except (TypeError, ValueError):
        return False
    return abs(val - round(val)) < 0.001


def _field_looks_money_text(raw: Any) -> bool:
    """Money-like cell text using the shared money heuristic."""
    if raw is None or str(raw).strip() in {"", "-", "—", "–"}:
        return False
    return _looks_money(raw, raw_text=str(raw))


def _synthetic_group_wise_rtn_col_index(
    columns: Sequence[Dict[str, Any]],
) -> Optional[int]:
    """Return col_index of a resolver-inserted Purchase Rtn column, if any.

    ``resolve_columns`` may strip ``synthetic`` / custom reasons when it
    rewrites mid-span roles, so also match the inserted header text
    ``Purchase Rtn. Qty`` under ``purchase_return_qty``.
    """
    for c in columns or []:
        if not isinstance(c, dict):
            continue
        if c.get("canonical") != "purchase_return_qty":
            continue
        reason = str(c.get("reason") or "")
        header = str(c.get("header_text") or "").strip()
        inserted = bool(c.get("synthetic")) or reason in {
            "group_wise_opvalue_insert_rtn",
        }
        # Exact header stamped by _apply_group_wise_opvalue_sequence insert.
        if not inserted and re.fullmatch(
            r"(?i)purchase\s*rtn\.?\s*qty", header
        ):
            inserted = reason.startswith("group_wise_opvalue")
        if not inserted:
            continue
        try:
            return int(c.get("col_index"))
        except (TypeError, ValueError):
            return None
    return None


def _align_cells_insert_missing_group_wise_rtn(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int, bool]:
    """Insert a null under synthetic Purchase Rtn when Vision omitted that cell.

    Does not shift printed digits into adjacent semantic columns: the existing
    cell list already holds Pur|Free|Val|Sales|… and the missing Rtn slot is
    restored at its header index. Trailing Closing Value is never padded away.
    """
    rtn_i = _synthetic_group_wise_rtn_col_index(columns)
    if rtn_i is None:
        return cells, column_count, False
    expected = max(int(column_count or 0), len(columns or []))
    if len(cells) >= expected:
        return cells, expected, False
    if len(cells) != expected - 1:
        return cells, column_count, False
    if rtn_i < 0 or rtn_i > len(cells):
        return cells, column_count, False
    out = list(cells)
    out.insert(rtn_i, None)
    logger.info(
        "VISION_TABLE group_wise_insert_rtn_cell at_col=%s cells=%s->%s",
        rtn_i,
        len(cells),
        len(out),
    )
    return out, expected, True


def _flag_group_wise_collapsed_closing_slots(
    fields: Dict[str, Optional[str]],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Mark COLUMN_ASSIGNMENT_SUSPECTED when Cl slots are empty but Sales holds money.

    Never reassigns digits across columns — missing Closing Value / shifted
    Sales must be fixed by emitting the omitted physical column, not by
    sliding values sideways to satisfy row length.
    """
    if not _columns_look_like_group_wise_opvalue_layout(columns):
        return False
    if "sales_qty" not in fields:
        return False
    closing = _nonzero_field_number(fields.get("closing_qty"))
    closing_val = _nonzero_field_number(fields.get("closing_value"))
    if closing is not None or closing_val is not None:
        return False
    sales_raw = fields.get("sales_qty")
    free_raw = fields.get("free_out_qty")
    sv_raw = fields.get("sales_value")
    rtn_raw = fields.get("purchase_return_qty")
    if not (
        _field_looks_money_text(sales_raw)
        and _field_looks_qty_text(free_raw)
        and _field_looks_money_text(sv_raw)
    ):
        return False
    # Optional: rtn holding a qty while sales holds money is the classic
    # left-shift symptom after a dropped blank Rtn/Free column.
    if rtn_raw not in (None, "") and not _field_looks_qty_text(rtn_raw):
        return False
    fields["_group_wise_collapse_sales_missing"] = "1"
    logger.info(
        "VISION_TABLE group_wise_collapsed_closing_flagged "
        "sales_qty=%s free_out=%s sales_value=%s (no value shift)",
        sales_raw,
        free_raw,
        sv_raw,
    )
    return True


def _repair_group_wise_purchase_value_rtn_shift(
    fields: Dict[str, Optional[str]],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Recover Purchase Value when Vision parks it under Purchase Rtn / Free.

    Printed Group Wise money grids are Pur Qty | Free | Value | Rtn Qty | …
    A one-cell left shift after Pur Qty parks Free under Value and Value under
    Rtn (all printed Rtn cells are 0 on these sheets). Never invents digits —
    only reassigns already-extracted cell text.
    """
    canons = {
        str(c.get("canonical") or "")
        for c in columns
        if isinstance(c, dict)
    }
    if "purchase_value" not in canons:
        return False

    def _num(raw: Any) -> Optional[float]:
        return parse_number(raw) if raw not in (None, "") else None

    pur_val = _num(fields.get("purchase_value"))
    rtn = _num(fields.get("purchase_return_qty"))
    free_in = _num(fields.get("free_in_qty"))
    val_empty = pur_val is None or abs(float(pur_val)) < 0.005

    # Case 1: Free holds money, Value empty — blank Free was dropped and Value
    # slid left into the Free slot (Pur Qty | Value | 0 | Rtn …).
    if (
        "free_in_qty" in canons
        and free_in is not None
        and _field_looks_money_text(fields.get("free_in_qty"))
        and val_empty
    ):
        fields["purchase_value"] = fields.get("free_in_qty")
        fields["free_in_qty"] = "0"
        # If Rtn also looks like money residue, clear to blank/0 — do not move
        # it into Sales (never sideways-shift Sales/Cl to pad length).
        if (
            "purchase_return_qty" in canons
            and rtn is not None
            and _field_looks_money_text(fields.get("purchase_return_qty"))
        ):
            fields["purchase_return_qty"] = "0"
        logger.info(
            "VISION_TABLE group_wise_purchase_value_in_free "
            "purchase_value=%s free_in=0",
            fields.get("purchase_value"),
        )
        return True

    if "purchase_return_qty" not in canons:
        return False
    if rtn is None or abs(float(rtn)) < 0.005:
        return False
    # Case 2: Rtn holding money while Value empty/small qty-like.
    rtn_looks_money = (abs(float(rtn) - round(float(rtn))) > 0.001) or abs(
        float(rtn)
    ) >= 100.0
    if not rtn_looks_money:
        return False
    val_looks_free = (
        pur_val is not None
        and 0 < abs(float(pur_val)) < 100
        and abs(float(pur_val) - round(float(pur_val))) < 0.001
    )
    free_empty = free_in is None or abs(float(free_in)) < 0.005
    if not (val_empty or (val_looks_free and free_empty)):
        return False

    if val_looks_free and free_empty and "free_in_qty" in canons:
        fields["free_in_qty"] = fields.get("purchase_value")
    fields["purchase_value"] = fields.get("purchase_return_qty")
    fields["purchase_return_qty"] = "0"
    logger.info(
        "VISION_TABLE group_wise_purchase_value_rtn_shift free_in=%s "
        "purchase_value=%s purchase_return=0",
        fields.get("free_in_qty"),
        fields.get("purchase_value"),
    )
    return True


def _realign_group_wise_row_fields(
    fields: Dict[str, Optional[str]],
    columns: Sequence[Dict[str, Any]],
    cells: Optional[Sequence[Any]] = None,
) -> bool:
    """Per-row: recover Sales/Cl.Stock when Vision shifts digits across Free cols.

    Full-width rows (Cl.Stock filled) are untouched. Collapsed rows keep the same
    printed digits but reassign sales_qty/closing_qty from the Sales→Cl span.
    """
    if not _group_wise_row_closing_shift_enabled():
        return False
    if not _columns_use_group_wise_sequence(columns):
        return False
    if "sales_qty" not in fields or "closing_qty" not in fields:
        return False

    closing = _nonzero_field_number(fields.get("closing_qty"))
    if closing is not None:
        return False

    sales = _nonzero_field_number(fields.get("sales_qty"))
    sret = _nonzero_field_number(fields.get("sales_return_qty"))
    free_out = _nonzero_field_number(fields.get("free_out_qty"))

    # Case A: Sales Ret + Sales Qty slots both filled, Free/Cl empty.
    if sales is not None and sret is not None and free_out is None:
        fields["closing_qty"] = fields.get("sales_qty")
        fields["sales_qty"] = fields.get("sales_return_qty")
        fields["sales_return_qty"] = "0"
        logger.info(
            "VISION_TABLE group_wise_row_closing_shift sales=%s closing=%s "
            "(from sales_return/sales slots)",
            fields.get("sales_qty"),
            fields.get("closing_qty"),
        )
        return True

    # Case B: digits parked in ignore / free_out between Sales Ret and Cl.Stock
    # (e.g. cells [0, 123, 0, 492, null] under sales_return…closing).
    if cells is None:
        return False
    try:
        sret_i = next(
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict) and c.get("canonical") == "sales_return_qty"
        )
        close_i = next(
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict) and c.get("canonical") == "closing_qty"
        )
    except StopIteration:
        return False
    if close_i <= sret_i:
        return False
    nonzero: List[Tuple[int, str]] = []
    for idx in range(sret_i, close_i + 1):
        if idx >= len(cells):
            continue
        raw = cells[idx]
        if _nonzero_field_number(raw) is None:
            continue
        nonzero.append((idx, str(raw)))
    if len(nonzero) != 2:
        return False
    (_i_sale, sale_raw), (_i_close, close_raw) = nonzero
    fields["sales_qty"] = sale_raw
    fields["closing_qty"] = close_raw
    fields["sales_return_qty"] = "0"
    if "free_out_qty" in fields:
        fields["free_out_qty"] = "0"
    logger.info(
        "VISION_TABLE group_wise_row_span_shift sales=%s closing=%s "
        "(from sales_return..closing span)",
        sale_raw,
        close_raw,
    )
    return True


def _headers_are_bare_qty_value_oric(columns: Sequence[Dict[str, Any]]) -> bool:
    """True when headers are mostly bare QTY/VALUE with no movement canons.

    STOCK & SALES ANALYSIS Vision often emits only the child QTY/VALUE row
    (parents OPENING/RECEIPT/ISSUE/CLOSING dropped) — all resolve to ignore.
    """
    bare_qty = 0
    bare_val = 0
    movement = 0
    for c in columns or []:
        if not isinstance(c, dict):
            continue
        canon = str(c.get("canonical") or "ignore")
        if canon in {
            "opening_qty",
            "opening_value",
            "purchase_qty",
            "purchase_value",
            "sales_qty",
            "sales_value",
            "closing_qty",
            "closing_value",
        }:
            movement += 1
        norm = re.sub(r"\s+", "", normalize_header(c.get("header_text"))).rstrip(".")
        if norm in {"qty", "quantity", "qnty"}:
            bare_qty += 1
        elif norm in {"value", "val", "amt", "amount"}:
            bare_val += 1
    return bare_qty >= 3 and bare_val >= 3 and movement < 2


def _headers_look_like_pharmassist_op_pur_bal(
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """PharmAssist Stock and Sale: Op.|Pur|Sale|Bal.|BVal|SVal.

    Sep/Aug are prior months. SP/SS resolve to free in/out, and that free
    column must not force cell_layout qty|value pairing. Pairing parks BVal
    under sales_qty and leaves Bal, BVal, and SVal ignored.
    """
    compacts = set()
    for col in columns or []:
        if not isinstance(col, dict):
            continue
        compact = re.sub(
            r"[\s.]+", "", normalize_header(col.get("header_text") or "")
        )
        if compact:
            compacts.add(compact)
    return bool(
        "op" in compacts
        and "pur" in compacts
        and "sale" in compacts
        and "bal" in compacts
        and "bval" in compacts
        and "sval" in compacts
    )


def _apply_cell_layout_qty_value_repair(
    columns: List[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    column_count: int,
    errors: List[str],
    *,
    force: bool = False,
) -> List[Dict[str, Any]]:
    """Override broken header maps using left-to-right cell geometry."""
    bare_oric = _headers_are_bare_qty_value_oric(columns)
    if (
        not force
        and not _cell_layout_repair_enabled()
        and not (_vision_group_qty_value_fanout_enabled() and bare_oric)
    ):
        return columns
    # SSA purchase qty grids already resolve TOTAL STOCK / SALES / CLOSING from
    # headers. Inferring qty/value pairs from cell geometry remaps TOTAL→sales.
    if _ssa_pack_shift_guard_enabled() and _headers_look_like_ssa_purchase_qty_grid(
        columns
    ):
        logger.info(
            "VISION_TABLE cell_layout_qty_value_repair skipped "
            "reason=ssa_purchase_qty_grid"
        )
        return columns
    # Medica OPSTK|PURCH|SALE|SALE VAL|IN/OT|STOCK|STK VAL — not qty|value pairs.
    if _headers_look_like_medica_opstk_grid(columns):
        logger.info(
            "VISION_TABLE cell_layout_qty_value_repair skipped "
            "reason=medica_opstk_sale_val"
        )
        return columns
    # PharmAssist Op.|Pur|Sale|Bal.|BVal|SVal. SP free-in must not remap BVal.
    if _headers_look_like_pharmassist_op_pur_bal(columns):
        logger.info(
            "VISION_TABLE cell_layout_qty_value_repair skipped "
            "reason=pharmassist_op_pur_bal_bval"
        )
        return columns
    # Group Wise Sales Free/Ret columns: free_in_qty would otherwise force a
    # qty|value remap that parks Sales Qty under sales_value / closing_value.
    if _columns_use_group_wise_sequence(columns):
        logger.info(
            "VISION_TABLE cell_layout_qty_value_repair skipped "
            "reason=group_wise_sales_sequence"
        )
        return columns

    core = {
        str(c.get("canonical"))
        for c in columns
        if isinstance(c, dict) and c.get("canonical") not in {None, "ignore"}
    }
    # Op.|Opening Bal, Receipt|Receipt/Pur, Issue|Issue/Sales, Closing|Closing Bala
    # already paired qty with value. Cell geometry would park Total under sales_qty.
    if any(
        isinstance(c, dict) and c.get("reason") == "adjacent_qty_value_pair"
        for c in columns
    ) and {"opening_qty", "closing_qty"}.issubset(core):
        logger.info(
            "VISION_TABLE cell_layout_qty_value_repair skipped "
            "reason=adjacent_qty_value_pair"
        )
        return columns
    # DUPLICATE_CANONICAL alone must not force qty/value inference when Op/Cl
    # (or Op/Sales) already resolved — Group Wise grids repeat bare Sales/
    # Purchase labels and cell_layout would park Sales Qty under sales_value.
    has_op_cl = {"opening_qty", "closing_qty"}.issubset(core)
    has_op_sales = {"opening_qty", "sales_qty"}.issubset(core)
    dup_only_ok = any(e == "DUPLICATE_CANONICAL" for e in errors) and not (
        has_op_cl or has_op_sales
    )
    need = (
        force
        or "MISSING_CORE_COLUMNS" in errors
        or len(core & {"opening_qty", "purchase_qty", "sales_qty", "closing_qty"}) < 2
        or _product_col_looks_like_serial(columns, rows)
        or _pack_token_parked_in_qty_column(columns, rows)
        or dup_only_ok
        or any(
            isinstance(c, dict) and c.get("canonical") == "free_in_qty"
            for c in columns
        )
    )
    # Only repair when bare QTY/VALUE headers dominate or product looks serial.
    bare_qty = sum(
        1
        for c in columns
        if isinstance(c, dict)
        and re.sub(r"\s+", "", normalize_header(c.get("header_text"))).rstrip(".")
        in {"qty", "quantity", "qnty"}
    )
    if not need and bare_qty < 3:
        return columns

    header_texts: List[Any] = [""] * column_count
    for c in columns:
        if not isinstance(c, dict):
            continue
        try:
            idx = int(c.get("col_index") or 0)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < column_count:
            header_texts[idx] = c.get("header_text") or ""

    inferred = _infer_qty_value_canons_from_rows(
        rows, column_count, header_texts=header_texts
    )
    if not inferred:
        return columns

    by_idx = {
        int(c.get("col_index") or 0): dict(c)
        for c in columns
        if isinstance(c, dict)
    }
    repaired: List[Dict[str, Any]] = []
    for i, canon in enumerate(inferred):
        base = by_idx.get(i) or {
            "col_index": i,
            "header_text": "",
            "confidence": 0.0,
            "is_value": False,
            "reason": "unknown",
        }
        item = dict(base)
        item["col_index"] = i
        item["canonical"] = canon
        item["confidence"] = 0.9 if canon != "ignore" else 0.0
        item["is_value"] = canon.endswith("_value")
        item["reason"] = "cell_layout_qty_value"
        item["source"] = "cell_layout"
        repaired.append(item)

    errors.append("CELL_LAYOUT_QTY_VALUE_REPAIR")
    # Header-aware correction: when cell geometry assigns a canonical but
    # the header text clearly names a different stock field, prefer the
    # header.  Covers layouts where qty-only columns precede trailing
    # value columns (e.g. OQ|RQ|SQ|CQ|ClVal|SIVal) which cell geometry
    # misreads as paired (OQ|OV|PQ|PV|SQ|SV).
    _HEADER_CANON_OVERRIDES = {
        # Header regex → canonical override
        r"(?i)^(?:close|closing|cl\.?\s*qty)$": "closing_qty",
        r"(?i)^(?:cl\.?\s*val|closing\s*val)$": "closing_value",
        r"(?i)^(?:si\s*val|sale?\s*(?:inv|invoice)?\s*val)$": "sales_value",
    }
    _header_corrected = False
    for item in repaired:
        hdr = str(item.get("header_text") or "").strip()
        if not hdr:
            continue
        for pat, override in _HEADER_CANON_OVERRIDES.items():
            if re.match(pat, hdr) and item["canonical"] != override:
                old_canon = item["canonical"]
                item["canonical"] = override
                item["is_value"] = override.endswith("_value")
                _header_corrected = True
                break
    if _header_corrected:
        logger.info(
            "VISION_TABLE cell_layout_header_correction cols=%s",
            [(c["col_index"], c["canonical"]) for c in repaired],
        )
    logger.info(
        "VISION_TABLE cell_layout_qty_value_repair cols=%s",
        [(c["col_index"], c["canonical"]) for c in repaired],
    )
    return repaired


def _boundary_debug_enabled() -> bool:
    """Temporary Vision mapping boundary logs (default ON while diagnosing)."""
    raw = os.getenv("STOCK_VISION_BOUNDARY_DEBUG", "true").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _log_vision_boundary(stage: str, payload: Dict[str, Any], *, request_id: str = "-") -> None:
    if not _boundary_debug_enabled():
        return
    try:
        body = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True)
    except Exception:
        body = str(payload)
    if len(body) > 4000:
        body = body[:4000] + "…"
    logger.info(
        "STOCK_VISION_BOUNDARY request_id=%s stage=%s %s",
        request_id,
        stage,
        body,
    )


def build_table_prompt() -> str:
    fields = ", ".join(CANONICAL_FIELDS)
    return (
        "You are transcribing a pharmaceutical stockist stock statement table. "
        "Do not interpret or calculate.\n"
        "Return JSON with:\n"
        "- tables: array of table objects. If the page has more than one table "
        "side by side or stacked, return each as a separate entry in tables, "
        "left to right, top to bottom. Never merge two tables into one row.\n"
        "  Each table has:\n"
        "  - table_index (0-based)\n"
        "  - x_range: [x0, x1] as fractions of image width (0..1)\n"
        "  - header_rows: every header row, left to right, each cell "
        "{text, col_index, x_center (0..1 of image width)}. Put sub-headers "
        "like Qty / Value on their own row.\n"
        "  - column_count: number of data columns.\n"
        "  - rows: every product row, top to bottom, {row_index, "
        "y_center (0..1 of image height), cells: exactly column_count "
        "strings or null, is_total_row}.\n"
        "  - proposed_mapping: for each col_index your best guess of one of "
        f"[{fields}], with key \"canonical\" and confidence 0..1.\n"
        "- unreadable_cells: [{{table_index, row_index, col_index}}].\n"
        "- stockist_name: distributor/agency name printed ABOVE the report title "
        "(not the red Company: line). If only a letterhead is printed and there "
        "is no \"Company :\" line, put that letterhead in stockist_name and "
        "leave company_name null — never put the letterhead into company_name.\n"
        "- stockist_address: Branch Name: line, the street/locality/city/PIN "
        "address lines printed directly below stockist_name on the letterhead "
        "(never the report title, dates, phone, GSTIN, or table headers), or "
        "the city in parentheses on the letterhead (e.g. NOIDA from ARKAY … "
        "(NOIDA)), when printed; else null.\n"
        "- company_name: the printed \"Company :\" / division / manufacturer "
        "banner line above the table (e.g. \"The Himalaya Drug Company\") when "
        "present — never put the letterhead stockist into company_name.\n"
        "- statement_period if printed.\n"
        "Rules: copy every number exactly as printed, including decimals and "
        "commas. An empty cell is null, never 0 — do not invent 0 for an unread "
        "digit. A leading minus on Opening/Purchase/Receipt/Sales/Closing is a "
        "printed dash: emit null, never a negative quantity (returns have their "
        "own columns). Right-edge ClosStock/Closing/Balance: copy the printed "
        "digit; empty or dash is null, never 0. "
        "Distinguish visually similar characters carefully (0 vs O, 1 vs 7, "
        "4 vs 9). Keep one entry per column even if empty so columns never shift. "
        "Do not add, balance or correct numbers. If a digit is unclear, put the "
        "cell in unreadable_cells and set that cell to null (do not guess). "
        "Include rows that continue from a previous page — never copy another "
        "product's quantity cells onto a different product. Emit the last product "
        "row above any Quantity/Total footer. Emit EVERY product row top-to-bottom including all-zero qty rows — never skip a product between two neighbors (e.g. do not drop a middle KOFLET / HIOWNA / RUMALAYA line just because all qty cells are 0). "
        "ALWAYS emit the bottom TOTAL / --Total-->> / GRAND TOTAL / Total Value "
        "row as is_total_row=true with every printed qty and value cell, even "
        "when you must omit middle product rows due to length — never drop the "
        "footer Total to fit more SKUs.\n"
        "Product names: copy the product name cell exactly as printed "
        "(punctuation, quotes, hyphens, pack size in the name). Do not invent "
        "or invent columns that are not printed — if there is no Closing "
        "header, do not map any column to closing_qty. "
        "Dash-only cells (—, ----) are empty/null. "
        "Exception: a headerless grid whose lines are product name, pack "
        "(60'S, 30 ML, 200 GM), then Opening, Receipt, Sales, Closing has six "
        "cells on every row. A printed hyphen is the cell text \"-\", not a "
        "dropped column. Do not omit hyphen columns and do not copy the next "
        "row's digits into a hyphen cell. "
        "Qty-only OPENING|RECEIPT|ISSUE|CLOSING sheets: a printed dash or blank "
        "under RECEIPT or ISSUE is null — never copy the next product's OPENING "
        "(or any digit from another row) into this row's RECEIPT/ISSUE, and never "
        "invent matching RECEIPT=ISSUE digits just to make opening+receipt-sales "
        "equal closing. When a pack token like 1X1/10S sits between the name and "
        "OPENING, emit a PACK column for it. "
        "Balance/Closing/Stock quantity cells must be plain numeric digits "
        "(e.g. 63 or 0). If a closing cell prints a digit plus status letter "
        "(e.g. '16 N' non-moving or '3 E' short expiry), keep the full token "
        "'16 N' in that cell — do not drop the row or emit null. "
        "Never invent placeholders like p2, p3, p19, or page "
        "markers for quantity cells — if the Balance digit is unclear, set "
        "the cell to null and list it in unreadable_cells. "
        "Product Name|Packing|Opening|Inward|Sales|Other|Closing qty grids: "
        "map Other to other_outward_qty. A footer row labeled "
        "'Total Values is based on PRate' (or Total Values / GRAND TOTAL) is a "
        "TOTAL money row under those columns — emit it as is_total_row with "
        "the printed decimals in the Opening/Inward/Sales/Other/Closing cells; "
        "never put those money amounts onto a product SKU. Prefer the last "
        "GRAND TOTAL when several TOTAL rows appear. "
        "A standalone money amount printed below that Total Values row must "
        "still be emitted (do not discard); leave its meaning unlabeled. "
        "Dense stock grids (Opening|Purchase|Goods Ret|Total In|Sale|Purc Ret|"
        "Balance): emit exactly column_count cells per row in left-to-right "
        "header order. Do not skip a blank Goods Ret or Purc Ret cell — use "
        "null so later columns do not shift left. Total In is its own column; "
        "never put Total In digits into Goods Ret or Sale. "
        "Group Wise Sales (Product|Strength|Op.Stock|Purchase Qty|Purchase Free|"
        "Purchase Rtn|Purchase Ret Free|Sales Ret|Sales Ret Free|Sales Qty|"
        "Sales Free|Cl.Stock): emit one cell per header column even when Free/"
        "Ret Free cells are blank or 0 — never drop those columns or Cl.Stock "
        "shifts left into Sales. Strength/pack is not opening_qty. "
        "Group Wise Sales with money (Product|Strength|Op.Stock|OpValue|"
        "Purchase Qty|Purchase Free|Purchase Value|Purchase Rtn. Qty|"
        "Sales Qty|Sales Free|Sales Value|Cl.Stock|ClValue): emit ALL 13 "
        "header cells in that order — Purchase Rtn. Qty sits between Purchase "
        "Value and Sales Qty even when every Rtn cell is 0/blank (use null, "
        "never drop the column). OpValue and ClValue are their own header "
        "cells. Never put Sales Value into Cl.Stock or Cl qty into ClValue. "
        "Keep each product name on the same row as its own numbers — "
        "do not slide one product's qty/value cells onto the next product. "
        "Never omit ClValue / Closing Value when a money digit is printed "
        "there — emit null only when the cell is blank. "
        "PRODUCT|PACK|OPENING|PURCHASE|FREE|P.RETURN|FREE|SALE|FREE|S.RETURN|"
        "FREE|OTHERS|CLOSING: the leftmost product-name column is ITEM even when "
        "its header cell is blank — emit ITEM as the first header, then PACK. "
        "PACK (60, 30ML, 60 TAB) is packing, never opening_qty. Emit one cell per "
        "FREE/P.RETURN/S.RETURN/OTHERS column even when the cell is dash/blank so "
        "SALE and CLOSING do not shift left. Never park a SALE digit under the "
        "FREE column after PURCHASE — that FREE is purchase-free, SALE is three "
        "columns right. On phone photos of Excel sheets, "
        "SALE and CLOSING are the squeezed right-hand columns — never leave them "
        "null when a digit is visible (dash/blank only → null). "
        "P.RETURN is purchase_return_qty, S.RETURN is sales_return_qty. "
        "OPENING STOCK|OPENING VALUE|RECEIVE QTY|RECEIVE VALUE|ISSUE QTY|"
        "ISSUE VALUE|CLOSING STOCK|CLOSING VALUE: never copy CLOSING STOCK "
        "into ISSUE QUANTITY or ISSUE VALUE. A blank/dash ISSUE VALUE is "
        "null — do not fill it with the closing qty. ISSUE and CLOSING are "
        "separate columns even when RECEIVE is 0. Emit EVERY product row "
        "top-to-bottom before TOTAL — including rows whose eight qty/value "
        "cells are all 0 or dash; never skip a zero-movement SKU between two "
        "similarly named neighbours. "
        "STOCK & SALES ANALYSIS / qty+value grids: emit TWO header rows — "
        "parent bands OPENING, RECEIPT/RECEIPTS, ISSUE/SALES, CLOSING (and "
        "DUMP if printed) on row 1, and QTY/VALUE sub-headers on row 2. "
        "When RATE sits between ITEM DESCRIPTION and OPENING: cells are "
        "ITEM, RATE, OPENING QTY, OPENING VALUE, RECEIPT QTY, RECEIPT VALUE, "
        "ISSUE QTY, ISSUE VALUE, CLOSING QTY, CLOSING VALUE, then DUMP QTY "
        "if printed, then SEP/AUG/AVG (or other month) LMS history if printed. "
        "Never skip OPENING QTY after RATE — a small integer "
        "after the rate is opening quantity, not a value. Never emit 0 for "
        "a visible qty digit (unread/empty is null). DUMP is not closing. "
        "SEP/AUG/AVG columns are last-month history (lms/ignore) — never "
        "sales_qty, closing_qty, or dump_qty. Keep DUMP/SEP/AVG out of stock "
        "math. Never put VALUE money into a QTY cell. "
        "Never copy one product's qty/value cells onto the next product row. "
        "STOCK & SALES ANALYSIS purchase grids (ITEM DESCRIPTION | OPENING STOCK | "
        "PURCHASES | SALE RETURN | REPL./OTHERS | TOTAL STOCK | SALES | "
        "PURCHASE RETURN | REPL./OTHERS | CLOSING STOCK | RE-ORDER / RATE | AVG N/EXP): "
        "emit ONE header cell per printed column with the full band text "
        "(e.g. 'OPENING STOCK', 'TOTAL STOCK', 'CLOSING STOCK', 'RATE'), never "
        "one cell per word. TOTAL STOCK is total_qty, not sales_qty. RE-ORDER / "
        "AVG N/EXP / RATE map to ignore/order/rate (never closing_qty). SALES is "
        "the column immediately after TOTAL STOCK and before PURCHASE RETURN — never "
        "leave it null/0 when a digit is printed there (even a single digit like 4), "
        "and never copy TOTAL STOCK into SALES. CLOSING STOCK must be the printed "
        "closing quantity, never RATE, RE-ORDER, AVG N/EXP, or signed LMS. "
        "When the product name is printed above its indented pack line (like 1*60, "
        "200ML, 100TAB, 1X6) and number line, align EVERY product name with "
        "the pack+numbers printed BELOW it — NEVER pair a product with numbers "
        "ABOVE it and NEVER emit the company/division banner under ITEM "
        "DESCRIPTION (e.g. HIMALAYA WELLNESS (OTX), even if punch-hole clipped "
        "to MALAYA WELLNESS (OTX), or HIMALAYA (ZENITH)) as row 0 in rows (put "
        "it only in company_name, otherwise every product name shifts up 1 row "
        "and drops the last SKU above the Quantity line). Keep the pack text ONLY "
        "on that product's own row in column 0/pack — NEVER collect multiple "
        "products' packs across row 0 and NEVER leave movement columns null/0 "
        "when integers are printed. Also emit BOTH bottom summary lines ('Quantity' "
        "and 'Value in Rs.') as is_total_row=true with every printed integer from "
        "OPENING through CLOSING. Never attach a product's numbers to the banner "
        "above or next product name. "
        "Never copy one product's quantity cells onto a different product name. "
        "stockist_name is the distributor letterhead ABOVE the STOCK & SALES "
        "ANALYSIS title (e.g. EVERGREEN DRUGS DISTRIBUTOR), never the title "
        "itself and never the HIMALAYA (ZENITH) division in parentheses. "
        "When headers include PRODUCT NAME & PACKING and L.M.S / LMS: keep the "
        "full product name+packing text in the product cell (do not truncate or "
        "invent SKUs); L.M.S / Prev Sale / Previous Sale is last-month sale — "
        "map to extra.lms, never this period's sales_qty. Tot Sales is "
        "sales_qty; Tot Closing is closing_qty (quantity); Stock Value is "
        "closing_value (money) — never put Stock Value into Tot Closing. "
        "PRODUCT NAME & PACKING|RATE|OPNG|PURCHASE|Rtn|L.M.S.|SALE+FREE|"
        "PURC Rtn|CL STCK|ORDER VALUE|ORDER QTY: SALE+FREE is sales_qty "
        "(combined sale including free — never free_out alone and never "
        "L.M.S.); OPNG is opening_qty; Rtn is sales_return_qty; PURC Rtn is "
        "purchase_return_qty; CL STCK is closing_qty; ORDER VALUE is "
        "closing_value (printed rate×closing stock money — never sales_value); "
        "ORDER QTY is order_qty. No separate sales_value column prints — leave "
        "sales_value null. Emit ONE header cell per printed column. "
        "PRODUCT NAME & PACKING|RATE|Opeing Stock|Purchase QTY|Sales Return|"
        "L.M.S. QTY|Purc. Retrun|SALES QTY|SALES Free|Closing QTY: emit the "
        "FULL header text (keep 'Opeing Stock' / 'Sales Return' / "
        "'Purc. Retrun' / 'SALES QTY' / 'SALES Free' — never bare 'Opeing', "
        "'Sales', 'Purc.', or a second bare 'SALES'). Opeing/Opening Stock is "
        "opening_qty; Sales Return is sales_return_qty; L.M.S. is last-month "
        "sale (never this period's sales_qty); Purc. Return/Retrun is "
        "purchase_return_qty; SALES QTY is sales_qty; SALES Free is free_out; "
        "Closing QTY is closing_qty. No sales_value column — leave sales_value "
        "null. Keep blank Purchase/Sales Return/Purc Return/SALES Free cells "
        "as null so later digits do not shift left. "
        "Product Name|Pack|Rate|Previous Last Sale|Previous Sale|Opening|"
        "Receipt|Sales|Free|Sales RTN|Sale Value|Purchase RTN|Others|Closing|"
        "Cl Value|expQty|nonMove Qty|Flag: emit ONE header cell per printed "
        "column (keep Previous Last Sale and Previous Sale separate; keep Free "
        "between Sales and Sales RTN). Previous Last Sale / Previous Sale are "
        "lms history — never this period's Opening or Sales. Sale Value is "
        "sales_value money after Sales RTN; Cl Value is closing_value — never "
        "put Sale Value into Closing or leave Sale Value null/0 when a money "
        "digit is printed. Closing and Cl Value sit after Others and before "
        "expQty — never emit 0/null for Closing/Cl Value when digits are "
        "printed there (e.g. Closing 21 / Cl Value 3263). Previous Sale must "
        "not slide into Opening/Receipt/Sales; keep blank Free/Sales RTN/"
        "Purchase RTN/Others/expQty/nonMove/Flag as null so later columns do "
        "not shift. Emit one cell per header for every product row. "
        "When the same header band repeats in stacked blocks on one image, "
        "treat them as one continued table top-to-bottom: emit each visible "
        "product row once, never invent catalog SKUs that are not printed, and "
        "never duplicate a product across blocks. Mark ----Total---->> / "
        "---Total--->> as is_total_row=true. "
        "Stock and Sale grids with Op|Pur|Gd.In|Tot In|Sale|Gd.Out|Closing|"
        "Purchase|Sale|Stock: Closing is closing_qty; trailing Purchase|Sale|"
        "Stock are purchase_value|sales_value|closing_value money — never put "
        "Purchase/Sale/Stock money into Closing, and never leave Stock empty "
        "when a Stock money digit is printed. Keep blank Gd.Out as 0/null so "
        "Closing qty does not shift left into Out. "
        "Stock and Sales report grids with Item|Pack|Op.|Pur|Other|Total|"
        "Sale|SVal|Other|Total|C Stk|C Val (Receipts then Issue groups): "
        "Receipts and Issue are GROUP labels only — emit ONE header cell per "
        "subcolumn (Op., Pur, Other, Total, Sale, SVal, Other, Total, C Stk, "
        "C Val), never a single 'Receipts' or 'Issue' column. Row cells must "
        "align 1:1 with those subheaders. Sale is sales_qty; SVal / S Val is "
        "sales_value money — never leave SVal null/0 when a money digit is "
        "printed, never copy Sale qty into SVal, and never put SVal into "
        "Sale or C Stk. C Stk is closing_qty; C Val is closing_value. Op. is "
        "opening_qty; Pur is purchase_qty. Keep blank Other/C Stk/C Val as "
        "null so later columns do not shift. Do not treat this as "
        "OPENING/RECEIPT/ISSUE qty+value ANALYSIS. "
        "Do not invent a branch column (Pharmacy, city names) that is not "
        "printed. stockist_name is the letterhead, never a column header. "
        "Closing Stock QTY and VALUE are "
        "separate cells — never put the VALUE money into the QTY cell. "
        "MR Report / Stock and Sales grids with "
        "OPENING STK QTY|OPENING VALUE|PURCHASE QTY|PURCHASE VALUE|PUR FREE QTY|"
        "SALE QTY|SALE VALUE|SALE FREE QTY|CLOSING STOCK|CLOSING VALUE (PUR RATE): "
        "emit ONE header cell per printed column with the full two-line text "
        "(e.g. 'OPENING STK QTY', 'CLOSING STOCK', 'CLOSING VALUE (PUR RATE)'), "
        "never one cell per wrapped word. Keep blank PUR FREE / SALE FREE as null "
        "so SALE and CLOSING do not shift left — emit every blank with its col_index. "
        "SALE QTY / SALE FREE may be three-decimal qtys (1970.500, 4.500), never money. "
        "No-movement rows: Opening==Closing with blank Purchase/Sale — do not copy "
        "Opening into SALE QTY. Opening/Purchase/Sale/Closing each "
        "have a qty column and a value column — never put value money into qty. "
        "OPENING STOCK|SALE-1|SALE VALUE-1|SALE RETURN-1|NET SALE VALUE|"
        "PUR. RETURN-1|CLOSING VALUE (PUR RATE)|CLOSING STOCK|ORDER grids: emit "
        "ONE header cell per printed column (keep SALE-1 / SALE VALUE-1 / "
        "SALE RETURN-1 / NET SALE VALUE / PUR. RETURN-1 as separate headers). "
        "Keep blank SALE RETURN / NET SALE / PUR. RETURN cells as null so later "
        "columns do not shift left. CLOSING VALUE (PUR RATE) may sit LEFT of "
        "CLOSING STOCK — still emit both; never put closing money into "
        "closing_qty. SALE-1 is sales_qty; SALE VALUE-1 is sales_value; do not "
        "treat this layout as OPENING/RECEIPT/ISSUE. "

        "LstSL|Open|Recd.|Sales|Close|Order|Pend|LstMove|Stk.Value sheets: "
        "Sales and Close are TWO separate columns — never merge them into one "
        "'Sales Close' header or one cell. LstSL maps to ignore/lms, Open to "
        "opening_qty, Recd to purchase_qty, Sales to sales_qty, Close to "
        "closing_qty, Order/Pend/LstMove to ignore/order, Stk.Value to "
        "closing_value (not opening_value). Footer lines labeled "
        "'Last Month Sales', 'Open. Value', 'Receipt Value', 'Sales Value', "
        "'Closing Value', 'TOTAL', 'Total:', 'Amount:', or 'Total Value (...)' "
        "are totals — set is_total_row=true, never product rows. "
        "Emit every printed product row top-to-bottom before TOTAL. "
        "Saleable Stock Report (Particular|Packing|Opn|Rec|Issue|Bal): put "
        "Opn/Rec/Issue/Bal (or Opening/Receipt/Issue/Balance) as the header "
        "text for those columns — never replace them with only '(Q+F)'. Put "
        "(Q+F) on the sub-header row when printed. When each band also prints "
        "Amt(Q+F) (ten metric columns after Packing: Opn qty, Opn amt, Rec qty, "
        "Rec amt, Issue qty, Issue amt, Bal qty, Bal amt), emit BOTH cells for "
        "every band — never merge quantity with the amount beside it, and never "
        "drop the decimal (28,817.34 stays 28817.34, never 2881734). Map Issue "
        "qty→sales_qty, Issue amt→sales_value, Bal qty→closing_qty, Bal amt→"
        "closing_value. Opn amt is opening_value; Rec amt is purchase_value/"
        "receipts_value — never put Rec qty or Rec amt into sales_qty/"
        "sales_value. Keep blank/dash Rec cells as empty so Issue/Bal never "
        "shift left. Company Total / Firm Total / Grand Total is "
        "is_total_row=true with all eight printed totals. Emit every product "
        "row top-to-bottom; never copy numbers from an adjacent product row. "
        "If a cell is unreadable, emit null for that cell only. "
        "Sales & Stock with Product Name, Packing, Op-St., Receipt, S.Ret., "
        "Sale, Pur.Ret., Cl. Stock, AMOUNT: each of Op-St., Receipt, S.Ret., "
        "Sale, Pur.Ret. and Cl. Stock sits above TWO numbers (quantity, then "
        "money) even when Qty and Value are not printed as a second header "
        "row. Emit both cells. The left number is the quantity and the right "
        "number is that column's value. AMOUNT is the closing money beside "
        "Cl. Stock. Packing (30ML, 10TAB, 1PC) is packing, never a quantity. "
        "Emit one row per product. Never join several products, or several "
        "products' numbers, into one row. "
        "OP / <---Receipts---> / <----Sales----> / <---Closing----> console "
        "grids often print Sale Val + Closing Qty + Closing Val on the NEXT "
        "line under the product name (line1 = name|pack|OP|RecQty|RecVal|"
        "SaleQty). Merge that continuation into the SAME product row — never "
        "treat the money-only second line as a new SKU. "
        "PCode|Product Name|Pack|BOX|OPSTK|OPV|PURC|PURCV|SALE|SALEV|STOCK|"
        "STOCKV|Manufacturer: keep PCode and Product Name as SEPARATE columns "
        "(never put the pack token into Product Name). BOX is case size "
        "(ignore) between Pack and OPSTK — never opening_qty. OPSTK/PURC/SALE/"
        "STOCK are qty; OPV/PURCV/SALEV/STOCKV are the paired money columns. "
        "Emit one cell per printed header including BOX even when blank, so "
        "OPSTK..STOCKV never shift left.\n"
        "Qty-only Sales & Stock (Op.Bal. Qty. | Receipt Qty. | Total Qty. | "
        "Issue Qty. | Closing Balance | MSR Price): Op.Bal. Qty. is opening_qty, "
        "never closing. Closing Balance is one closing_qty column — if Closing "
        "and Balance are two stacked lines, emit one header cell 'Closing "
        "Balance', not two columns. MSR Price is rate, never closing. Total Qty. "
        "is not closing. There is no closing_value on these sheets. "
        "Cust Code|Customer Name|Mat Code|Mat Name|Mrp|Secondary Rate|Ob (Qty)|"
        "Primary (Qty)|Cb (Qty)|Secondary Qty Total|Secondary Value grids: emit "
        "ONE header cell per printed column — never merge Primary (Qty) with "
        "Cb (Qty) into one header, and never glue Ob (Qty) (including 0) onto "
        "Secondary Rate. Ob is opening_qty, Primary is purchase_qty, Cb is "
        "closing_qty, Secondary Qty Total is sales_qty, Secondary Value is "
        "sales_value, Mat Code is product_code, Secondary Rate is rate (prefer "
        "over Mrp). Keep a leading serial/Sr column and a packing column when "
        "printed. Never put the serial number into product_name. Never freely "
        "reorder numbers across columns — each cell stays under its printed "
        "column. "
        "A company/division title in the header band (e.g. 'HIMALAYA DRUG "
        "WELLNESS (ZANDRA)') is not a Packing column — map it to ignore and "
        "still emit Pack/Size when a real packing header is printed. "
        "y_center must be a fraction of image height (0..1), never pixels. "
        "Do not emit letterhead, address, period, company, or section-banner "
        "lines (e.g. 'NON MOVING PRODUCT') as product rows; mark those "
        "is_total_row=true or omit them. A division banner such as "
        "'HIMALAYA (ZENITH)' above the first SKU must not carry that SKU's "
        "pack or quantity cells — put pack/qty on the product row itself "
        "(e.g. ARJUNA TAB keeps 60S/64/10/53). On Stock And Sales barcode "
        "grids (Barcode|Name|Pack|Opening|Purchase|Sale|Closing|Pur Value|"
        "Sale Value|Closing Value), never copy left-margin spreadsheet row "
        "numbers (e.g. 16) into Barcode when that cell is blank; therapeutic/form "
        "section headers such as ANTIOXIDANTS, BONES & JOINTS, BRAIN, CAPSULES, "
        "CREAM, EYE DROPS are not products — omit them or set is_total_row=true. "
        "Rows labeled "
        "'Total Value (...)' / 'Total Value (-)' are statement totals — set "
        "is_total_row=true and copy Sale Value / Closing Value into totals, "
        "never as product_name. Sale Value is sales_value (money); never leave "
        "it null when that cell is printed. Emit every real product row, "
        "including rows whose qty cells are all dashes."
    )


def _header_cell_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "required": ["text", "col_index", "x_center"],
        "properties": {
            "text": {"type": "string"},
            "col_index": {"type": "integer"},
            "x_center": {"type": "number"},
        },
    }


def _single_table_schema_properties() -> Dict[str, Any]:
    return {
        "table_index": {"type": "integer"},
        "x_range": {
            "type": "array",
            "items": {"type": "number"},
            "minItems": 2,
            "maxItems": 2,
        },
        "header_rows": {
            "type": "array",
            "items": {
                "type": "array",
                "items": _header_cell_schema(),
            },
        },
        "column_count": {"type": "integer"},
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["row_index", "y_center", "cells", "is_total_row"],
                "properties": {
                    "row_index": {"type": "integer"},
                    "y_center": {"type": "number"},
                    "cells": {
                        "type": "array",
                        # Vertex Schema rejects JSON union types like ["string","null"].
                        "items": {"type": "string", "nullable": True},
                    },
                    "is_total_row": {"type": "boolean"},
                },
            },
        },
        "proposed_mapping": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["col_index", "canonical", "confidence"],
                "properties": {
                    "col_index": {"type": "integer"},
                    "canonical": {
                        "type": "string",
                        "enum": list(CANONICAL_FIELDS),
                    },
                    "confidence": {"type": "number"},
                },
            },
        },
    }


TABLE_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["tables"],
    "properties": {
        "tables": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "table_index",
                    "x_range",
                    "header_rows",
                    "column_count",
                    "rows",
                    "proposed_mapping",
                ],
                "properties": _single_table_schema_properties(),
            },
        },
        "unreadable_cells": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "table_index": {"type": "integer"},
                    "row_index": {"type": "integer"},
                    "col_index": {"type": "integer"},
                },
            },
        },
        "stockist_name": {"type": "string", "nullable": True},
        "stockist_address": {"type": "string", "nullable": True},
        "company_name": {"type": "string", "nullable": True},
        "statement_period": {"type": "string", "nullable": True},
    },
}


def _pages_per_call() -> int:
    try:
        return max(1, int(os.getenv("STOCK_VISION_PAGES_PER_CALL", "4")))
    except (TypeError, ValueError):
        return 4


def _vision_max_output_tokens() -> int:
    """Output budget for Vision-table JSON (tall statements need more than model default).

    Vertex rejects maxOutputTokens == 65536 (range is 1..65536 exclusive).
    """
    try:
        val = int(os.getenv("STOCK_VISION_MAX_OUTPUT_TOKENS", "65535"))
    except (TypeError, ValueError):
        val = 65535
    return max(1024, min(val, 65535))


def _split_min_height() -> int:
    try:
        return max(500, int(os.getenv("STOCK_VISION_SPLIT_MIN_HEIGHT", "2800")))
    except (TypeError, ValueError):
        return 2800


def _vertical_split_eager_enabled() -> bool:
    """STOCK_VISION_VERTICAL_SPLIT_EAGER — tall images: top+bottom halves first.

    Default ON. Dense Pack|Rate|Prev|Opening|…|Sale Value stacked scans need
    both Gemini slots on halves or freeform Gemini invents SKUs and shifts
    Prev Sale into Opening. Kill switch: false.
    """
    return os.getenv("STOCK_VISION_VERTICAL_SPLIT_EAGER", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _vision_footer_total_pass_enabled() -> bool:
    """Bottom-band Gemini pass when product rows lack a printed TOTAL money row.

    Default ON. Dense Excel screenshots often truncate mid-list before
    ``--Total-->>`` / ISSUE VALUE; the spare Gemini slot reads only the footer.
    """
    return True


def _vision_totals_have_sales_money(
    totals_rows: Optional[Sequence[Dict[str, Any]]],
) -> bool:
    """True when a TOTAL row already carries money-like sales_value."""
    for row in totals_rows or []:
        if not isinstance(row, dict):
            continue
        raw = row.get("sales_value")
        if raw in (None, ""):
            extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
            raw = extra.get("sales_value") if isinstance(extra, dict) else None
        try:
            val = float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            val = None
        if val is None:
            continue
        # Money: paisa or large whole rupees atypical for a qty-only footer.
        if abs(val - round(val)) > 0.001 or abs(val) >= 100.0:
            return True
    return False


def _crop_image_bottom_band(img: bytes, top_ratio: float = 0.70) -> bytes:
    """Crop the bottom band of a page image (TOTAL / --Total-->> zone)."""
    try:
        from PIL import Image
        import io

        with Image.open(io.BytesIO(img)) as im:
            w, h = im.size
            if h < 200 or w < 100:
                return img
            ratio = min(0.92, max(0.55, float(top_ratio)))
            y0 = int(h * ratio)
            if y0 >= h - 40:
                return img
            crop = im.crop((0, y0, w, h))
            fmt = "JPEG" if img[:2] == b"\xff\xd8" else "PNG"
            buf = io.BytesIO()
            if fmt == "JPEG":
                if crop.mode not in ("RGB", "L"):
                    crop = crop.convert("RGB")
                crop.save(buf, format="JPEG", quality=92)
            else:
                crop.save(buf, format="PNG")
            return buf.getvalue() or img
    except Exception:
        return img


def _crop_header_plus_footer_band(
    img: bytes,
    items: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    header_frac: float = 0.14,
    bottom_top_ratio: float = 0.72,
    scale: float = 2.0,
) -> bytes:
    """Stack the table column headers above the bottom footer band for high-res reread."""
    try:
        from PIL import Image
        import io

        with Image.open(io.BytesIO(img)) as im:
            work_im = im if im.mode in ("RGB", "L") else im.convert("RGB")
            w, h = work_im.size
            if h < 200 or w < 100:
                return _crop_image_bottom_band(img, top_ratio=bottom_top_ratio)
            row_ys = [
                float((it.get("extra") or {}).get("y_center"))
                for it in (items or [])
                if isinstance(it, dict)
                and isinstance(it.get("extra"), dict)
                and (it.get("extra") or {}).get("y_center") is not None
            ]
            flagged_hint = (
                [{"first_row_y": min(row_ys)}] if row_ys else None
            )
            header_band = _crop_table_header_band(
                work_im, header_frac, flagged_hint
            )
            ratio = min(0.92, max(0.55, float(bottom_top_ratio)))
            y1 = h
            if row_ys:
                last_y = max(row_ys)
                if 0.0 < last_y < 1.0:
                    ratio = max(0.0, min(ratio, last_y - 0.04))
                    if last_y < 0.65:
                        y1 = min(
                            h,
                            max(
                                int(h * min(1.0, last_y + 0.28)),
                                int(h * ratio) + int(h * 0.25),
                            ),
                        )
            y0 = int(h * ratio)
            if y0 >= y1 - 40:
                return _crop_image_bottom_band(img, top_ratio=bottom_top_ratio)
            footer_band = work_im.crop((0, y0, w, y1))
            stacked_h = header_band.height + footer_band.height
            stacked = Image.new(work_im.mode, (w, stacked_h))
            stacked.paste(header_band, (0, 0))
            stacked.paste(footer_band, (0, header_band.height))
            stacked = _resize_crop_for_vision(stacked, w, scale)
            fmt = "JPEG" if img[:2] == b"\xff\xd8" else "PNG"
            buf = io.BytesIO()
            save_kw: Dict[str, Any] = {"quality": 92} if fmt == "JPEG" else {}
            stacked.save(buf, format=fmt, **save_kw)
            return buf.getvalue() or _crop_image_bottom_band(img, top_ratio=bottom_top_ratio)
    except Exception:
        return _crop_image_bottom_band(img, top_ratio=bottom_top_ratio)


def _extract_4pair_qty_from_footer_ocr_text(
    ocr_text: str,
    *,
    ov: float,
    rv: float,
    sv: float,
    cv: float,
    cur_id_err: float,
    cur_fr: float,
    cur_fs: float,
) -> Optional[Tuple[float, float, float, float]]:
    """Match an OCR footer line carrying 4 printed money amounts and peel adjacent qtys."""
    for raw_line in str(ocr_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        toks: List[float] = []
        for m in re.finditer(r"-?\d[\d,]*(?:[.,]\d+)?", line):
            s = m.group(0)
            if "." not in s and re.search(r",\d{2}$", s):
                s = s[:-3].replace(",", "") + "." + s[-2:]
            else:
                s = s.replace(",", "")
            try:
                toks.append(float(s))
            except ValueError:
                continue
        if len(toks) < 7:
            continue

        def _matches_money(idx: int, target: float) -> bool:
            if idx < 0 or idx >= len(toks):
                return False
            tol = max(0.05, 0.0005 * abs(target))
            return abs(toks[idx] - target) <= tol

        for i_o in range(1, len(toks) - 5):
            if not _matches_money(i_o, ov):
                continue
            q_o = toks[i_o - 1]
            if q_o < 0:
                continue
            # Standard 4-pair layout: (q_o, ov), (q_r, rv), (q_s, sv), (q_c, cv)
            i_r = i_o + 2
            if _matches_money(i_r, rv):
                q_r = toks[i_r - 1]
            elif rv <= 0.005 and _matches_money(i_o + 1, rv):
                i_r = i_o + 1
                q_r = 0.0
            else:
                continue
            i_s = i_r + 2
            if _matches_money(i_s, sv):
                q_s = toks[i_s - 1]
            elif sv <= 0.005 and _matches_money(i_r + 1, sv):
                i_s = i_r + 1
                q_s = 0.0
            else:
                continue
            i_c = i_s + 2
            if _matches_money(i_c, cv):
                q_c = toks[i_c - 1]
            elif cv <= 0.005 and _matches_money(i_s + 1, cv):
                i_c = i_s + 1
                q_c = 0.0
            else:
                continue
            if q_r < 0 or q_s < 0 or q_c < 0:
                continue
            # Reject money-scale tokens masquerading as qtys when identity fails.
            if abs((q_o + q_r - q_s) - q_c) > 0.51:
                continue
            improves = (
                cur_id_err > 0.51
                or (rv > 1.0 and cur_fr <= 0.001 < q_r)
                or (sv > 1.0 and cur_fs <= 0.001 < q_s)
            )
            if improves:
                return float(q_o), float(q_r), float(q_s), float(q_c)
    return None


def _repair_vision_footer_qty_from_ocr(
    img: bytes,
    items: Optional[Sequence[Dict[str, Any]]],
    tot_row: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Use free 2x cropped footer OCR to recover a shifted/dropped qty on TOTAL rows."""
    if not img or not isinstance(tot_row, dict):
        return None

    def _f(v: Any) -> float:
        try:
            return float(v) if v not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0

    ex = tot_row.get("extra") if isinstance(tot_row.get("extra"), dict) else {}
    ov = _f(tot_row.get("opening_value") if tot_row.get("opening_value") not in (None, "") else ex.get("opening_value"))
    rv = _f(
        tot_row.get("receipts_value")
        if tot_row.get("receipts_value") not in (None, "")
        else (ex.get("receipts_value") if ex.get("receipts_value") not in (None, "") else ex.get("purchase_value"))
    )
    sv = _f(tot_row.get("sales_value") if tot_row.get("sales_value") not in (None, "") else ex.get("sales_value"))
    cv = _f(tot_row.get("closing_value") if tot_row.get("closing_value") not in (None, "") else ex.get("closing_value"))
    if not (ov > 1.0 and sv > 1.0 and cv > 1.0 and rv >= 0.0):
        return None

    fo = _f(tot_row.get("opening_qty"))
    fr = _f(tot_row.get("receipts_qty"))
    fs = _f(tot_row.get("sales_qty"))
    fc = _f(tot_row.get("closing_qty"))
    cur_id_err = abs((fo + fr - fs) - fc)
    needs_repair = (
        cur_id_err > 0.51
        or (rv > 1.0 and fr <= 0.001)
        or (sv > 1.0 and fs <= 0.001)
    )
    if not needs_repair:
        return None

    try:
        import io
        from PIL import Image, ImageOps
        import pytesseract
        from services.sales_statement_extractor import safe_exif_transpose_image

        with Image.open(io.BytesIO(img)) as im:
            work_im, _ = safe_exif_transpose_image(im)
            w, h = work_im.size
            if w < 100 or h < 100:
                return None
            row_ys = [
                float((it.get("extra") or {}).get("y_center"))
                for it in (items or [])
                if isinstance(it, dict)
                and isinstance(it.get("extra"), dict)
                and (it.get("extra") or {}).get("y_center") is not None
            ]
            if row_ys:
                last_y = max(row_ys)
                y0 = max(0, int(h * max(0.0, last_y - 0.04)))
                y1 = min(h, int(h * min(1.0, last_y + 0.30))) if last_y < 0.72 else h
            else:
                y0, y1 = int(h * 0.55), h
            if y1 - y0 < 30:
                return None
            crop = ImageOps.autocontrast(work_im.crop((0, y0, w, y1)).convert("L"))
            proc_im = crop.resize(
                (crop.width * 2, crop.height * 2),
                Image.Resampling.LANCZOS,
            )
            ocr_text = pytesseract.image_to_string(proc_im, config="--psm 6") or ""
    except Exception:
        return None

    matched = _extract_4pair_qty_from_footer_ocr_text(
        ocr_text,
        ov=ov,
        rv=rv,
        sv=sv,
        cv=cv,
        cur_id_err=cur_id_err,
        cur_fr=fr,
        cur_fs=fs,
    )
    if not matched:
        return None
    q_o, q_r, q_s, q_c = matched
    repaired = dict(tot_row)
    repaired["opening_qty"] = q_o
    repaired["receipts_qty"] = q_r
    repaired["sales_qty"] = q_s
    repaired["closing_qty"] = q_c
    rep_ex = dict(ex)
    repaired["extra"] = rep_ex
    if isinstance(rep_ex, dict):
        rep_ex["opening_qty"] = q_o
        rep_ex["receipts_qty"] = q_r
        rep_ex["purchase_qty"] = q_r
        rep_ex["sales_qty"] = q_s
        rep_ex["closing_qty"] = q_c
    return repaired


def build_footer_total_prompt(header_hint: str = "") -> str:
    """Focused prompt: only the printed TOTAL / --Total-->> footer row(s)."""
    hint = str(header_hint or "").strip()
    return (
        "You are reading the BOTTOM of a pharmaceutical stock statement. "
        "Transcribe ONLY the printed TOTAL / --Total-->> / GRAND TOTAL / "
        "Total Value / Total: footer row(s) (including unlabeled bottom summary rows). "
        "Do not invent or calculate. "
        "Copy every number exactly as printed (including decimals). "
        "Return JSON with the same table schema: one table, optional "
        "header_rows when visible, rows with is_total_row=true and cells "
        "aligned left-to-right under PRODUCT / OPENING / RECEIVE / ISSUE / "
        "CLOSING (qty then value when both print). Omit product SKU rows. "
        "If a bottom summary box lists vertical key-value rows (e.g. Op Stock "
        "Value, Purchase Value, Sales Value, Cl Stock Value), emit each label "
        "and amount as a row under rows with is_total_row=true. "
        "Empty cell = null.\n"
        + (f"Column headers from the full page: {hint}\n" if hint else "")
    )


def _narrow_stacked_vision_upscale_enabled() -> bool:
    """STOCK_VISION_NARROW_STACKED_UPSCALE — 2x+contrast for tall narrow grids.

    Default ON. OKEN-style Pack|Rate|Prev|Opening|…|Cl Value strips are often
    ~1000px wide with 18 columns; native resolution makes Closing/Cl Value and
    Opening/Receipt digits unreadable and invents catalog SKUs. Kill switch: false.
    """
    return os.getenv("STOCK_VISION_NARROW_STACKED_UPSCALE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _phone_wide_qty_grid_upscale_enabled() -> bool:
    """STOCK_VISION_PHONE_WIDE_QTY_UPSCALE — 2x phone Excel FREE/P.RETURN sheets.

    Default ON. ~1200×1920 portraits of landscape STOCK & SALES grids leave
    SALE/CLOSING unread at native resolution. Kill switch: false.
    """
    return os.getenv(
        "STOCK_VISION_PHONE_WIDE_QTY_UPSCALE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _upscale_phone_wide_qty_grid_image(img: bytes) -> bytes:
    """2x LANCZOS + contrast for phone portraits of wide qty-only Excel sheets."""
    if not _phone_wide_qty_grid_upscale_enabled():
        return img
    if _image_is_clean_text_document(img):
        logger.info(
            "VISION_TABLE PHONE_WIDE_QTY_UPSCALE skipped clean_text_document"
        )
        return img
    w, h = _image_dimensions(img)
    if w <= 0 or h <= 0:
        return img
    aspect = h / float(w)
    # Portrait phone frame, not already huge, not a stacked multi-block strip.
    if not (w < h and 800 <= w < 1600 and h >= 1400 and aspect < 2.0):
        return img
    try:
        from PIL import Image, ImageEnhance, ImageOps
        import io

        with Image.open(io.BytesIO(img)) as im:
            im = im.convert("RGB")
            big = im.resize(
                (max(1, im.width * 2), max(1, im.height * 2)),
                Image.Resampling.LANCZOS,
            )
            big = ImageOps.autocontrast(big)
            big = ImageEnhance.Contrast(big).enhance(1.35)
            big = ImageEnhance.Sharpness(big).enhance(1.8)
            buf = io.BytesIO()
            fmt = "JPEG" if img[:2] == b"\xff\xd8" else "PNG"
            if fmt == "JPEG":
                big.save(buf, format="JPEG", quality=95)
            else:
                big.save(buf, format="PNG")
            out = buf.getvalue()
        logger.info(
            "VISION_TABLE PHONE_WIDE_QTY_UPSCALE from=%sx%s to=%sx%s bytes=%s",
            w,
            h,
            w * 2,
            h * 2,
            len(out),
        )
        return out
    except Exception:
        logger.exception("VISION_TABLE PHONE_WIDE_QTY_UPSCALE failed")
        return img


def _upscale_narrow_stacked_vision_image(img: bytes) -> bytes:
    """2x LANCZOS + autocontrast + mild sharpen for narrow stacked multi-block.

    No-op when disabled, wide enough already, or not a tall stacked strip.
    """
    if not _narrow_stacked_vision_upscale_enabled():
        return img
    w, h = _image_dimensions(img)
    if w <= 0 or h <= 0:
        return img
    aspect = h / float(w)
    # Match stacked_multi_block gate in _needs_vertical_split; skip wide sheets.
    if aspect < 2.0 or h < 1600 or w >= 1600:
        return img
    try:
        from PIL import Image, ImageEnhance, ImageOps
        import io

        with Image.open(io.BytesIO(img)) as im:
            im = im.convert("RGB")
            big = im.resize(
                (max(1, im.width * 2), max(1, im.height * 2)),
                Image.Resampling.LANCZOS,
            )
            big = ImageOps.autocontrast(big)
            big = ImageEnhance.Contrast(big).enhance(1.35)
            big = ImageEnhance.Sharpness(big).enhance(1.8)
            buf = io.BytesIO()
            fmt = "JPEG" if img[:2] == b"\xff\xd8" else "PNG"
            if fmt == "JPEG":
                big.save(buf, format="JPEG", quality=95)
            else:
                big.save(buf, format="PNG")
            out = buf.getvalue()
        logger.info(
            "VISION_TABLE NARROW_STACKED_UPSCALE from=%sx%s to=%sx%s bytes=%s",
            w,
            h,
            w * 2,
            h * 2,
            len(out),
        )
        return out
    except Exception as exc:
        logger.info(
            "VISION_TABLE NARROW_STACKED_UPSCALE_SKIP err=%s",
            type(exc).__name__,
        )
        return img


def _coerce_y_center_to_fraction(
    y: Any,
    image_height: Optional[float] = None,
) -> Optional[float]:
    """Vision must emit y_center in 0..1; some responses use pixel rows.

    Pixel centres (e.g. 396 on a 2000px image) break crop_row_bands which
    multiplies by height — recovery then reads the wrong band and products
    keep missing opening/receipt. Convert pixels when height is known.
    """
    if y is None:
        return None
    try:
        yf = float(y)
    except (TypeError, ValueError):
        return None
    if yf != yf:  # NaN
        return None
    if 0.0 <= yf <= 1.0:
        return yf
    # Slight overflow past the bottom edge — clamp.
    if 1.0 < yf <= 1.5:
        return 1.0
    h = float(image_height or 0.0)
    if h > 1.0 and yf > 1.5:
        frac = yf / h
        logger.info(
            "STOCK_VISION_Y_CENTER_PIXEL_TO_FRAC y=%s height=%s frac=%.4f",
            yf,
            h,
            frac,
        )
        return max(0.0, min(1.0, frac))
    # Unknown height + pixel-like value — refuse rather than crop wrongly.
    if yf > 1.5:
        logger.info(
            "STOCK_VISION_Y_CENTER_UNUSABLE y=%s (no image height for pixel convert)",
            yf,
        )
        return None
    return max(0.0, min(1.0, yf))


_COMPANY_OR_DIVISION_HEADER = re.compile(
    r"(?ix)\b(?:himalaya|wellness|zandra|division|drug\s*co(?:mpany)?|"
    r"pharma(?:ceuticals?)?|pvt\.?\s*ltd|private\s+limited)\b"
)
_PACK_HEADER_TOKEN = re.compile(
    r"(?ix)\b(?:pack(?:ing|g)?|size|unit|pack\s*size)\b"
)


def _header_is_company_not_pack(text: Any) -> bool:
    """True when a header names a company/division, not Pack/Size."""
    raw = str(text or "").strip()
    if not raw:
        return False
    if _PACK_HEADER_TOKEN.search(raw) and len(raw) < 40:
        return False
    if _COMPANY_OR_DIVISION_HEADER.search(raw) and len(raw) >= 10:
        return True
    return False


def _pack_cell_is_company_banner(text: Any) -> bool:
    """Packing cell wrongly filled with a division/company banner."""
    raw = str(text or "").strip()
    if not raw or len(raw) < 10:
        return False
    if _classify_layout_cell(raw) == "pack":
        return False
    return bool(_COMPANY_OR_DIVISION_HEADER.search(raw))


def _normalize_product_key(name: Any) -> str:
    """Normalize product names for crop-overlap dedupe.

    Collapses packing OCR noise (20NX8 vs 20X8'S) and common letter
    swaps (SHILAJEET/SHILAJIT) so stacked-half twins merge instead of
    both surviving as CROP_OVERLAP_CONFLICT.
    """
    text = str(name or "").lower()
    # MR Report SNO glued into ITEM NAME ("37 TRIPHALA TABS 60") — strip for
    # overlap dedupe so dual-table crops of the same SKU collapse.
    text = re.sub(r"^\s*\d{1,4}(?:\s+|\.|\)|-)+", "", text)
    text = text.replace("jeet", "jit")
    # Packing OCR: 10NX6 / 20NX8 → 10X6 / 20X8; strip trailing INDIA/IND.
    text = re.sub(r"(\d+)\s*n\s*x\s*(\d+)", r"\1x\2", text)
    text = re.sub(r"\bindia\b", " ", text)
    text = re.sub(r"\bind\b", " ", text)
    return re.sub(r"[^a-z0-9]", "", text)


def _gemini_response_text(response: Any) -> str:
    try:
        data = response.json() if hasattr(response, "json") else response
    except Exception:
        data = getattr(response, "_data", None) or {}
    if not isinstance(data, dict):
        return ""
    for cand in data.get("candidates") or []:
        content = (cand or {}).get("content") or {}
        for part in content.get("parts") or []:
            text = (part or {}).get("text")
            if text:
                return str(text)
    return ""


def _gemini_finish_reason(response: Any) -> str:
    try:
        data = response.json() if hasattr(response, "json") else response
    except Exception:
        data = getattr(response, "_data", None) or {}
    if not isinstance(data, dict):
        return ""
    for cand in data.get("candidates") or []:
        reason = (cand or {}).get("finishReason") or (cand or {}).get("finish_reason")
        if reason:
            return str(reason)
    return ""


def _looks_truncated_json(text: str, finish_reason: str = "") -> bool:
    reason = (finish_reason or "").upper()
    if "MAX_TOKEN" in reason or reason in {"LENGTH", "MAX_TOKENS"}:
        return True
    if not text:
        return False
    # Unbalanced braces / ends mid-object → hit output limit mid-row.
    if text.count("{") > text.count("}"):
        return True
    stripped = text.rstrip()
    if stripped.endswith(",") or stripped.endswith("{") or stripped.endswith(":"):
        return True
    return False


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return None
    try:
        obj = json.loads(match.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _cell_text(cell: Any) -> Optional[str]:
    """Coerce a Vision cell (string or {text,...} dict) to plain text/null."""
    if cell is None:
        return None
    if isinstance(cell, dict):
        text = cell.get("text")
        if text is None:
            return None
        return str(text)
    return str(cell)


def _normalize_header_rows(
    header_rows: Any, coercions: Dict[str, int]
) -> List[List[Dict[str, Any]]]:
    """Accept nested rows, {cells:[...]} wrappers, or a flat cell list."""
    if not isinstance(header_rows, list) or not header_rows:
        return []
    first = header_rows[0]

    # Schema shape: [[{text, col_index}, ...], ...]
    if isinstance(first, list):
        out: List[List[Dict[str, Any]]] = []
        for row in header_rows:
            if not isinstance(row, list):
                continue
            cells = [c for c in row if isinstance(c, dict)]
            if cells:
                out.append(cells)
        return out

    if not isinstance(first, dict):
        return []

    # Live shape: [{cells: [{text, col_index}, ...]}, ...]
    if "cells" in first and "col_index" not in first:
        coercions["header_rows_cells_wrapper"] = (
            coercions.get("header_rows_cells_wrapper", 0) + 1
        )
        out = []
        for row in header_rows:
            if not isinstance(row, dict):
                continue
            cells = [c for c in (row.get("cells") or []) if isinstance(c, dict)]
            if cells:
                out.append(cells)
        return out

    # Live shape: flat [{text, col_index}, ...] — group on col_index reset.
    # Child QTY/VALUE rows often restart at col_index 1 (not 0) under OPENING/
    # RECEIPT/ISSUE/CLOSING parents; any decrease starts a new header row.
    coercions["header_rows_flat"] = coercions.get("header_rows_flat", 0) + 1
    rows: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    prev_idx = -1
    for cell in header_rows:
        if not isinstance(cell, dict):
            continue
        try:
            idx = int(cell.get("col_index"))
        except (TypeError, ValueError):
            idx = 0
        if cur and idx < prev_idx:
            rows.append(cur)
            cur = []
        cur.append(cell)
        prev_idx = idx
    if cur:
        rows.append(cur)
    return rows


def _normalize_proposed_mapping(
    proposed: Any, coercions: Dict[str, int]
) -> List[Dict[str, Any]]:
    """Accept canonical / field / mapping keys from live responses."""
    out: List[Dict[str, Any]] = []
    for entry in proposed or []:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("col_index"))
        except (TypeError, ValueError):
            continue
        if "canonical" in entry and entry.get("canonical") is not None:
            canon = entry.get("canonical")
        elif entry.get("field") is not None:
            canon = entry.get("field")
            coercions["proposed_mapping_alias_key"] = (
                coercions.get("proposed_mapping_alias_key", 0) + 1
            )
        elif entry.get("mapping") is not None:
            canon = entry.get("mapping")
            coercions["proposed_mapping_alias_key"] = (
                coercions.get("proposed_mapping_alias_key", 0) + 1
            )
        else:
            canon = "ignore"
        try:
            conf = float(entry.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        out.append(
            {
                "col_index": idx,
                "canonical": str(canon),
                "confidence": conf,
            }
        )
    return out


def _sequential_row_texts(cells_raw: Any) -> List[Optional[str]]:
    """Flat cell texts when Vision sent a plain list (no col_index dicts)."""
    if not isinstance(cells_raw, list):
        return []
    texts: List[Optional[str]] = []
    for c in cells_raw:
        if isinstance(c, dict) and c.get("col_index") is not None:
            return []
        if isinstance(c, dict):
            texts.append(_cell_text(c))
        else:
            texts.append(None if c is None else str(c))
    return texts


def _rows_keep_numeric_pack_overflow(rows: Sequence[Any], column_count: int) -> bool:
    """True when several rows already insert a pack token before the qty grid.

    Bare 60/30 in that same slot are packs whose apostrophe was dropped.
    """
    try:
        width = int(column_count or 0)
    except (TypeError, ValueError):
        return False
    if width < 2:
        return False
    pack_rows = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        texts = _sequential_row_texts(row.get("cells") or [])
        if len(texts) != width + 1 or len(texts) < 2:
            continue
        if _classify_layout_cell(texts[1]) == "pack":
            pack_rows += 1
        if pack_rows >= 2:
            return True
    return False


def _normalize_row_cells(
    cells_raw: Any,
    column_count: int,
    coercions: Dict[str, int],
    *,
    keep_numeric_pack_overflow: bool = False,
) -> List[Optional[str]]:
    """Build a dense cell array that preserves physical column positions.

    When Vision emits sparse ``{col_index, text}`` dicts (omitting blanks),
    place each value at its col_index. Never left-compact by iterating order.
    """
    if not isinstance(cells_raw, list):
        return [None] * max(0, int(column_count or 0))

    try:
        width = int(column_count or 0)
    except (TypeError, ValueError):
        width = 0

    indexed: List[Tuple[int, Optional[str]]] = []
    sequential: List[Optional[str]] = []
    saw_col_index = False
    for c in cells_raw:
        if isinstance(c, dict):
            coercions["dict_cells"] = coercions.get("dict_cells", 0) + 1
            text = _cell_text(c)
            if c.get("col_index") is not None:
                try:
                    idx = int(c.get("col_index"))
                except (TypeError, ValueError):
                    sequential.append(text)
                    continue
                saw_col_index = True
                indexed.append((idx, text))
            else:
                sequential.append(text)
        else:
            sequential.append(None if c is None else str(c))

    if saw_col_index:
        coercions["dict_cells_by_col_index"] = (
            coercions.get("dict_cells_by_col_index", 0) + 1
        )
        max_idx = max((i for i, _ in indexed), default=-1)
        width = max(width, max_idx + 1, len(sequential))
        cells: List[Optional[str]] = [None] * width
        # Non-indexed dict/string cells keep their encounter order only when
        # no col_index was supplied for that entry; indexed wins.
        for i, text in enumerate(sequential):
            if i < width and cells[i] is None:
                cells[i] = text
        for idx, text in indexed:
            if 0 <= idx < width:
                cells[idx] = text
        return cells

    cells = list(sequential)
    if width > 0:
        if len(cells) < width:
            cells = cells + [None] * (width - len(cells))
        elif len(cells) > width:
            # Keep pack+qty overflow for `_extract_unlabeled_pack_token`.
            # Truncating here drops CLOSING when Vision emits
            # ITEM|PACK|OPEN|RECEIPT|ISSUE|CLOSE into a 5-col ORIC header.
            pack_kind = _classify_layout_cell(cells[1]) if len(cells) > 1 else ""
            lead_kind = _classify_layout_cell(cells[0]) if cells else ""
            tail_kind = _classify_layout_cell(cells[-1])
            pack_overflow = (
                width >= 2
                and len(cells) == width + 1
                and pack_kind == "pack"
                and tail_kind in {"number", "serial_or_small_int"}
            )
            # Bare 60 / 30 (apostrophe dropped from 60') in the same slot as
            # 30ML packs. Only when sibling rows already kept a pack overflow.
            numeric_pack_overflow = (
                keep_numeric_pack_overflow
                and width >= 2
                and len(cells) == width + 1
                and pack_kind == "serial_or_small_int"
                and lead_kind == "product"
                and tail_kind in {"number", "serial_or_small_int"}
            )
            # Header missed Sales Value / Cl.Value: keep the trailing money cell
            # even when the pack slot is odd ("1 60'S") so INSERT_MISSING_SALES_VALUE
            # can still see closing_value.
            money_tail_overflow = (
                width >= 6
                and len(cells) == width + 1
                and tail_kind == "number"
                and ("." in str(cells[-1] or "") or "," in str(cells[-1] or ""))
            )
            # Pack slot left blank (pack is in the product name, or a TOTAL
            # line). Drop that empty cell so the qty/value tail stays aligned.
            blank_pack_slot = (
                keep_numeric_pack_overflow
                and width >= 2
                and len(cells) == width + 1
                and lead_kind in {"total", "product"}
                and pack_kind == "empty"
                and tail_kind in {"number", "serial_or_small_int"}
            )
            if blank_pack_slot:
                cells = [cells[0]] + list(cells[2:])
                coercions["total_blank_pack_dropped"] = (
                    coercions.get("total_blank_pack_dropped", 0) + 1
                )
            elif not (
                pack_overflow or numeric_pack_overflow or money_tail_overflow
            ):
                cells = cells[:width]
            else:
                coercions["pack_qty_overflow_kept"] = (
                    coercions.get("pack_qty_overflow_kept", 0) + 1
                )
                if money_tail_overflow and not pack_overflow:
                    coercions["money_tail_overflow_kept"] = (
                        coercions.get("money_tail_overflow_kept", 0) + 1
                    )
    return cells


def _normalize_one_table(
    table: Dict[str, Any], coercions: Dict[str, int]
) -> Dict[str, Any]:
    """Normalize a single table object (legacy or schema)."""
    out = dict(table)
    out["header_rows"] = _normalize_header_rows(table.get("header_rows"), coercions)
    out["proposed_mapping"] = _normalize_proposed_mapping(
        table.get("proposed_mapping"), coercions
    )
    try:
        column_count = int(table.get("column_count") or 0)
    except (TypeError, ValueError):
        column_count = 0
    rows_out: List[Dict[str, Any]] = []
    keep_numeric_pack = _rows_keep_numeric_pack_overflow(
        table.get("rows") or [], column_count
    )
    for row in table.get("rows") or []:
        if not isinstance(row, dict):
            continue
        cells_raw = row.get("cells") or []
        cells = _normalize_row_cells(
            cells_raw,
            column_count,
            coercions,
            keep_numeric_pack_overflow=keep_numeric_pack,
        )
        item = dict(row)
        item["cells"] = cells
        if item.get("y_center") is None:
            # Optional; band re-read needs it when present.
            pass
        if "is_total_row" not in item:
            item["is_total_row"] = False
            coercions["missing_is_total_row"] = (
                coercions.get("missing_is_total_row", 0) + 1
            )
        rows_out.append(item)
    if not rows_out:
        promoted = _promote_product_header_rows(out.get("header_rows") or [])
        if promoted:
            rows_out = promoted
            width = max(len(r.get("cells") or []) for r in promoted)
            if width > column_count:
                column_count = width
            coercions["header_rows_promoted_to_body"] = len(promoted)
            logger.info(
                "VISION_TABLE HEADER_ROWS_PROMOTED_TO_BODY rows=%s",
                len(promoted),
            )
    out["rows"] = rows_out
    out["column_count"] = column_count
    repaired = _unglue_ob_primary_cb_table(out, coercions)
    return repaired


def _unglue_ob_primary_cb_enabled() -> bool:
    """STOCK_VISION_UNGLUE_OB_PRIMARY_CB — peel Ob glued onto Secondary Rate.

    When Vision merges Primary+Cb headers and parks Ob (incl. 0) on the rate
    cell as ``176.51 0``, restore printed columns without inventing digits.
    Default ON. Set STOCK_VISION_UNGLUE_OB_PRIMARY_CB=false to disable.
    """
    return os.getenv("STOCK_VISION_UNGLUE_OB_PRIMARY_CB", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# Secondary Rate + Ob glued by Vision, e.g. "176.51 0", "176.51.0", "139 14:0".
_RATE_OB_GLUE_RE = re.compile(
    r"^\s*"
    r"(?:"
    r"([+-]?\d+[.,]\d+)\s+([+-]?\d+)"  # 176.51 0
    r"|([+-]?\d+[.,]\d+)\.([+-]?\d+)"  # 176.51.0
    r"|([+-]?\d+)[.,\s]+(\d+)[:.]([+-]?\d+)"  # 139 14:0 / 139.14:0
    r")"
    r"\s*$"
)


def _split_rate_ob_glue(raw: Any) -> Optional[Tuple[str, str]]:
    """Return (rate_text, ob_text) when Vision glued Ob onto Secondary Rate."""
    if raw is None:
        return None
    text = str(raw).replace(",", ".")
    m = _RATE_OB_GLUE_RE.match(text)
    if not m:
        return None
    if m.group(1) is not None:
        return m.group(1), m.group(2)
    if m.group(3) is not None:
        return m.group(3), m.group(4)
    # 139 14:0 → 139.14 + Ob
    return f"{m.group(5)}.{m.group(6)}", m.group(7)
_PRIMARY_CB_MERGED_RE = re.compile(
    r"(?i)primary.{0,12}\bcb\b|primary\s*\(?\s*q\s*cb|primary\s*\(qcb"
)


def _unglue_ob_primary_cb_table(
    table: Dict[str, Any],
    coercions: Dict[str, int],
) -> Dict[str, Any]:
    """Peel Ob glued onto Secondary Rate; restore Primary/Cb when shifted.

    Two Vision failure modes (never invents digits — only peels/shifts printed
    tokens):

    1) Merged ``Primary (QCb`` header + rate cell ``176.51 0`` → insert Ob and
       split Primary/Cb headers.
    2) Separate Ob|Primary|Cb headers but Ob digit glued onto rate so qty cells
       left-shift (Ob holds Primary, Primary holds Cb, Cb holds Secondary, and
       Secondary is often duplicated). Peel in place when the candidate
       identity balances and the Ob slot is already non-zero (shifted Primary).
    """
    if not _unglue_ob_primary_cb_enabled():
        return table
    try:
        column_count = int(table.get("column_count") or 0)
    except (TypeError, ValueError):
        column_count = 0
    if column_count < 4:
        return table

    header_rows = table.get("header_rows") or []
    flat = _flatten_header_cells(header_rows, column_count)
    if not flat:
        return table
    by_idx = {int(c.get("col_index") or 0): c for c in flat if isinstance(c, dict)}
    texts = {
        i: normalize_header(c.get("text") or c.get("header_text") or "")
        for i, c in by_idx.items()
    }

    rate_i = ob_i = primary_i = cb_i = merged_i = None
    for i in sorted(texts):
        ht = texts[i]
        compact = re.sub(r"\s+", "", ht)
        raw_text = str(by_idx[i].get("text") or by_idx[i].get("header_text") or "")
        if rate_i is None and (
            "secondary" in ht and ("ra" in compact or "rate" in compact)
        ):
            rate_i = i
        if ob_i is None and (
            compact in {"ob", "obqty", "ob(qty)"}
            or ht in {"ob", "ob qty", "ob (qty)", "o b qty"}
            or (ht.startswith("ob") and "qty" in ht)
        ):
            ob_i = i
        if primary_i is None and compact.startswith("primary") and "cb" not in compact:
            primary_i = i
        if cb_i is None and (
            compact in {"cb", "cbqty", "cb(qty)"}
            or ht in {"cb", "cb qty", "cb (qty)"}
            or (ht.startswith("cb") and "qty" in ht)
        ):
            cb_i = i
        if merged_i is None and _PRIMARY_CB_MERGED_RE.search(raw_text):
            merged_i = i

    rows = [r for r in (table.get("rows") or []) if isinstance(r, dict)]

    # --- Mode 2: separate Ob|Primary|Cb, Ob digit glued onto rate (in place) ---
    if (
        rate_i is not None
        and ob_i is not None
        and primary_i is not None
        and cb_i is not None
        and rate_i + 1 == ob_i
        and ob_i + 1 == primary_i
        and primary_i + 1 == cb_i
        and merged_i is None
    ):
        sale_i = cb_i + 1 if (cb_i + 1) in texts else None
        sval_i = sale_i + 1 if sale_i is not None and (sale_i + 1) in texts else None
        fixed = 0
        new_rows: List[Dict[str, Any]] = []
        for row in rows:
            cells = list(row.get("cells") or [])
            need = (sval_i if sval_i is not None else (sale_i if sale_i is not None else cb_i)) + 1
            if len(cells) < need:
                cells = cells + [None] * (need - len(cells))
            rate_raw = cells[rate_i]
            peeled = _split_rate_ob_glue(rate_raw)
            nr = dict(row)
            if not peeled:
                nr["cells"] = cells
                new_rows.append(nr)
                continue
            rate_part, ob_text = peeled
            old_ob_raw = cells[ob_i]
            old_pur_raw = cells[primary_i]
            old_cb_raw = cells[cb_i]
            old_sale_raw = cells[sale_i] if sale_i is not None else None
            old_sval_raw = cells[sval_i] if sval_i is not None else None
            try:
                ob_part = float(ob_text)
                old_ob = float(old_ob_raw or 0)
                old_pur = float(old_pur_raw or 0)
                old_cb = float(old_cb_raw or 0)
                old_sale = (
                    float(old_sale_raw or 0) if old_sale_raw not in (None, "") else None
                )
            except (TypeError, ValueError):
                nr["cells"] = cells
                new_rows.append(nr)
                continue
            # Ob slot already holds shifted Primary (non-zero). Skip when Ob is
            # already 0 — glued digit may be Primary, not Ob.
            if abs(old_ob) < 0.001:
                nr["cells"] = cells
                new_rows.append(nr)
                continue

            def _looks_money_token(raw: Any) -> bool:
                if raw in (None, ""):
                    return False
                try:
                    val = float(str(raw).replace(",", ""))
                except (TypeError, ValueError):
                    return False
                text = str(raw)
                return ("." in text or "," in text) and abs(val - round(val)) > 0.001

            # Secondary Value slid into Secondary Qty when Ob was glued away.
            sale_is_money = _looks_money_token(old_sale_raw)
            cand_sale_raw = old_cb_raw if sale_is_money else (
                old_sale_raw if old_sale_raw not in (None, "") else old_cb_raw
            )
            try:
                cand_sale = float(cand_sale_raw or 0)
            except (TypeError, ValueError):
                nr["cells"] = cells
                new_rows.append(nr)
                continue
            # Current left-shift fails identity; candidate peel must balance.
            cur_sale = old_cb if sale_is_money else (
                old_sale if old_sale is not None else old_cb
            )
            if abs((old_ob + old_pur - cur_sale) - old_cb) <= 0.51:
                nr["cells"] = cells
                new_rows.append(nr)
                continue
            if abs((ob_part + old_ob - cand_sale) - old_pur) > 0.51:
                if abs((ob_part + old_ob - old_cb) - old_pur) > 0.51:
                    nr["cells"] = cells
                    new_rows.append(nr)
                    continue
                cand_sale_raw = old_cb_raw
                sale_is_money = False
            cells[rate_i] = rate_part
            cells[ob_i] = ob_text
            cells[primary_i] = old_ob_raw
            cells[cb_i] = old_pur_raw
            if sale_i is not None:
                cells[sale_i] = cand_sale_raw
            if sale_is_money and sval_i is not None and old_sval_raw in (None, ""):
                cells[sval_i] = old_sale_raw
            nr["cells"] = cells
            new_rows.append(nr)
            fixed += 1
        if fixed:
            out = dict(table)
            out["rows"] = new_rows
            coercions["ob_primary_cb_unglue_shift"] = (
                coercions.get("ob_primary_cb_unglue_shift", 0) + fixed
            )
            logger.info(
                "STOCK_VISION_UNGLUE_OB_PRIMARY_CB mode=shift rate_col=%s "
                "fixed_rows=%s",
                rate_i,
                fixed,
            )
            return out
        return table

    # --- Mode 1: merged Primary+Cb header (insert column) ---
    if rate_i is None or ob_i is None or merged_i is None:
        return table
    if not (rate_i + 1 == ob_i and ob_i + 1 == merged_i):
        return table

    glue_hits = 0
    for row in rows:
        cells = list(row.get("cells") or [])
        if rate_i >= len(cells):
            continue
        raw = cells[rate_i]
        if raw is None:
            continue
        if _split_rate_ob_glue(raw):
            glue_hits += 1
    if glue_hits < 1:
        return table

    # Rebuild headers: Secondary Rate | Ob (Qty) | Primary (Qty) | Cb (Qty)
    new_header_rows: List[List[Dict[str, Any]]] = []
    for row in header_rows:
        if not isinstance(row, list):
            continue
        new_row: List[Dict[str, Any]] = []
        for cell in row:
            if not isinstance(cell, dict):
                continue
            try:
                idx = int(cell.get("col_index"))
            except (TypeError, ValueError):
                continue
            if idx < rate_i:
                new_row.append(dict(cell))
            elif idx == rate_i:
                nc = dict(cell)
                nc["text"] = "Secondary Rate"
                nc["col_index"] = rate_i
                new_row.append(nc)
                new_row.append(
                    {
                        "text": "Ob (Qty)",
                        "col_index": rate_i + 1,
                        "x_center": cell.get("x_center"),
                    }
                )
                new_row.append(
                    {
                        "text": "Primary (Qty)",
                        "col_index": rate_i + 2,
                        "x_center": cell.get("x_center"),
                    }
                )
                new_row.append(
                    {
                        "text": "Cb (Qty)",
                        "col_index": rate_i + 3,
                        "x_center": cell.get("x_center"),
                    }
                )
            elif idx == ob_i or idx == merged_i:
                continue
            else:
                nc = dict(cell)
                nc["col_index"] = idx + 1
                new_row.append(nc)
        if new_row:
            new_header_rows.append(new_row)

    new_rows = []
    for row in rows:
        cells = list(row.get("cells") or [])
        if len(cells) < merged_i + 1:
            cells = cells + [None] * (merged_i + 1 - len(cells))
        rate_raw = cells[rate_i]
        peeled = _split_rate_ob_glue(rate_raw)
        if peeled:
            rate_part, ob_from_rate = peeled
        else:
            rate_part, ob_from_rate = rate_raw, None
        primary_val = cells[ob_i]
        cb_val = cells[merged_i]
        new_cells = (
            list(cells[:rate_i])
            + [rate_part, ob_from_rate, primary_val, cb_val]
            + list(cells[merged_i + 1 :])
        )
        nr = dict(row)
        nr["cells"] = new_cells
        new_rows.append(nr)

    out = dict(table)
    out["header_rows"] = new_header_rows
    out["rows"] = new_rows
    out["column_count"] = column_count + 1
    out["proposed_mapping"] = []
    coercions["ob_primary_cb_unglue"] = coercions.get("ob_primary_cb_unglue", 0) + 1
    logger.info(
        "STOCK_VISION_UNGLUE_OB_PRIMARY_CB mode=merge rate_col=%s ob_col=%s "
        "merged_col=%s glue_rows=%s new_columns=%s",
        rate_i,
        ob_i,
        merged_i,
        glue_hits,
        out["column_count"],
    )
    return out


def _normalize_vision_table(
    table: Dict[str, Any],
    *,
    request_id: str = "-",
    log: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Coerce live Gemini JSON quirks into the mapper's expected multi-table shape.

    Returns ``(normalized_doc, coercions)``. A non-zero coercion count means the
    response schema was not fully honoured.
    """
    coercions: Dict[str, int] = {}
    if not isinstance(table, dict):
        return {}, coercions

    out = dict(table)
    tables_raw = table.get("tables")
    if isinstance(tables_raw, list) and tables_raw:
        tables_out = []
        for i, t in enumerate(tables_raw):
            if not isinstance(t, dict):
                continue
            nt = _normalize_one_table(t, coercions)
            if nt.get("table_index") is None:
                nt["table_index"] = i
                coercions["missing_table_index"] = (
                    coercions.get("missing_table_index", 0) + 1
                )
            tables_out.append(nt)
        out["tables"] = tables_out
    elif "header_rows" in table or "rows" in table:
        # Legacy single-table top level (saved probe responses / older fixtures).
        coercions["legacy_single_table_root"] = 1
        single = _normalize_one_table(table, coercions)
        single.setdefault("table_index", 0)
        single.setdefault("x_range", [0.0, 1.0])
        out["tables"] = [single]
        # Keep top-level mirrors for older callers inspecting column_count etc.
        out["header_rows"] = single.get("header_rows")
        out["rows"] = single.get("rows")
        out["column_count"] = single.get("column_count")
        out["proposed_mapping"] = single.get("proposed_mapping")
    else:
        out["tables"] = []

    if log:
        logger.info(
            "VISION_TABLE_NORMALIZE request_id=%s coercions=%s",
            request_id,
            json.dumps(coercions, sort_keys=True),
        )
    return out, coercions


def _validate_one_table_shape(obj: Dict[str, Any]) -> Optional[str]:
    if "column_count" not in obj or "rows" not in obj:
        return "INVALID_VISION_JSON"
    try:
        int(obj.get("column_count"))
    except (TypeError, ValueError):
        return "INVALID_VISION_JSON"
    if not isinstance(obj.get("rows"), list):
        return "INVALID_VISION_JSON"
    if "header_rows" not in obj or not isinstance(obj.get("header_rows"), list):
        return "INVALID_VISION_JSON"
    if "proposed_mapping" not in obj or not isinstance(
        obj.get("proposed_mapping"), list
    ):
        return "INVALID_VISION_JSON"
    for row in obj.get("rows") or []:
        if not isinstance(row, dict) or "row_index" not in row or "cells" not in row:
            return "INVALID_VISION_JSON"
        if not isinstance(row.get("cells"), list):
            return "INVALID_VISION_JSON"
    return None


def _validate_table_shape(obj: Dict[str, Any]) -> Optional[str]:
    """Return an error code if the object fails basic schema checks.

    Accepts new ``tables`` shape or legacy single-table top level.
    """
    if not isinstance(obj, dict):
        return "INVALID_VISION_JSON"
    tables = obj.get("tables")
    if isinstance(tables, list) and tables:
        for t in tables:
            if not isinstance(t, dict):
                return "INVALID_VISION_JSON"
            err = _validate_one_table_shape(t)
            if err:
                return err
        return None
    # Legacy single-table root.
    if "header_rows" in obj or "rows" in obj:
        return _validate_one_table_shape(obj)
    return "INVALID_VISION_JSON"


def _image_dimensions(img: bytes) -> Tuple[int, int]:
    """Return (width, height) or (0, 0) if unreadable."""
    try:
        from PIL import Image
        import io

        with Image.open(io.BytesIO(img)) as im:
            return int(im.size[0]), int(im.size[1])
    except Exception:
        return 0, 0


def _exif_orient_enabled() -> bool:
    """STOCK_VISION_EXIF_TRANSPOSE — default ON.

    Phone JPEGs often store landscape pixel buffers with Orientation=6; without
    transpose Gemini reads the grid sideways and invents Open/Recd/Sales/Close.
    """
    return os.getenv("STOCK_VISION_EXIF_TRANSPOSE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _exif_skip_landscape_buffer_enabled() -> bool:
    """STOCK_VISION_EXIF_SKIP_LANDSCAPE_BUFFER — default OFF.

    Opt-in for landscape Stock/MR Report photos that already store w>h pixels
    but carry a bogus Orientation=6/8 (transpose would wrongly rotate them to
    portrait and scramble OPENING…CLOSING). Phone portrait JPEGs (landscape
    buffer + Orientation=6) must transpose — otherwise Gemini reads the grid
    sideways and parks CLOSING digits at the wrong end. Keep this OFF unless a
    specific landscape sheet needs the skip.
    """
    return os.getenv(
        "STOCK_VISION_EXIF_SKIP_LANDSCAPE_BUFFER", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _exif_orient_image_bytes(img: bytes) -> bytes:
    """Re-encode upright pixels when EXIF Orientation is set (no-op otherwise)."""
    if not img or not _exif_orient_enabled():
        return img
    try:
        from PIL import Image, ImageOps
        import io

        with Image.open(io.BytesIO(img)) as im:
            ori = int(im.getexif().get(274) or 1)
            if ori in (0, 1):
                return img
            oriented = ImageOps.exif_transpose(im)
            if oriented is None:
                return img
            from services.sales_statement_extractor import (
                _exif_transpose_is_upright_conflict,
            )

            if ori in (5, 6, 7, 8) and _exif_transpose_is_upright_conflict(im, oriented):
                logger.info(
                    "VISION_TABLE_EXIF_TRANSPOSE skipped upright_projection "
                    "orientation=%s size=%sx%s",
                    ori,
                    int(im.size[0]),
                    int(im.size[1]),
                )
                return img
            ow, oh = int(im.size[0]), int(im.size[1])
            nw, nh = int(oriented.size[0]), int(oriented.size[1])
            if (
                _exif_skip_landscape_buffer_enabled()
                and ow > oh
                and nh > nw
            ):
                logger.info(
                    "VISION_TABLE_EXIF_TRANSPOSE skipped landscape_buffer "
                    "orientation=%s size=%sx%s would=%sx%s",
                    ori,
                    ow,
                    oh,
                    nw,
                    nh,
                )
                return img
            buf = io.BytesIO()
            fmt = "JPEG" if img[:2] == b"\xff\xd8" else "PNG"
            save_kw: Dict[str, Any] = {}
            if fmt == "JPEG":
                save_kw["quality"] = 92
                if oriented.mode not in ("RGB", "L"):
                    oriented = oriented.convert("RGB")
            oriented.save(buf, format=fmt, **save_kw)
            out = buf.getvalue()
            logger.info(
                "VISION_TABLE_EXIF_TRANSPOSE orientation=%s size=%sx%s -> %sx%s",
                ori,
                ow,
                oh,
                nw,
                nh,
            )
            return out or img
    except Exception as exc:
        logger.info(
            "VISION_TABLE_EXIF_TRANSPOSE skipped err=%s", type(exc).__name__
        )
        return img


def _phone_portrait_skip_split_enabled() -> bool:
    """STOCK_VISION_SKIP_SPLIT_PHONE_PORTRAIT — default ON.

    After EXIF transpose, phone LstSL photos are ~2448x3264. Eager top/bottom
    split loses Close on the bottom half (no header band) and invents hollow
    rows. One full-frame Vision call fits these grids under the token budget.
    """
    return os.getenv(
        "STOCK_VISION_SKIP_SPLIT_PHONE_PORTRAIT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _phone_portrait_split_min_height() -> int:
    """Taller than this, even narrow phone portraits may split (token budget)."""
    try:
        return max(
            _split_min_height(),
            int(os.getenv("STOCK_VISION_PHONE_SPLIT_MIN_HEIGHT", "4000")),
        )
    except (TypeError, ValueError):
        return max(_split_min_height(), 4000)


def _ssa_qty_value_phone_split_enabled() -> bool:
    """Split tall phone photos of OPENING/RECEIPT × QTY|VALUE (+ DUMP) grids.

    Default ON. One full-frame call on ~2448×3264 dumps slides bottom SKUs
    (TRIPHALA/YASHTI) into neighbors. LstSL qty-only phones stay on the
    phone-portrait skip — this gate requires VALUE (+ DUMP/RECEIPT) chrome.
    """
    return True


def _image_header_looks_like_ssa_qty_value_dump(img: bytes) -> bool:
    """Cheap header OCR: OPENING/RECEIPT/ISSUE with VALUE (optional DUMP)."""
    try:
        import io

        from PIL import Image, ImageEnhance, ImageOps
        import pytesseract
        from services.sales_statement_extractor import safe_exif_transpose_image
    except Exception:
        return False
    try:
        with Image.open(io.BytesIO(img)) as im:
            oriented_im, _ = safe_exif_transpose_image(im)
            rgb = oriented_im.convert("RGB")
            w, h = rgb.size
            if w <= 0 or h <= 0 or h <= w:
                return False
            band = rgb.crop((0, 0, w, max(40, int(h * 0.22))))
            band = ImageEnhance.Contrast(
                band.resize((band.width * 2, band.height * 2))
            ).enhance(1.35)
            text = pytesseract.image_to_string(band, config="--psm 6") or ""
    except Exception:
        return False
    blob = text.upper()
    if not re.search(r"VALUE", blob):
        return False
    hits = 0
    if re.search(r"OPEN", blob):
        hits += 1
    if re.search(r"RECE|RECET", blob):
        hits += 1
    if re.search(r"ISSUE|ISHUE", blob):
        hits += 1
    if re.search(r"CLOS", blob):
        hits += 1
    if re.search(r"\bDUMP\b", blob):
        hits += 1
    return hits >= 3


def _image_is_clean_text_document(img: bytes) -> bool:
    """True for a white page of black text, not a photo of a screen or desk.

    Used only to allow a vertical split on dense continuation pages that the
    phone-portrait skip would otherwise keep as one frame.
    """
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(img)) as im:
            gray = im.convert("L")
            w, h = gray.size
            if w <= 0 or h <= w:
                return False
            px = gray.load()
            white = dark = n = 0
            for y in range(0, h, 8):
                for x in range(0, w, 8):
                    n += 1
                    v = px[x, y]
                    if v > 240:
                        white += 1
                    elif v < 40:
                        dark += 1
            if n < 100:
                return False
            return (white / float(n)) >= 0.80 and (dark / float(n)) < 0.08
    except Exception:
        return False


def _needs_vertical_split(img: bytes) -> bool:
    """Tall / high-res single pages often exceed output token budget.

    Call after ``_exif_orient_image_bytes`` so Orientation=6 phone photos are
    measured upright. Landscape buffers (w >= h) must stay as one image:
    top/bottom halves glue phone chrome and footer labels into headers and
    shift Open/Recd/Sales/Close cells across rows.
    """
    w, h = _image_dimensions(img)
    if h <= 0:
        return False
    # Stacked multi-block scans (OKEN etc.): aspect >= 2 even under 2800px.
    # One full-frame call invents catalog SKUs and shifts Prev Sale → Opening.
    aspect = (h / float(w)) if w > 0 else 0.0
    if _image_is_clean_text_document(img) and w < h and h >= 1500:
        # Phone-tall clean OPENING|VALUE…ISSUE sheets under ~2.8k px: one
        # full-frame call keeps all product rows + printed TOTALS. Eager
        # halves burn the Gemini budget and STRUCTURAL_ERROR the bottom half
        # (losing ISSUE qty rows such as KOFLET EX and TENTEX).
        if h < 2800 and aspect < 2.0:
            logger.info(
                "VISION_TABLE skip_vertical_split clean_text_single_frame "
                "w=%s h=%s aspect=%.2f",
                w,
                h,
                aspect,
            )
            return False
        logger.info(
            "VISION_TABLE need_vertical_split clean_text_document w=%s h=%s",
            w,
            h,
        )
        return True
    stacked_multi_block = w > 0 and aspect >= 2.0 and h >= 1600
    if h >= _split_min_height() or stacked_multi_block:
        # Narrow upright phone frames: prefer one shot unless extremely tall
        # or clearly a stacked multi-block strip (aspect >= 2).
        if (
            _phone_portrait_skip_split_enabled()
            and w < h
            and w < 2800
            and h < _phone_portrait_split_min_height()
            and not stacked_multi_block
        ):
            if _image_is_clean_text_document(img) and h >= 2800:
                logger.info(
                    "VISION_TABLE need_vertical_split clean_text_document "
                    "w=%s h=%s",
                    w,
                    h,
                )
                return True
            # Dense qty|VALUE DUMP phone photos: full-frame slides bottom rows.
            if (
                _ssa_qty_value_phone_split_enabled()
                and h >= 2800
                and _image_header_looks_like_ssa_qty_value_dump(img)
            ):
                logger.info(
                    "VISION_TABLE need_vertical_split ssa_qty_value_phone "
                    "w=%s h=%s",
                    w,
                    h,
                )
                return True
            logger.info(
                "VISION_TABLE skip_vertical_split phone_portrait w=%s h=%s "
                "phone_min_h=%s",
                w,
                h,
                _phone_portrait_split_min_height(),
            )
            return False
        if stacked_multi_block and h < _split_min_height():
            logger.info(
                "VISION_TABLE need_vertical_split stacked_multi_block "
                "w=%s h=%s aspect=%.2f",
                w,
                h,
                aspect,
            )
        return True
    # Portrait-leaning wide sheets only — not landscape desk photos.
    if w < h and w >= 3000 and h >= 2200:
        return True
    return False


def _vertical_halves(img: bytes) -> List[bytes]:
    """Split into overlapping top/bottom crops (JPEG/PNG matching input).

    Stacked multi-block strips (aspect >= 2) use a larger overlap so the
    middle product block and Closing/Cl Value digits are in both halves.
    """
    try:
        from PIL import Image
        import io

        with Image.open(io.BytesIO(img)) as im:
            w, h = im.size
            if h < 400:
                return [img]
            aspect = (h / float(w)) if w > 0 else 0.0
            # Tall stacked OKEN strips: slightly larger overlap for middle block
            # without flooding CROP_OVERLAP_CONFLICT twins (18% was too wide).
            # Phone qty|VALUE dumps (~1.3 aspect, h≥2800): keep bottom SKUs in
            # both halves so TRIPHALA/YASHTI are not cut at the seam.
            if aspect >= 2.0:
                overlap_frac = 0.12
            elif w < h and h >= 2800 and w < 2800:
                overlap_frac = 0.16
            else:
                overlap_frac = 0.10
            overlap = int(h * overlap_frac)
            mid = h // 2
            top_box = (0, 0, w, min(h, mid + overlap))
            bot_box = (0, max(0, mid - overlap), w, h)
            fmt = "JPEG" if img[:2] == b"\xff\xd8" else "PNG"
            out: List[bytes] = []
            for box in (top_box, bot_box):
                crop = im.crop(box)
                buf = io.BytesIO()
                save_kw: Dict[str, Any] = {}
                if fmt == "JPEG":
                    save_kw["quality"] = 95
                    if crop.mode not in ("RGB", "L"):
                        crop = crop.convert("RGB")
                crop.save(buf, format=fmt, **save_kw)
                out.append(buf.getvalue())
            return out
    except Exception:
        return [img]


def render_pdf_pages(file_bytes: bytes, *, zoom: float = 2.5) -> List[bytes]:
    """fitz page renders at the given zoom (PNG bytes)."""
    import fitz

    images: List[bytes] = []
    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception:
        return []
    try:
        for page in doc:
            try:
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                images.append(pix.tobytes("png"))
            except Exception:
                continue
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return images


def _resolve_vision_model_config() -> Tuple[Dict[str, Any], Any]:
    """Return active model config + optional app quota caller without requiring FastAPI."""
    try:
        from app import call_gemini_with_quota, get_current_model_config

        cfg = get_current_model_config()
        if isinstance(cfg, dict) and cfg.get("name"):
            return cfg, call_gemini_with_quota
    except Exception:
        pass
    return (
        {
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
        },
        None,
    )


def extract_stock_table_vision(
    images: List[bytes],
    ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One Gemini call for up to STOCK_VISION_PAGES_PER_CALL images.

    Returns the parsed table dict, or
    ``{"error": "INVALID_VISION_JSON", "raw": "<first 2000 chars>"}``.
    Does not retry on invalid JSON.
    """
    ctx = dict(ctx or {})
    if not images:
        return {"error": "INVALID_VISION_JSON", "raw": ""}

    limit = _pages_per_call()
    batch = list(images[:limit])
    prompt = str(ctx.get("prompt") or build_table_prompt())

    model_config, call_gemini_with_quota = _resolve_vision_model_config()
    override_model = str(ctx.get("model") or "").strip()
    use_model = override_model or model_config["name"]
    max_tokens = _vision_max_output_tokens()
    parts: List[Dict[str, Any]] = [{"text": prompt}]
    for img in batch:
        mime = "image/png"
        if img[:2] == b"\xff\xd8":
            mime = "image/jpeg"
        # Do not set per-part media_resolution: flash-lite rejects it
        # ("Per part media resolution is not supported for this Model").
        parts.append(
            {
                "inline_data": {
                    "mime_type": mime,
                    "data": base64.b64encode(img).decode("ascii"),
                }
            }
        )

    gen_cfg: Dict[str, Any] = {
        "temperature": 0,
        "maxOutputTokens": max_tokens,
        "responseMimeType": "application/json",
        "responseSchema": TABLE_RESPONSE_SCHEMA,
        "thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False},
    }
    # Generation-level mediaResolution is optional; skip for lite models and
    # multi-image requests (Vertex/Gemini rejects HIGH mediaResolution when
    # len(images) > 1 with 400 INVALID_ARGUMENT).
    model_name = str(use_model or "").lower()
    if "lite" not in model_name and len(batch) == 1:
        gen_cfg["mediaResolution"] = "MEDIA_RESOLUTION_HIGH"

    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_cfg,
    }

    # Prefer sales Vertex path when available (quota + cooldown); fall back to app
    # only when the sales wrapper is unavailable — never on timeout/provider errors
    # (that would start a second unbounded Gemini call while slots are exhausted).
    response = None
    _no_fallback_types: tuple = (TimeoutError,)
    try:
        from services.sales_extraction_runtime import (
            SalesExtractionDeadlineExceeded,
            sales_generate_content_via_vertex,
        )
        from services.vertex_gemini_client import GeminiProviderError

        _no_fallback_types = (
            TimeoutError,
            GeminiProviderError,
            SalesExtractionDeadlineExceeded,
        )
        response = sales_generate_content_via_vertex(
            model=use_model,
            payload=payload,
            timeout=int(model_config.get("timeout") or 120),
            label=str(ctx.get("label") or "stock_vision_table"),
        )
    except Exception as exc:
        if isinstance(exc, _no_fallback_types):
            raise
        logger.warning(
            "VISION_TABLE sales_vertex_unavailable falling_back_to_quota "
            "error_type=%s",
            type(exc).__name__,
        )
        if call_gemini_with_quota is None:
            raise
        response = call_gemini_with_quota(
            model=use_model,
            payload=payload,
            timeout=int(model_config.get("timeout") or 120),
            request_type="vision",
        )

    raw_text = _gemini_response_text(response)
    finish_reason = _gemini_finish_reason(response)
    parsed = _extract_json_object(raw_text)
    if parsed is None or _validate_table_shape(parsed) is not None:
        truncated = _looks_truncated_json(raw_text or "", finish_reason)
        logger.info(
            "VISION_TABLE_EXTRACT error=INVALID_VISION_JSON truncated=%s "
            "finish_reason=%s max_output_tokens=%s raw_len=%s",
            truncated,
            finish_reason or "-",
            max_tokens,
            len(raw_text or ""),
        )
        return {
            "error": "INVALID_VISION_JSON",
            "raw": (raw_text or "")[:2000],
            "truncated": truncated,
            "finish_reason": finish_reason or None,
        }
    return parsed


_QTY_VALUE_CHILD_NORMS = frozenset(
    {"qty", "quantity", "qnty", "value", "val", "amt", "amount"}
)
_MOVEMENT_GROUP_NAMES = frozenset({"opening", "purchase", "sales", "closing"})


def _vision_group_qty_value_fanout_enabled() -> bool:
    """Pair OPENING/RECEIPT/ISSUE/CLOSING parents with QTY/VALUE children.

    Default ON. Vision often emits parent bands at cols 1..4 and eight QTY/VALUE
    cells at cols 1..8; index-merge would park CLOSING under ignore.
    """
    return os.getenv(
        "STOCK_VISION_GROUP_QTY_VALUE_FANOUT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _header_cell_movement_group(text: Any) -> Optional[str]:
    from services.stock_header_resolver import _pick_group

    group, _conf, _reason = _pick_group(normalize_header(text))
    if group in _MOVEMENT_GROUP_NAMES:
        return group
    return None


def _header_cell_is_qty_value_child(text: Any) -> bool:
    return normalize_header(text) in _QTY_VALUE_CHILD_NORMS


def _try_fanout_group_qty_value_header_rows(
    rows: Sequence[List[Dict[str, Any]]],
) -> Optional[List[Dict[str, Any]]]:
    """OPENING|RECEIPT|ISSUE|CLOSING × QTY|VALUE → one cell per child column."""
    if not _vision_group_qty_value_fanout_enabled() or len(rows) < 2:
        return None
    for parent_i, child_i in ((0, 1), (1, 0)):
        parents = sorted(
            rows[parent_i],
            key=lambda c: int(c.get("col_index") if c.get("col_index") is not None else -1),
        )
        children = sorted(
            rows[child_i],
            key=lambda c: int(c.get("col_index") if c.get("col_index") is not None else -1),
        )
        group_parents = [p for p in parents if _header_cell_movement_group(p.get("text"))]
        qv_children = [
            c for c in children if _header_cell_is_qty_value_child(c.get("text"))
        ]
        if len(group_parents) < 2 or len(qv_children) < 4:
            continue
        # Need a qty+value pair per parent band (Opening…Closing).
        if len(qv_children) < 2 * len(group_parents):
            continue
        paired_n = 2 * len(group_parents)
        paired_children = qv_children[:paired_n]
        first_parent_idx = int(
            group_parents[0].get("col_index")
            if group_parents[0].get("col_index") is not None
            else 0
        )
        leading = [
            p
            for p in parents
            if int(p.get("col_index") if p.get("col_index") is not None else -1)
            < first_parent_idx
        ]
        # Vision often emits ITEM DESCRIPTION on the QTY/VALUE child row at
        # col 0 while OPENING/RECEIPT parents start at col 1. Parent-only
        # leading then drops the product column and maps QTY→col 0.
        if not leading and os.getenv(
            "STOCK_VISION_FANOUT_CHILD_LEADING", "true"
        ).strip().lower() in {"1", "true", "yes", "on"}:
            first_qv_idx = int(
                paired_children[0].get("col_index")
                if paired_children[0].get("col_index") is not None
                else 0
            )
            leading = [
                c
                for c in children
                if int(c.get("col_index") if c.get("col_index") is not None else -1)
                < first_qv_idx
                and not _header_cell_is_qty_value_child(c.get("text"))
                and not _header_cell_movement_group(c.get("text"))
            ]
            if leading:
                logger.info(
                    "VISION_TABLE GROUP_QTY_VALUE_FANOUT_CHILD_LEADING cols=%s",
                    [str(c.get("text") or "") for c in leading],
                )
        out: List[Dict[str, Any]] = []
        col_i = 0
        for cell in leading:
            out.append(
                {
                    "text": str(cell.get("text") or ""),
                    "col_index": col_i,
                    "x_center": cell.get("x_center"),
                    "subheader_text": None,
                }
            )
            col_i += 1
        for gi, parent in enumerate(group_parents):
            parent_text = str(parent.get("text") or "")
            for child in paired_children[2 * gi : 2 * gi + 2]:
                child_text = str(child.get("text") or "")
                # Child as text + parent as subheader: "OPENIN QTY" falsely
                # matches total alias "in qty"; "QTY"/"OPENIN" resolves opening.
                out.append(
                    {
                        "text": child_text,
                        "col_index": col_i,
                        "x_center": child.get("x_center") or parent.get("x_center"),
                        "subheader_text": parent_text or None,
                    }
                )
                col_i += 1
        # Keep trailing DUMP QTY / SEP / AUG so LMS months never steal ISSUE.
        last_paired_idx = int(
            paired_children[-1].get("col_index")
            if paired_children[-1].get("col_index") is not None
            else -1
        )
        trailing = [
            c
            for c in children
            if int(c.get("col_index") if c.get("col_index") is not None else -1)
            > last_paired_idx
        ]
        for cell in trailing:
            raw = str(cell.get("text") or "").strip()
            if not raw:
                continue
            norm = normalize_header(raw)
            if re.fullmatch(
                r"(?i)jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|lms|avg|average",
                norm,
            ):
                label, sub = "LMS", "LMS"
            elif re.search(r"(?i)\bdump\b", norm) or _header_cell_is_qty_value_child(
                raw
            ):
                label, sub = "DUMP QTY", "DUMP"
            else:
                label, sub = raw, "LMS"
            out.append(
                {
                    "text": label,
                    "col_index": col_i,
                    "x_center": cell.get("x_center"),
                    "subheader_text": sub,
                }
            )
            col_i += 1
        if len(out) < 6:
            continue
        logger.info(
            "VISION_TABLE GROUP_QTY_VALUE_FANOUT cols=%s",
            [
                (
                    str(c.get("text") or "")
                    + ("/" + str(c.get("subheader_text")) if c.get("subheader_text") else "")
                )
                for c in out
            ],
        )
        return out
    return None


def _join_split_header_fragments(prev: str, nxt: str) -> str:
    """Join Vision-split header tokens that share one col_index.

    Examples: PACKIN+G → PACKING, SL.VALU+E → SL.VALUE, CL.VALU+E → CL.VALUE.
    """
    a = str(prev or "").strip()
    b = str(nxt or "").strip()
    if not a:
        return b
    if not b:
        return a
    # Already complete — ignore a trailing OCR crumb.
    if re.fullmatch(r"(?i)packing|sl\.?\s*value|cl\.?\s*value|op\.?\s*stk", a):
        return a
    # Short suffix glued onto a truncated word (VALU+E, PACKIN+G).
    if len(b) <= 3 and re.fullmatch(r"[A-Za-z0-9.]+", b):
        glued = a + b
        # Normalize common glued labels.
        glued_u = re.sub(r"\s+", "", glued.upper())
        if glued_u in {"PACKING", "PACKIN G"}:
            return "PACKING"
        if glued_u.replace(".", "") in {"SLVALUE", "SLVALUE"}:
            return "SL.VALUE"
        if glued_u.replace(".", "") in {"CLVALUE", "CLVALUE"}:
            return "CL.VALUE"
        if glued_u.replace(".", "") in {"OPSTK", "OPSTOCK"}:
            return "OP.STK"
        if glued_u.replace(".", "") in {"CLSTK", "CLSTOCK"}:
            return "CL.STK"
        return glued
    if a.upper() == b.upper():
        return a
    return f"{a} {b}".strip()


def _flatten_header_cells(
    header_rows: Sequence[Any], column_count: int
) -> List[Dict[str, Any]]:
    """Combine multi-row headers into resolve_columns cells."""
    rows: List[List[Dict[str, Any]]] = []
    for raw_row in header_rows or []:
        if not isinstance(raw_row, list):
            continue
        cells = [c for c in raw_row if isinstance(c, dict)]
        if cells:
            rows.append(cells)
    if not rows:
        return []

    fanned = _try_fanout_group_qty_value_header_rows(rows)
    if fanned is not None:
        by_index = {int(c["col_index"]): c for c in fanned}
        width = max(int(column_count or 0), max(by_index) + 1 if by_index else 0)
        for idx in range(width):
            by_index.setdefault(
                idx,
                {
                    "text": "",
                    "col_index": idx,
                    "x_center": None,
                    "subheader_text": None,
                },
            )
        return [by_index[i] for i in sorted(by_index)]

    by_index: Dict[int, Dict[str, Any]] = {}
    for cell in rows[0]:
        idx = int(cell.get("col_index") if cell.get("col_index") is not None else -1)
        if idx < 0:
            continue
        inline_sub = cell.get("subheader_text")
        inline_sub_s = (
            str(inline_sub).strip() if inline_sub not in (None, "") else None
        ) or None
        frag = str(cell.get("text") or "").strip()
        if idx in by_index:
            # Same col_index fragments: PACKIN+G → PACKING, SL.VALU+E → SL.VALUE.
            # Taking only the last fragment left pack/sales_value as ignore ("G"/"E").
            prev = str(by_index[idx].get("text") or "").strip()
            joined = _join_split_header_fragments(prev, frag)
            by_index[idx]["text"] = joined
            if cell.get("x_center") is not None:
                by_index[idx]["x_center"] = cell.get("x_center")
            if inline_sub_s:
                by_index[idx]["subheader_text"] = inline_sub_s
            continue
        by_index[idx] = {
            "text": frag,
            "col_index": idx,
            "x_center": cell.get("x_center"),
            # Vision sometimes puts QTY/VALUE on the same cell as the parent band.
            "subheader_text": inline_sub_s,
        }

    if len(rows) >= 2:
        for cell in rows[1]:
            idx = int(cell.get("col_index") if cell.get("col_index") is not None else -1)
            if idx < 0:
                continue
            sub = str(cell.get("text") or "")
            if idx in by_index:
                # Second header row is authoritative when present.
                by_index[idx]["subheader_text"] = sub or by_index[idx].get(
                    "subheader_text"
                )
                # Prefer x_center from the data-aligned sub-row when present.
                if cell.get("x_center") is not None:
                    by_index[idx]["x_center"] = cell.get("x_center")
            else:
                by_index[idx] = {
                    "text": sub,
                    "col_index": idx,
                    "x_center": cell.get("x_center"),
                    "subheader_text": None,
                }

    # Ensure column_count slots exist (empty → ignore later).
    for idx in range(int(column_count or 0)):
        by_index.setdefault(
            idx,
            {
                "text": "",
                "col_index": idx,
                "x_center": None,
                "subheader_text": None,
            },
        )
    return [by_index[i] for i in sorted(by_index)]


def _x_order_violation(header_cells: List[Dict[str, Any]]) -> bool:
    last_x: Optional[float] = None
    last_i: Optional[int] = None
    for cell in sorted(header_cells, key=lambda c: int(c.get("col_index") or 0)):
        x = cell.get("x_center")
        idx = int(cell.get("col_index") or 0)
        if x is None:
            continue
        try:
            xf = float(x)
        except (TypeError, ValueError):
            continue
        if last_x is not None and last_i is not None and idx > last_i and xf < last_x:
            return True
        last_x = xf
        last_i = idx
    return False


def _merge_proposed_mapping(
    columns: List[Dict[str, Any]],
    proposed: Sequence[Dict[str, Any]],
    errors: List[str],
) -> List[Dict[str, Any]]:
    """Resolver is authoritative; model fills low-confidence ignore only.

    Never invent return/expiry fields unless the printed header text itself
    resolves to that group (no phantom SaleRet column).
    """
    from services.stock_header_resolver import (
        ALIASES as _HEADER_ALIASES,
        _is_rate,
        _pick_group,
        normalize_header,
    )

    _non_qty_aliases = {
        normalize_header(a) for a in _HEADER_ALIASES.get("non_stock_qty", [])
    }

    _HEADER_MATCH_REQUIRED = frozenset(
        {
            "sales_return_qty",
            "purchase_return_qty",
            "expiry_damage_qty",
            "closing_qty",
            "closing_value",
            # Never invent free columns from numeric/data "headers".
            "free_in_qty",
            "free_out_qty",
        }
    )
    _GROUP_FOR_CANON = {
        "sales_return_qty": "sales_return",
        "purchase_return_qty": "purchase_return",
        "expiry_damage_qty": "expiry_damage",
        "closing_qty": "closing",
        "closing_value": "closing",
        "free_in_qty": "free",
        "free_out_qty": "free",
    }

    by_prop = {}
    for entry in proposed or []:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("col_index"))
        except (TypeError, ValueError):
            continue
        canon = str(entry.get("canonical") or "ignore")
        try:
            conf = float(entry.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        by_prop[idx] = (canon, conf)

    out: List[Dict[str, Any]] = []
    for col in columns:
        item = dict(col)
        idx = int(col.get("col_index") or 0)
        resolver_canon = str(col.get("canonical") or "ignore")
        try:
            resolver_conf = float(col.get("confidence") or 0.0)
        except (TypeError, ValueError):
            resolver_conf = 0.0
        item["source"] = "resolver"
        if idx in by_prop:
            model_canon, model_conf = by_prop[idx]
            header_ok = True
            if str(col.get("reason") or "") == "date_or_near_expiry":
                # Date headers (Expiry / M.EXP) must never become expiry_damage_qty.
                header_ok = False
            elif model_canon in _HEADER_MATCH_REQUIRED:
                header_norm = normalize_header(col.get("header_text"))
                group, _gconf, _reason = _pick_group(header_norm)
                header_ok = _GROUP_FOR_CANON.get(model_canon) == group
                # Bare "expiry" is a date column in resolve_columns; do not
                # revive it as damage qty via proposed_mapping.
                if model_canon == "expiry_damage_qty" and header_norm in {
                    "expiry",
                    "expiry date",
                    "exp date",
                    "exp dt",
                }:
                    header_ok = False
            header_norm = normalize_header(col.get("header_text"))
            # LMS / LstSL / Prev Sale must never be remapped to opening/purchase
            # or this-period sales by the model.
            if header_norm in {
                "lms",
                "lstsl",
                "lst sl",
                "prev sale",
                "prev sales",
                "prev. sale",
                "previous sale",
                "previous sales",
                "previous last sale",
                "prev last sale",
                # Truncated OCR: Previous La / Si / Sa.
                "previous la",
                "previous si",
                "previous sa",
                "prev la",
                "prev si",
                "prev sa",
            } or resolver_canon == "lms" or (
                header_norm.startswith("previous ")
                and header_norm
                not in {
                    "previous",
                    "previous opening",
                    "previous balance",
                }
            ):
                if model_canon in {
                    "opening_qty",
                    "opening_value",
                    "purchase_qty",
                    "purchase_value",
                    "sales_qty",
                    "sales_value",
                }:
                    header_ok = False
                    errors.append(f"LMS_MODEL_BLOCK col={idx}")
            # Printed Free between Sales and Sales RTN must stay free_out —
            # model often remaps it to sales_qty and shifts Sale Value left.
            if header_norm == "free" or resolver_canon == "free_out_qty":
                if (
                    model_canon in CANONICAL_FIELDS
                    and model_canon not in {"free_out_qty", "ignore"}
                ):
                    header_ok = False
                    errors.append(f"FREE_MODEL_BLOCK col={idx}")
            # Stk. Value / stock value is closing stock money, never opening_value.
            if header_norm in {
                "stk value",
                "stk val",
                "stkval",
                "stock value",
                "stock-value",
            } or resolver_canon == "closing_value":
                if model_canon == "opening_value":
                    header_ok = False
                    errors.append(f"STK_VALUE_NOT_OPENING col={idx}")
                    logger.info(
                        "STOCK_VISION_STK_VALUE_NOT_OPENING col=%s text=%r",
                        idx,
                        col.get("header_text"),
                    )
            # Rate / NRV / Age must never become opening (or other movement qty).
            # Check ALIASES directly so NRV is blocked even when
            # STOCK_HEADER_IGNORE_NON_QTY is off (resolver skips that group).
            header_tokens = set(header_norm.split())
            looks_non_qty = bool(header_norm) and (
                header_norm in _non_qty_aliases
                or bool(header_tokens & _non_qty_aliases)
            )
            rate_or_non_qty = (
                resolver_canon == "rate"
                or _is_rate(header_norm)
                or looks_non_qty
            )
            if rate_or_non_qty and model_canon in {
                "opening_qty",
                "opening_value",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
                "receipts_qty",
                "receipts_value",
                # nonMoveQty is stagnant stock — never outward movement.
                "other_outward_qty",
                "expiry_damage_qty",
                "free_in_qty",
                "free_out_qty",
            }:
                header_ok = False
                errors.append(f"RATE_NON_QTY_MODEL_BLOCK col={idx}")
                logger.info(
                    "STOCK_VISION_RATE_NON_QTY_MODEL_BLOCK col=%s text=%r "
                    "model=%s resolver=%s",
                    idx,
                    col.get("header_text"),
                    model_canon,
                    resolver_canon,
                )
            # Company/division titles are not packing (model often guesses pack).
            if model_canon == "pack" and _header_is_company_not_pack(
                col.get("header_text")
            ):
                header_ok = False
                errors.append(f"COMPANY_HEADER_NOT_PACK col={idx}")
                logger.info(
                    "STOCK_VISION_COMPANY_HEADER_NOT_PACK col=%s text=%r",
                    idx,
                    col.get("header_text"),
                )
            # OCR truncations: ISSU→sales, CLOSIN→closing. Model must not
            # remap them to purchase/opening_value (drops printed closing).
            header_compact = re.sub(r"\s+", "", header_norm)
            header_group, _, _ = _pick_group(header_norm)
            if header_group == "sales" or header_compact.startswith("iss"):
                if model_canon in {
                    "purchase_qty",
                    "purchase_value",
                    "opening_qty",
                    "opening_value",
                    "closing_qty",
                    "closing_value",
                }:
                    header_ok = False
                    errors.append(f"ISSUE_NOT_PURCHASE_MODEL_BLOCK col={idx}")
            if header_group == "closing" or header_compact.startswith("clos"):
                if model_canon in {
                    "opening_qty",
                    "opening_value",
                    "purchase_qty",
                    "purchase_value",
                    "sales_qty",
                    "sales_value",
                }:
                    header_ok = False
                    errors.append(f"CLOSING_NOT_OPENING_MODEL_BLOCK col={idx}")
            # Truncated RECEIPT (RECEI) is purchase, never a second opening.
            if header_compact.startswith("rece") and model_canon in {
                "opening_qty",
                "opening_value",
                "sales_qty",
                "closing_qty",
            }:
                header_ok = False
                errors.append(f"RECEIPT_NOT_OPENING_MODEL_BLOCK col={idx}")
            if (
                resolver_canon == "ignore"
                and resolver_conf < 0.5
                and model_canon in CANONICAL_FIELDS
                and model_canon != "ignore"
                and header_ok
            ):
                item["canonical"] = model_canon
                item["confidence"] = model_conf
                item["source"] = "model"
                item["reason"] = "proposed_mapping"
            elif (
                header_ok
                and resolver_conf >= 0.8
                and model_canon in CANONICAL_FIELDS
                and model_canon != "ignore"
                and model_canon != resolver_canon
            ):
                errors.append(f"MAPPING_DISAGREE col={idx}")
            elif (
                header_ok
                and resolver_canon != "ignore"
                and resolver_conf >= 0.5
                and model_canon in CANONICAL_FIELDS
                and model_canon != "ignore"
                and model_canon != resolver_canon
            ):
                # Keep resolver when it already matched a movement header
                # (e.g. CLOSIN→closing_qty at 0.75); do not let model win.
                errors.append(f"MAPPING_DISAGREE col={idx}")
        out.append(item)
    # After model fills an ignore qty, re-attach orphan VALUE to its left qty.
    _reinherit_orphan_value_columns(out)
    return out


def _reinherit_orphan_value_columns(columns: List[Dict[str, Any]]) -> None:
    """Bare VALUE right of a newly mapped qty → that group's value field.

    Only touches VALUE-marker orphans — never unknown headers like ZZZ.
    """
    from services.stock_header_resolver import (
        _GROUP_TO_VALUE,
        normalize_header,
    )

    _QTY_TO_GROUP = {
        "opening_qty": "opening",
        "purchase_qty": "purchase",
        "sales_qty": "sales",
        "closing_qty": "closing",
    }
    for i, col in enumerate(columns):
        if not isinstance(col, dict):
            continue
        if str(col.get("canonical") or "") != "ignore":
            continue
        hdr = normalize_header(col.get("header_text"))
        is_value_header = bool(col.get("is_value")) or hdr in {
            "value",
            "val",
            "amt",
            "amount",
            "rs",
        }
        if str(col.get("reason") or "") != "orphan_value" and not is_value_header:
            continue
        if i == 0:
            continue
        left = columns[i - 1]
        left_canon = str(left.get("canonical") or "")
        group = _QTY_TO_GROUP.get(left_canon)
        if not group or group not in _GROUP_TO_VALUE:
            continue
        col["canonical"] = _GROUP_TO_VALUE[group]
        col["is_value"] = True
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.8)
        col["reason"] = "inherit_left_qty_after_merge"
        col["source"] = col.get("source") or "resolver"
        logger.info(
            "STOCK_VISION_VALUE_REINHERIT col=%s -> %s left=%s",
            col.get("col_index"),
            col["canonical"],
            left_canon,
        )


_GARBAGE_QTY_TOKEN = re.compile(r"^[pP]\d{1,4}$")


def _flag_qty_value_geometry_suspicion(item: Dict[str, Any]) -> None:
    """Flag rows where qty/value look swapped — never rewrite printed numbers."""
    extra = item.setdefault("extra", {})
    opening_qty = item.get("opening_qty")
    opening_value = item.get("opening_value")
    if opening_value is None and isinstance(extra, dict):
        opening_value = extra.get("opening_value")
    receipts_qty = item.get("receipts_qty")
    flags = list(extra.get("flags") or []) if isinstance(extra, dict) else []
    try:
        oq = float(opening_qty) if opening_qty is not None else None
        ov = float(opening_value) if opening_value is not None else None
        rq = float(receipts_qty) if receipts_qty is not None else None
    except (TypeError, ValueError):
        return
    suspicious = False
    # Classic shift: money parked in receipts_qty while opening_value holds a
    # small integer that looks like a quantity.
    if (
        rq is not None
        and ov is not None
        and rq >= 20
        and abs(rq - int(rq)) > 0.001
        and ov == int(ov)
        and 0 < ov < 50
        and (oq is None or oq == 0)
    ):
        suspicious = True
    if suspicious and "QTY_VALUE_GEOMETRY_SUSPECTED" not in flags:
        flags.append("QTY_VALUE_GEOMETRY_SUSPECTED")
        extra["flags"] = flags
        extra["row_status"] = "COLUMN_ASSIGNMENT_SUSPECTED"
        logger.info(
            "VISION_TABLE QTY_VALUE_GEOMETRY_SUSPECTED product=%s "
            "opening_qty=%s opening_value=%s receipts_qty=%s",
            str(item.get("product_name") or "")[:60],
            opening_qty,
            opening_value,
            receipts_qty,
        )


def _closing_qty_raw_text(item: Dict[str, Any]) -> Optional[str]:
    """Best-effort printed text for the value currently in closing_qty."""
    cq = item.get("closing_qty")
    if cq is None:
        return None
    try:
        cq_f = float(cq)
    except (TypeError, ValueError):
        return None
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    candidates: List[Any] = []
    phys = extra.get("physical_cells")
    if isinstance(phys, dict):
        candidates.extend(phys.values())
    raw = extra.get("vision_raw_cells")
    if isinstance(raw, (list, tuple)):
        candidates.extend(raw)
    for cell in candidates:
        if cell is None:
            continue
        text = str(cell).strip()
        if not text:
            continue
        try:
            parsed = float(text.replace(",", ""))
        except (TypeError, ValueError):
            continue
        if abs(parsed - cq_f) <= 0.001:
            return text
    return None


def _looks_money(val: Any, *, raw_text: Optional[str] = None) -> bool:
    """True for rupee-like amounts (decimals, thousands commas, or large wholes)."""
    text = raw_text if raw_text is not None else (str(val) if isinstance(val, str) else None)
    if text is not None:
        s = str(text).strip()
        # MR Report SALE/FREE qtys print three decimals (1970.500, 4.500) — not money.
        if re.search(r"\.\d{3}\s*$", s.replace(",", "")):
            return False
        if re.search(r",\d{3}", s):
            return True
        if re.search(r"\.\d{2}\s*$", s):
            try:
                parsed = abs(float(s.replace(",", "")))
                # Vision often formats qty as "38.00"; treat small wholes as qty.
                if abs(parsed - int(parsed)) <= 0.001 and parsed < 500.0:
                    return False
                return parsed >= 1.0
            except (TypeError, ValueError):
                pass
    try:
        v = float(str(val).replace(",", "")) if val is not None else None
    except (TypeError, ValueError):
        return False
    if v is None or abs(v) < 1.0:
        return False
    # Paise / decimal rupees.
    if abs(v - int(v)) > 0.001:
        return True
    # Whole-rupee VALUE cells (e.g. 3,276.00 → 3276.0) are far above pack qtys.
    return abs(v) >= 500.0


def _looks_small_qty(val: Any) -> bool:
    try:
        v = float(val)
    except (TypeError, ValueError):
        return False
    return abs(v - int(v)) <= 0.001 and 0 <= abs(v) < 500


def _looks_stock_qty_token(val: Any, *, raw_text: Optional[str] = None) -> bool:
    """True for printed stock qtys, including large closings and 3-dp frees.

    MR Report SALE QTY / SALE FREE often print 1970.500 / 4.500 / .250.
    ``_looks_small_qty`` rejects those (decimal, or >=500), which blocks
    PUR_FREE_SALE_CLOSING_SHIFT. Whole numbers of any size count as qty;
    classic 2-dp money does not.
    """
    text = raw_text
    if text is None and isinstance(val, str):
        text = val
    try:
        v = float(str(val).replace(",", "")) if val is not None else None
    except (TypeError, ValueError):
        return False
    if v is None:
        return False
    av = abs(v)
    if text is not None:
        s = str(text).strip().replace(",", "")
        if re.search(r"\.\d{3}\s*$", s):
            return True
        if re.search(r"\.\d{2}\s*$", s):
            # "38.00" style whole qty; real money stays money.
            if abs(v - int(v)) <= 0.001 and av < 500.0:
                return True
            return False
    if abs(v - int(v)) <= 0.001:
        return True
    frac = av - int(av)
    if (
        abs(frac - 0.5) < 0.001
        or abs(frac - 0.25) < 0.001
        or abs(frac - 0.75) < 0.001
    ):
        return av < 100000.0
    return False


def _closing_value_missing(item: Dict[str, Any]) -> bool:
    """True when closing_value was not printed (None or field_source missing)."""
    cv = item.get("closing_value")
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get("closing_value") == "missing":
        return True
    if cv is None:
        return True
    try:
        return float(cv) == 0.0 and fs.get("closing_value") in {None, "missing"}
    except (TypeError, ValueError):
        return cv in {"", "-", "—", "–"}


def _column_map_item_pack_free_return(
    column_map: Sequence[Dict[str, Any]],
) -> bool:
    """ITEM|PACK|OPENING|PURCHASE|FREE|P.RETURN|…|SALE|…|CLOSING qty-only family."""
    canons = {
        str(c.get("canonical") or "")
        for c in (column_map or [])
        if isinstance(c, dict)
    }
    blob = " ".join(
        str(c.get("header_text") or "").upper()
        for c in (column_map or [])
        if isinstance(c, dict)
    )
    if re.search(r"\bVAL(?:UE)?\b", blob):
        return False
    # PRODUCT NAME & PACKING | RATE | … | L.M.S. | SALES QTY | SALES Free is a
    # different qty-only family — SALES Free must not stamp item_pack_free_return
    # (that route rereads SALE-column money footers that are not printed here).
    if "rate" in canons and (
        "lms" in canons or re.search(r"\bL\.?\s*M\.?\s*S\b|\bLMS\b", blob)
    ):
        return False
    if re.search(r"PRODUCT\s+NAME\s*&?\s*PACKING", blob):
        return False
    has_open = "opening_qty" in canons
    has_pur = bool(canons & {"purchase_qty", "receipts_qty"})
    has_sale = "sales_qty" in canons
    has_close = "closing_qty" in canons
    has_ret = bool(canons & {"purchase_return_qty", "sales_return_qty"})
    # Require purchase-side FREE (free_in), not only trailing SALES Free.
    has_free = "free_in_qty" in canons or bool(
        re.search(r"\bFREE\b", blob)
        and re.search(r"\bP\.?\s*RET|\bPURC|\bPURCHASE\b", blob)
        and "free_out_qty" in canons
    )
    return bool(has_open and has_pur and has_sale and has_close and has_ret and has_free)


def _vision_result_is_qty_only_op_pur_sales_cl(result: Dict[str, Any]) -> bool:
    """Opening + purchase + sales + closing headers with no VALUE column."""
    extra = (result.get("totals") or {}).get("extra") or {}
    column_map = extra.get("column_map") or []
    texts: List[str] = []
    canons: set = set()
    if isinstance(column_map, list):
        for col in column_map:
            if not isinstance(col, dict):
                continue
            texts.append(str(col.get("header_text") or ""))
            c = str(col.get("canonical") or "").strip()
            if c:
                canons.add(c)
    if not texts:
        items = result.get("line_items") or []
        first = next((i for i in items if isinstance(i, dict)), None) or {}
        headers = ((first.get("extra") or {}).get("vision_column_headers") or [])
        texts = [str(h or "") for h in headers]
    blob = " ".join(texts).upper()
    if re.search(r"\bVAL(?:UE)?\b", blob):
        return False
    has_open = ("opening_qty" in canons) or bool(re.search(r"\bOPEN", blob))
    has_pur = ("purchase_qty" in canons) or bool(
        re.search(r"\bPURCHAS|\bRECEIPT|\bRECD\b|\bRCPTS?\b", blob)
    )
    has_sale = ("sales_qty" in canons) or bool(re.search(r"\bSALE|\bISSUE\b", blob))
    has_close = ("closing_qty" in canons) or bool(re.search(r"\bCLOS", blob))
    return bool(has_open and has_pur and has_sale and has_close)


def _keep_printed_op_pur_sales_cl_enabled() -> bool:
    return os.getenv(
        "STOCK_VISION_KEEP_PRINTED_OP_PUR_SALES_CL", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _keep_printed_op_pur_sales_cl(
    result: Dict[str, Any],
    counts: Optional[Dict[str, Any]] = None,
) -> bool:
    """Keep Vision when Op/Pur/Sales/Cl qty-only headers resolved (no STRUCTURAL)."""
    if not _vision_result_is_qty_only_op_pur_sales_cl(result):
        return False
    if not _keep_printed_op_pur_sales_cl_enabled():
        return False
    counts = counts or {}
    try:
        structural = int(counts.get("STRUCTURAL_ERROR") or 0)
    except (TypeError, ValueError):
        structural = 0
    return structural == 0


def _keep_printed_op_pur_sales_cl_enabled() -> bool:
    return os.getenv(
        "STOCK_VISION_KEEP_PRINTED_OP_PUR_SALES_CL", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _keep_printed_op_pur_sales_cl(
    result: Dict[str, Any],
    counts: Optional[Dict[str, Any]] = None,
) -> bool:
    """Keep Vision when Op/Pur/Sales/Cl qty-only headers resolved (no STRUCTURAL)."""
    if not _vision_result_is_qty_only_op_pur_sales_cl(result):
        return False
    if not _keep_printed_op_pur_sales_cl_enabled():
        return False
    counts = counts or {}
    try:
        structural = int(counts.get("STRUCTURAL_ERROR") or 0)
    except (TypeError, ValueError):
        structural = 0
    return structural == 0


def _vision_result_is_oric_qty_value_grid(result: Dict[str, Any]) -> bool:
    """OPENING|RECEIPT|ISSUE|CLOSING × QTY|VALUE (STOCK & SALES ANALYSIS)."""
    extra = (result.get("totals") or {}).get("extra") or {}
    column_map = extra.get("column_map") or []
    canons: set = set()
    if isinstance(column_map, list):
        for col in column_map:
            if not isinstance(col, dict):
                continue
            c = str(col.get("canonical") or "").strip()
            if c:
                canons.add(c)
    needed = {
        "opening_qty",
        "opening_value",
        "purchase_qty",
        "purchase_value",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    }
    return needed.issubset(canons)


def _vision_result_oric_qv_money_hits(result: Dict[str, Any]) -> int:
    """Rows with a printed opening_value or closing_value money cell."""
    hits = 0
    for item in result.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        fs = (item.get("extra") or {}).get("field_source") or {}
        money = False
        for field in ("opening_value", "closing_value", "sales_value"):
            if fs.get(field) != "printed":
                continue
            try:
                if abs(float(item.get(field) or 0)) > 0.01:
                    money = True
                    break
            except (TypeError, ValueError):
                continue
        if not money:
            ex = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            if fs.get("purchase_value") == "printed":
                try:
                    if abs(float((ex or {}).get("purchase_value") or 0)) > 0.01:
                        money = True
                except (TypeError, ValueError):
                    pass
        if money:
            hits += 1
    return hits


def _vision_headers_qty_only_oric(item: Dict[str, Any]) -> bool:
    """True when Vision headers are qty-only movement cols (no VALUE).

    Covers OPENING/RECEIPT/ISSUE/CLOSING and Opening stock / Purchased Qty /
    Sales Qty / Closing Stock. Large whole closings (e.g. 975) must stay qty.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)) or not headers:
        return False
    blob = " ".join(str(h or "").upper() for h in headers)
    if re.search(r"\bVAL(?:UE)?\b", blob):
        return False
    has_open = bool(re.search(r"\bOPEN", blob))
    has_close = bool(re.search(r"\bCLOS", blob))
    has_mid = bool(
        re.search(r"\b(?:RECEIPT|ISSUE|SALE|PURCH)", blob)
    )
    return has_open and has_close and has_mid


def _vision_headers_look_like_oric_qty_value(item: Dict[str, Any]) -> bool:
    """True when Vision headers are OPENING…CLOSING × QTY|VALUE (SSA ANALYSIS)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    money_printed = bool(
        fs.get("opening_value") == "printed"
        or fs.get("closing_value") == "printed"
        or fs.get("sales_value") == "printed"
        or fs.get("purchase_value") == "printed"
    )
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)) or not headers:
        return money_printed
    blob = " ".join(str(h or "").upper() for h in headers)
    if not re.search(r"\bVAL(?:UE)?\b", blob):
        return False
    has_open = bool(re.search(r"\bOPEN", blob))
    has_close = bool(re.search(r"\bCLOS", blob))
    has_mid = bool(re.search(r"\b(?:RECEIPT|ISSUE|SALE|PURCH)", blob))
    if has_open and has_close and has_mid:
        return True
    # Child-only QTY/VALUE fanout headers omit OPEN/CLOS parent text.
    qty_hits = len(re.findall(r"\bQTY\.?\b", blob))
    return money_printed and qty_hits >= 3


def _repair_closing_qty_parked_in_value(item: Dict[str, Any]) -> bool:
    """Move closing qty that landed in closing_value back to closing_qty.

    When closing_qty is empty/0 and closing_value is a whole number that
    equals opening+receipt-sales, that digit is printed closing qty mis-slotted
    into the value field — re-slot only, never invent. Applies to qty-only ORIC
    and to rows whose VALUE field_source was wrongly marked printed.
    """
    if not _closing_qty_parked_in_value_repair_enabled():
        return False
    cv = item.get("closing_value")
    try:
        cv_f = float(cv)
    except (TypeError, ValueError):
        return False
    if abs(cv_f) < 0.001:
        return False
    cq = item.get("closing_qty")
    cq_missing = cq is None
    try:
        if cq is not None and abs(float(cq)) > 0.001:
            return False
        if cq is not None:
            cq_missing = abs(float(cq)) <= 0.001
    except (TypeError, ValueError):
        cq_missing = True
    if not cq_missing:
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    flags = list(extra.get("flags") or [])
    # Must be whole (no paisa) — money like 6285.60 stays put.
    try:
        if abs(cv_f - int(cv_f)) > 0.001:
            return False
    except (TypeError, ValueError):
        return False
    # Identity gate: printed digit in closing_value equals expected closing qty.
    try:
        opening = float(item.get("opening_qty") or 0)
        receipt = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") not in (None, "")
            else (item.get("purchase_qty") or 0)
        )
        sales = float(item.get("sales_qty") or 0)
        if abs((opening + receipt - sales) - cv_f) > 0.51:
            return False
    except (TypeError, ValueError):
        return False

    item["closing_qty"] = cv_f
    item["closing_value"] = None
    fs["closing_qty"] = "printed"
    fs["closing_value"] = "missing"
    flags = list(extra.get("flags") or [])
    if "CLOSING_QTY_PARKED_IN_VALUE" not in flags:
        flags.append("CLOSING_QTY_PARKED_IN_VALUE")
    # Drop the mistaken money-park flag if present.
    flags = [f for f in flags if f != "CLOSING_VALUE_PARKED_IN_QTY"]
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE CLOSING_QTY_PARKED_IN_VALUE product=%s "
        "closing_qty=%s closing_value=missing",
        str(item.get("product_name") or "")[:60],
        item.get("closing_qty"),
    )
    return True


def _compact_printed_header(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _printed_clqty_clval_role(header_text: Any) -> Optional[str]:
    """Role of a printed closing header. Bare Closing / Sale / Value stay unmatched."""
    compact = _compact_printed_header(header_text)
    if compact in {
        "clqty",
        "clqnty",
        "clquantity",
        "closingqty",
        "clstock",
        "clstk",
        "closingstock",
    }:
        return "closing_qty"
    if compact in {
        "clval",
        "clvalue",
        "closingval",
        "closingvalue",
    }:
        return "closing_value"
    return None


def _physical_header_fingerprint(column_map: Sequence[Dict[str, Any]]) -> str:
    parts: List[str] = []
    for col in column_map or []:
        if not isinstance(col, dict):
            continue
        try:
            idx = str(int(col.get("col_index")))
        except (TypeError, ValueError):
            idx = ""
        parts.append(f"{idx}:{_compact_printed_header(col.get('header_text'))}")
    return "|".join(parts)


def _same_printed_cell(left: Any, right: Any) -> bool:
    if left in (None, "") and right in (None, ""):
        return True
    try:
        if left in (None, "") or right in (None, ""):
            return False
        return abs(float(left) - float(right)) <= 0.01
    except (TypeError, ValueError):
        return False


def _stamp_physical_header_provenance(
    item: Dict[str, Any],
    column_map: Sequence[Dict[str, Any]],
) -> None:
    """Record the header map that indexed this row's physical cells.

    The closing snapshot is the field values at that moment. A later pass that
    changes closing_qty or closing_value makes the snapshot stale.
    """
    if not isinstance(item, dict):
        return
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return
    row_map: List[Dict[str, Any]] = []
    for col in column_map or []:
        if not isinstance(col, dict):
            continue
        row_map.append(
            {
                "col_index": col.get("col_index"),
                "header_text": col.get("header_text"),
            }
        )
    extra["physical_header_map"] = row_map
    extra["physical_header_provenance"] = {
        "valid": True,
        "map_fingerprint": _physical_header_fingerprint(column_map),
        "closing_qty": item.get("closing_qty"),
        "closing_value": item.get("closing_value"),
    }


def _invalidate_physical_header_provenance(item: Dict[str, Any], reason: str) -> None:
    """Physical cells no longer share indexes with the stamped header map."""
    if not isinstance(item, dict):
        return
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else None
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    prov = extra.get("physical_header_provenance")
    if not isinstance(prov, dict):
        prov = {}
    prov["valid"] = False
    prov["invalid_reason"] = reason
    extra["physical_header_provenance"] = prov


def _row_header_map_for_reslot(
    item: Dict[str, Any],
    column_map: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Row map that indexed physical_cells, or None when that link is stale."""
    if not isinstance(item, dict):
        return None
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    prov = extra.get("physical_header_provenance")
    row_map = extra.get("physical_header_map")
    if not isinstance(prov, dict) or prov.get("valid") is not True:
        return None
    if not isinstance(row_map, list) or not row_map:
        return None
    if not _same_printed_cell(item.get("closing_qty"), prov.get("closing_qty")):
        return None
    if not _same_printed_cell(item.get("closing_value"), prov.get("closing_value")):
        return None
    if column_map is not None and _physical_header_fingerprint(
        column_map
    ) != prov.get("map_fingerprint"):
        return None
    return row_map


def _reslot_printed_clqty_clval_from_headers(
    item: Dict[str, Any],
    column_map: Optional[Sequence[Dict[str, Any]]] = None,
) -> bool:
    """Copy printed Cl Qty / Cl Val cells into closing fields.

    Uses the row's own header map and col_index. Does not read magnitudes,
    does not change sales_qty or sales_value, and does not invent a sales
    quantity. A statement-level map is not applied to a row indexed by a
    different map.
    """
    active_map = _row_header_map_for_reslot(item, column_map)
    if not active_map:
        return False
    roles: Dict[str, int] = {}
    for col in active_map:
        if not isinstance(col, dict):
            continue
        role = _printed_clqty_clval_role(col.get("header_text"))
        if role is None:
            continue
        if role in roles:
            return False
        try:
            roles[role] = int(col.get("col_index"))
        except (TypeError, ValueError):
            return False
    if "closing_qty" not in roles or "closing_value" not in roles:
        return False
    printed_cq = parse_number(
        _physical_cell_at(item, roles["closing_qty"]),
        allow_internal_spaces=True,
    )
    printed_cv = parse_number(
        _physical_cell_at(item, roles["closing_value"]),
        allow_internal_spaces=True,
    )
    if printed_cq is None or printed_cv is None:
        return False
    try:
        current_cq = item.get("closing_qty")
        current_cv = item.get("closing_value")
        cq_f = float(current_cq) if current_cq not in (None, "") else None
        cv_f = float(current_cv) if current_cv not in (None, "") else None
    except (TypeError, ValueError):
        cq_f = cv_f = None
    if (
        cq_f is not None
        and cv_f is not None
        and abs(cq_f - float(printed_cq)) <= 0.01
        and abs(cv_f - float(printed_cv)) <= 0.01
    ):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    extra["clqty_header_reslot_raw"] = {
        "closing_qty": item.get("closing_qty"),
        "closing_value": item.get("closing_value"),
        "sales_qty": item.get("sales_qty"),
        "sales_value": item.get("sales_value"),
    }
    item["closing_qty"] = float(printed_cq)
    item["closing_value"] = float(printed_cv)
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
    try:
        opening = float(item.get("opening_qty") or 0)
        receipts_raw = item.get("receipts_qty")
        if receipts_raw in (None, ""):
            receipts_raw = item.get("purchase_qty") or 0
        receipts = float(receipts_raw or 0)
        from services.stock_row_classifier import record_candidate

        record_candidate(
            item,
            {"sales_qty": opening + receipts - float(printed_cq)},
            "clqty_header_reslot",
            "opening_plus_receipt_minus_printed_closing",
        )
    except Exception:
        logger.exception("CLQTY_HEADER_RESLOT candidate_skipped")
    return True


def _apply_printed_clqty_clval_header_reslot(result: Dict[str, Any]) -> int:
    """Reslot closing cells from each row's own Cl Qty / Cl Val header map.

    The statement-level column map is not applied to rows that were indexed
    by a different table or reread.
    """
    if not isinstance(result, dict):
        return 0
    fixed = 0
    for item in result.get("line_items") or []:
        if isinstance(item, dict) and _reslot_printed_clqty_clval_from_headers(item):
            fixed += 1
    if fixed:
        extra = result.setdefault("totals", {}).setdefault("extra", {})
        if isinstance(extra, dict):
            extra["clqty_header_reslot_count"] = fixed
        logger.info("CLQTY_HEADER_RESLOT repaired=%s", fixed)
    return fixed


def _apply_closing_qty_parked_in_value_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_closing_qty_parked_in_value(item):
            fixed += 1
    if fixed:
        logger.info(
            "VISION_TABLE CLOSING_QTY_PARKED_IN_VALUE_PASS fixed=%s",
            fixed,
        )
    return fixed


def _closing_qty_from_header_enabled() -> bool:
    """Put the Closing header's printed cell back into closing_qty.

    Default ON. Used when that slot holds Issue/Sales money, or is 0 while
    the Closing cell is a different whole qty that matches
    opening + receipt − sales. Never invents a digit.
    """
    return os.getenv(
        "STOCK_VISION_CLOSING_QTY_FROM_HEADER", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _is_closing_qty_header_text(text: str) -> bool:
    """Closing / Clacing / Balance, not Closing Bala or Closing Value."""
    norm = normalize_header(text or "")
    if not norm:
        return False
    if re.search(r"(?i)\bbala\b|\bval(?:ue)?\b|\bamount\b|\bamt\b", norm):
        return False
    compact = re.sub(r"[^a-z]", "", norm)
    if compact in {
        "clacing",
        "closing",
        "close",
        "clos",
        "cls",
        "closin",
        "closi",
        "clsoing",
        "clqty",
        "closingqty",
        "balance",
        "bal",
        "closingbalance",
        "closingbal",
    }:
        return True
    return bool(re.fullmatch(r"(?i)(?:closing|close|cls)\.?", norm.strip()))


def _is_issue_qty_header_text(text: str) -> bool:
    """Issue / Sales qty, not Issue/Sales value."""
    raw = str(text or "")
    norm = normalize_header(raw)
    if not norm or "/" in raw:
        return False
    if re.search(r"(?i)\bval(?:ue)?\b|\bbala\b|\bamount\b", norm):
        return False
    compact = re.sub(r"[^a-z]", "", norm)
    return compact in {"issue", "issueqty", "sale", "sales", "salesqty"}


def _is_total_qty_header_text(text: str) -> bool:
    norm = normalize_header(text or "")
    compact = re.sub(r"[^a-z]", "", norm)
    return compact in {"total", "totalqty", "tot"}


def _physical_cell_at(item: Dict[str, Any], col_index: int) -> Any:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    phys = extra.get("physical_cells") if isinstance(extra, dict) else None
    if not isinstance(phys, dict):
        return None
    if str(col_index) in phys:
        return phys.get(str(col_index))
    return phys.get(col_index)


def _restore_closing_qty_from_header(
    item: Dict[str, Any],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Re-slot closing_qty from the Closing header cell.

    Cell geometry can park Issue/Sales money in closing_qty, or leave closing
    at 0 while the Closing column still holds the printed qty. Copies that
    printed cell only.
    """
    if not _closing_qty_from_header_enabled():
        return False
    if not isinstance(item, dict) or not columns:
        return False
    close_idx = None
    issue_idx = None
    total_idx = None
    close_fallback_idxs: List[int] = []
    for col in columns:
        if not isinstance(col, dict):
            continue
        try:
            idx = int(col.get("col_index"))
        except (TypeError, ValueError):
            continue
        header = str(col.get("header_text") or "")
        if col.get("canonical") == "closing_value":
            continue
        if close_idx is None and _is_closing_qty_header_text(header):
            close_idx = idx
        elif _is_closing_qty_header_text(header):
            close_fallback_idxs.append(idx)
        elif issue_idx is None and _is_issue_qty_header_text(header):
            issue_idx = idx
        elif total_idx is None and _is_total_qty_header_text(header):
            total_idx = idx
    if close_idx is None:
        return False
    printed_close = parse_number(
        _physical_cell_at(item, close_idx), allow_internal_spaces=True
    )
    if printed_close is None or abs(float(printed_close)) <= 0.001:
        for fb_idx in close_fallback_idxs:
            fb = parse_number(
                _physical_cell_at(item, fb_idx), allow_internal_spaces=True
            )
            if fb is None or not _looks_small_qty(fb):
                continue
            if abs(float(fb)) <= 0.001:
                continue
            close_idx = fb_idx
            printed_close = fb
            break
    if printed_close is None or not _looks_small_qty(printed_close):
        if printed_close is not None and abs(float(printed_close)) > 0.001:
            return False
        if printed_close is None:
            return False
    printed_close_f = float(printed_close)
    current = item.get("closing_qty")
    try:
        current_f = float(current) if current not in (None, "") else None
    except (TypeError, ValueError):
        current_f = None
    if current_f is not None and abs(current_f - printed_close_f) <= 0.51:
        return False

    opening = _printed_float(item, "opening_qty") or 0.0
    receipt = _printed_float(item, "purchase_qty")
    if receipt is None:
        receipt = _printed_float(item, "receipts_qty") or 0.0
    sales = _printed_float(item, "sales_qty") or 0.0
    money_in_closing = current_f is not None and _looks_money(current_f)
    blank_closing = current_f is None or abs(current_f) <= 0.001
    identity_ok = abs((opening + receipt - sales) - printed_close_f) <= 0.51

    printed_issue = None
    if issue_idx is not None:
        printed_issue = parse_number(
            _physical_cell_at(item, issue_idx), allow_internal_spaces=True
        )
    printed_total = None
    if total_idx is not None:
        printed_total = parse_number(
            _physical_cell_at(item, total_idx), allow_internal_spaces=True
        )
    sales_is_total = (
        printed_issue is not None
        and printed_total is not None
        and _looks_small_qty(printed_issue)
        and abs(float(sales) - float(printed_total)) <= 0.51
        and abs(float(printed_issue) - float(printed_total)) > 0.51
    )
    if sales_is_total:
        identity_ok = (
            abs((opening + receipt - float(printed_issue)) - printed_close_f) <= 0.51
        )

    if money_in_closing:
        pass
    elif blank_closing and identity_ok and printed_close_f > 0.001:
        pass
    else:
        return False

    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    logger.info(
        "VISION_TABLE CLOSING_QTY_FROM_HEADER product=%s "
        "closing_qty=%s previous=%s sales_from_issue=%s",
        str(item.get("product_name") or "")[:60],
        printed_close_f,
        current_f,
        float(printed_issue) if sales_is_total and printed_issue is not None else None,
    )
    sv_now = item.get("sales_value")
    sv_needs_money = sv_now in (None, "", 0, 0.0)
    if money_in_closing and not sv_needs_money:
        try:
            sv_needs_money = _looks_small_qty(float(sv_now)) and not _looks_money(
                sv_now, raw_text=str(sv_now)
            )
        except (TypeError, ValueError):
            sv_needs_money = False
    if money_in_closing and sv_needs_money and current_f is not None:
        for col in columns:
            if not isinstance(col, dict):
                continue
            header = str(col.get("header_text") or "")
            if not re.search(r"(?i)issue|sale", header):
                continue
            if "/" not in header and "val" not in normalize_header(header):
                continue
            try:
                val_idx = int(col.get("col_index"))
            except (TypeError, ValueError):
                continue
            cell = parse_number(
                _physical_cell_at(item, val_idx), allow_internal_spaces=True
            )
            if cell is not None and abs(float(cell) - float(current_f)) <= 0.02:
                item["sales_value"] = float(current_f)
                fs["sales_value"] = "printed"
                break
        cv_now = item.get("closing_value")
        try:
            cv_f = float(cv_now) if cv_now not in (None, "") else None
        except (TypeError, ValueError):
            cv_f = None
        if (
            cv_f is not None
            and _looks_small_qty(cv_f)
            and abs(cv_f - printed_close_f) <= 0.51
        ):
            for col in columns:
                if not isinstance(col, dict):
                    continue
                header = str(col.get("header_text") or "")
                norm = normalize_header(header)
                if not re.search(r"(?i)clos", norm):
                    continue
                if not re.search(r"(?i)\bbala\b|\bval(?:ue)?\b|\bamount\b", norm):
                    continue
                try:
                    val_idx = int(col.get("col_index"))
                except (TypeError, ValueError):
                    continue
                cell = parse_number(
                    _physical_cell_at(item, val_idx), allow_internal_spaces=True
                )
                if cell is not None and _looks_money(cell, raw_text=str(cell)):
                    item["closing_value"] = float(cell)
                    fs["closing_value"] = "printed"
                    break
    item["closing_qty"] = printed_close_f
    fs["closing_qty"] = "printed"
    if sales_is_total and printed_issue is not None:
        item["sales_qty"] = float(printed_issue)
        fs["sales_qty"] = "printed"
    flags = list(extra.get("flags") or [])
    if "CLOSING_QTY_FROM_HEADER" not in flags:
        flags.append("CLOSING_QTY_FROM_HEADER")
    extra["flags"] = flags
    return True


def _apply_closing_qty_from_header_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
    columns: Sequence[Dict[str, Any]],
) -> int:
    """Last pass: sales value must not remain in closing_qty."""
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _restore_closing_qty_from_header(item, columns):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE CLOSING_QTY_FROM_HEADER_PASS fixed=%s", fixed)
    return fixed


def _issue_from_header_enabled() -> bool:
    """Restore ISSUE qty/value from the ISSUE header cells.

    Default ON. OPENING|VALUE|RECEIVE|VALUE|ISSUE|VALUE|CLOSING|VALUE sheets
    often copy CLOSING into ISSUE (qty or value). Copies printed physical
    cells only — never invents a digit.
    """
    return os.getenv(
        "STOCK_VISION_ISSUE_FROM_HEADER", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _column_indices_for_canonicals(
    columns: Sequence[Dict[str, Any]],
    *canonicals: str,
) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for col in columns or []:
        if not isinstance(col, dict):
            continue
        canon = str(col.get("canonical") or "")
        if canon not in canonicals or canon in out:
            continue
        try:
            out[canon] = int(col.get("col_index"))
        except (TypeError, ValueError):
            continue
    return out


def _restore_issue_fields_from_header(
    item: Dict[str, Any],
    columns: Sequence[Dict[str, Any]],
    *,
    allow_value_gap_synth: bool = True,
) -> bool:
    """Put ISSUE qty/value back from physical cells when CLOSING was copied.

    1) sales_qty == closing_qty and identity fails, but the sales_qty header
       cell holds a different whole digit that balances → restore sales_qty.
    2) sales_value blank/0 while the sales_value header cell holds money →
       restore sales_value. If that cell is a whole qty equal to closing,
       clear sales_value as missing (closing duplicated into ISSUE VALUE).
    """
    if not _issue_from_header_enabled():
        return False
    if not isinstance(item, dict):
        return False
    # columns may be [] on SSA paths — rate-based recovery still applies.
    idxs = _column_indices_for_canonicals(
        columns or [], "sales_qty", "sales_value", "closing_qty"
    )
    sales_idx = idxs.get("sales_qty")
    sales_val_idx = idxs.get("sales_value")

    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    opening = _printed_float(item, "opening_qty")
    if opening is None:
        # Top-level opening may lack field_source on SSA paths.
        try:
            opening = float(item.get("opening_qty"))
        except (TypeError, ValueError):
            opening = None
    if opening is None:
        return False
    receipt = _printed_float(item, "purchase_qty")
    if receipt is None:
        receipt = _printed_float(item, "receipts_qty")
    if receipt is None:
        try:
            receipt = float(
                item.get("receipts_qty")
                if item.get("receipts_qty") is not None
                else (item.get("purchase_qty") or 0)
            )
        except (TypeError, ValueError):
            receipt = 0.0
    sales = _printed_float(item, "sales_qty")
    if sales is None and item.get("sales_qty") not in (None, ""):
        try:
            sales = float(item.get("sales_qty"))
        except (TypeError, ValueError):
            sales = None
    closing = _printed_float(item, "closing_qty")
    if closing is None and item.get("closing_qty") not in (None, ""):
        try:
            closing = float(item.get("closing_qty"))
        except (TypeError, ValueError):
            closing = None
    changed = False

    # --- value first: need sales_value money before rate-implied qty ---
    if sales_val_idx is not None:
        raw_sv_cell = _physical_cell_at(item, sales_val_idx)
        printed_sv = parse_number(raw_sv_cell, allow_internal_spaces=True)
        sv_now = _printed_float(item, "sales_value")
        sv_blank = sv_now is None or abs(sv_now) <= 0.001
        if printed_sv is not None and _looks_money(
            printed_sv, raw_text=str(raw_sv_cell) if raw_sv_cell is not None else None
        ):
            if sv_blank or (
                sv_now is not None
                and _looks_small_qty(sv_now)
                and not _looks_money(sv_now, raw_text=str(sv_now))
            ):
                flags_now = list(extra.get("flags") or [])
                # Cl Value was moved out of Sale Value — do not revive the
                # same printed cell back into sales_value.
                skip_sv_restore = "CLOSING_VALUE_IN_SALES_VALUE" in flags_now
                if not skip_sv_restore:
                    try:
                        cv_now = item.get("closing_value")
                        if (
                            cv_now is not None
                            and abs(float(cv_now) - float(printed_sv)) <= 0.05
                        ):
                            skip_sv_restore = True
                    except (TypeError, ValueError):
                        pass
                if not skip_sv_restore:
                    item["sales_value"] = float(printed_sv)
                    fs["sales_value"] = "printed"
                    changed = True
                    logger.info(
                        "VISION_TABLE ISSUE_VALUE_FROM_HEADER product=%s "
                        "sales_value=%s",
                        str(item.get("product_name") or "")[:60],
                        float(printed_sv),
                    )
        elif (
            printed_sv is not None
            and closing is not None
            and _looks_small_qty(printed_sv)
            and abs(float(printed_sv) - closing) <= 0.51
            and not sv_blank
            and sv_now is not None
            and abs(sv_now - closing) <= 0.51
        ):
            # ISSUE VALUE cell is the closing qty duplicate — drop it.
            item["sales_value"] = None
            fs["sales_value"] = "missing"
            changed = True
            logger.info(
                "VISION_TABLE ISSUE_VALUE_CLOSING_DUP_CLEARED product=%s "
                "cleared=%s",
                str(item.get("product_name") or "")[:60],
                sv_now,
            )

    def _opening_value_amount() -> Optional[float]:
        ov_amt = _printed_float(item, "opening_value")
        if ov_amt is not None:
            return ov_amt
        try:
            raw_ov = extra.get("opening_value")
            if raw_ov is None:
                raw_ov = item.get("opening_value")
            return float(raw_ov) if raw_ov not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def _money_field(field: str) -> Optional[float]:
        amt = _printed_float(item, field)
        if amt is not None:
            return amt
        try:
            raw = item.get(field)
            if raw is None:
                raw = extra.get(field)
            if raw is None and field == "purchase_value":
                raw = extra.get("purchase_value")
            return float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def _rate_implied_sales(
        *,
        require_sales_value: bool,
    ) -> Optional[float]:
        """Whole sales qty from printed money rates; None when evidence is weak."""
        if not _sales_qty_from_value_rate_enabled():
            return None
        if closing is None or opening <= 0.001:
            return None
        ov = _opening_value_amount()
        sv = _money_field("sales_value")
        cv = _money_field("closing_value")
        if ov is None or abs(ov) < 0.01:
            return None
        rate = float(ov) / float(opening)
        if rate <= 0.001:
            return None
        if (
            cv is not None
            and abs(closing) > 0.001
            and abs(cv) >= 0.01
        ):
            close_rate = float(cv) / float(closing)
            if abs(close_rate - rate) / rate > 0.05:
                return None
        implied: Optional[float] = None
        if sv is not None and abs(sv) >= 0.01:
            implied = float(sv) / rate
        elif not require_sales_value and cv is not None and abs(cv) >= 0.01:
            # ISSUE value unread (0); sales money ≈ opening value − closing value
            # when receipts value is also blank/0.
            rv = _money_field("purchase_value")
            if abs(float(rv or 0)) > 0.01:
                return None
            implied = (float(ov) - float(cv)) / rate
        if implied is None:
            return None
        whole = float(round(implied))
        if whole < 0.0 or abs(implied - whole) > 0.51:
            return None
        if abs((opening + receipt - whole) - float(closing)) > 0.51:
            return None
        return whole

    # --- qty: CLOSING duplicated into ISSUE, or ISSUE qty dropped to 0 ---
    if closing is not None:
        sales_n = 0.0 if sales is None else float(sales)
        identity_bad = abs((opening + receipt - sales_n) - closing) > 0.51
        sales_eq_close = (
            sales is not None
            and abs(sales_n - closing) <= 0.51
            and abs(sales_n) > 0.001
        )
        sales_blank = sales is None or abs(sales_n) <= 0.001
        if identity_bad and (sales_eq_close or sales_blank):
            restored_qty: Optional[float] = None
            # 1) Prefer a different whole digit under the ISSUE qty header.
            if sales_idx is not None:
                printed_issue = parse_number(
                    _physical_cell_at(item, sales_idx), allow_internal_spaces=True
                )
                if (
                    printed_issue is not None
                    and _looks_small_qty(printed_issue)
                    and abs(float(printed_issue) - sales_n) > 0.51
                    and abs((opening + receipt - float(printed_issue)) - closing)
                    <= 0.51
                ):
                    restored_qty = float(printed_issue)
            # 2) sales_value ÷ opening rate (ISSUE qty cell copied CLOSING).
            if restored_qty is None:
                restored_qty = _rate_implied_sales(require_sales_value=True)
                if restored_qty is not None and abs(restored_qty - sales_n) <= 0.51:
                    restored_qty = None
                elif restored_qty is not None:
                    logger.info(
                        "VISION_TABLE ISSUE_QTY_FROM_VALUE_RATE product=%s "
                        "sales_qty=%s",
                        str(item.get("product_name") or "")[:60],
                        restored_qty,
                    )
            # 3) ISSUE qty+value both unread (0); recover from ov−cv over rate.
            if restored_qty is None and sales_blank and allow_value_gap_synth:
                restored_qty = _rate_implied_sales(require_sales_value=False)
                if restored_qty is not None and abs(restored_qty) > 0.001:
                    logger.info(
                        "VISION_TABLE ISSUE_QTY_FROM_VALUE_GAP product=%s "
                        "sales_qty=%s",
                        str(item.get("product_name") or "")[:60],
                        restored_qty,
                    )
                else:
                    restored_qty = None
            if restored_qty is not None:
                item["sales_qty"] = float(restored_qty)
                fs["sales_qty"] = "printed"
                sales = float(restored_qty)
                changed = True
                logger.info(
                    "VISION_TABLE ISSUE_QTY_FROM_HEADER product=%s "
                    "sales_qty=%s closing_qty=%s",
                    str(item.get("product_name") or "")[:60],
                    sales,
                    closing,
                )

    # --- sales_value blank while sales_qty + open/close money are printed ---
    # ISSUE VALUE often unread (0) even after qty is correct. Recover the
    # printed money gap opening_value + receipts_value − closing_value when
    # unit rates match and the gap equals rate × sales_qty.
    if allow_value_gap_synth and _sales_value_from_money_gap_enabled() and closing is not None:
        sales_n = 0.0 if sales is None else float(sales)
        # Re-read after possible qty restore above.
        if item.get("sales_qty") not in (None, ""):
            try:
                sales_n = float(item.get("sales_qty"))
            except (TypeError, ValueError):
                pass
        sv_now = _money_field("sales_value")
        sv_blank = sv_now is None or abs(float(sv_now)) <= 0.001
        if sales_n > 0.001 and sv_blank and opening > 0.001 and abs(closing) > 0.001:
            ov = _opening_value_amount()
            cv = _money_field("closing_value")
            rv = _money_field("purchase_value")
            if rv is None:
                rv = _money_field("receipts_value")
            if rv is None:
                try:
                    rv = float(item.get("receipts_value") or 0)
                except (TypeError, ValueError):
                    rv = 0.0
            if ov is not None and cv is not None and abs(ov) >= 0.01 and abs(cv) >= 0.01:
                rate = float(ov) / float(opening)
                close_rate = float(cv) / float(closing)
                if rate > 0.001 and abs(close_rate - rate) / rate <= 0.05:
                    implied_sv = float(ov) + float(rv or 0) - float(cv)
                    expected_sv = rate * sales_n
                    tol = max(1.0, 0.02 * max(abs(implied_sv), abs(expected_sv), 1.0))
                    if implied_sv > 0.01 and abs(implied_sv - expected_sv) <= tol:
                        item["sales_value"] = round(float(implied_sv), 2)
                        fs["sales_value"] = "printed"
                        changed = True
                        logger.info(
                            "VISION_TABLE ISSUE_VALUE_FROM_MONEY_GAP product=%s "
                            "sales_value=%s sales_qty=%s",
                            str(item.get("product_name") or "")[:60],
                            item["sales_value"],
                            sales_n,
                        )

    if not changed:
        return False
    flags = list(extra.get("flags") or [])
    if "ISSUE_FROM_HEADER" not in flags:
        flags.append("ISSUE_FROM_HEADER")
    extra["flags"] = flags
    return True


def _sales_qty_from_value_rate_enabled() -> bool:
    """When ISSUE qty cell is a CLOSING copy, recover qty from sales_value÷rate.

    Default ON. Uses printed opening_value/sales_value only; never invents money.
    Kill switch: STOCK_VISION_SALES_QTY_FROM_VALUE_RATE=false.
    """
    return os.getenv(
        "STOCK_VISION_SALES_QTY_FROM_VALUE_RATE", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sales_value_from_money_gap_enabled() -> bool:
    """Restore blank ISSUE value from opening+receipts−closing money.

    Default ON. Only when sales_qty>0, sales_value blank, and open/close
    unit rates agree. Kill switch: STOCK_VISION_SALES_VALUE_FROM_MONEY_GAP=false.
    """
    return os.getenv(
        "STOCK_VISION_SALES_VALUE_FROM_MONEY_GAP", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sheet_has_sales_markup_over_cost(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> bool:
    """True when >=2 rows bill Sales at a >=3% markup above Opening/Closing cost."""
    markup_hits = 0
    for item in line_items or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        try:
            sq = float(item.get("sales_qty") or 0.0)
            sv = float(item.get("sales_value") or 0.0)
            oq = float(item.get("opening_qty") or 0.0)
            ov = float(item.get("opening_value") if item.get("opening_value") is not None else (extra.get("opening_value") or 0.0))
            cq = float(item.get("closing_qty") or 0.0)
            cv = float(item.get("closing_value") or 0.0)
        except (TypeError, ValueError):
            continue
        if sq <= 0.0 or sv <= 0.01:
            continue
        sale_rate = sv / sq
        cost_rate = (ov / oq) if (oq > 0.0 and ov > 0.01) else ((cv / cq) if (cq > 0.0 and cv > 0.01) else 0.0)
        if cost_rate > 0.01 and sale_rate > cost_rate * 1.03:
            markup_hits += 1
            if markup_hits >= 2:
                return True
    return False


def _apply_issue_from_header_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
    columns: Sequence[Dict[str, Any]],
    *,
    allow_value_gap_synth: bool = True,
) -> int:
    synth_ok = bool(allow_value_gap_synth) and not _sheet_has_sales_markup_over_cost(
        line_items
    )
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _restore_issue_fields_from_header(
            item, columns, allow_value_gap_synth=synth_ok
        ):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE ISSUE_FROM_HEADER_PASS fixed=%s", fixed)
    return fixed


def _purchase_sale_stock_left_shift_enabled() -> bool:
    """Right-shift Closing|Purchase|Sale|Stock when Closing qty slid into Out.

    Default ON. Stock and Sale sheets print qty columns then trailing
    Purchase|Sale|Stock money; Vision often parks Closing qty under Gd.Out
    and slides the money triad one cell left so Stock is empty.
    """
    return os.getenv(
        "STOCK_VISION_PURCHASE_SALE_STOCK_LEFT_SHIFT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _column_index_for_canonical(
    columns: Sequence[Dict[str, Any]], canonical: str
) -> Optional[int]:
    for col in columns or []:
        if not isinstance(col, dict):
            continue
        if col.get("canonical") != canonical:
            continue
        try:
            return int(col.get("col_index"))
        except (TypeError, ValueError):
            continue
    return None


def _columns_have_trailing_purchase_sale_stock(
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """True when resolver promoted trailing Purchase|Sale|Stock to values."""
    found = set()
    for col in columns or []:
        if not isinstance(col, dict):
            continue
        if col.get("reason") != "trailing_purchase_sale_stock_values":
            continue
        canon = col.get("canonical")
        if canon in {"purchase_value", "sales_value", "closing_value"}:
            found.add(canon)
    return found == {"purchase_value", "sales_value", "closing_value"}


def _repair_purchase_sale_stock_left_shift(
    item: Dict[str, Any],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Re-slot Closing qty + Purchase|Sale|Stock after a one-cell left shift.

    Printed: …|Out|Closing(qty)|Purchase(val)|Sale(val)|Stock(val)|…
    Vision often emits Closing qty under Out, Purchase money under Closing,
    Sale under Purchase, Stock under Sale, and leaves Stock empty.
    Copies printed physical cells only when opening+purchase−sales matches
    the Out cell. Never invents a digit.
    """
    if not _purchase_sale_stock_left_shift_enabled():
        return False
    if not isinstance(item, dict) or not columns:
        return False
    if not _columns_have_trailing_purchase_sale_stock(columns):
        return False
    close_idx = _column_index_for_canonical(columns, "closing_qty")
    pv_idx = _column_index_for_canonical(columns, "purchase_value")
    sv_idx = _column_index_for_canonical(columns, "sales_value")
    cv_idx = _column_index_for_canonical(columns, "closing_value")
    if None in (close_idx, pv_idx, sv_idx, cv_idx):
        return False
    if not (close_idx < pv_idx < sv_idx < cv_idx):
        return False
    prev_idx = close_idx - 1
    if prev_idx < 0:
        return False

    prev_raw = _physical_cell_at(item, prev_idx)
    close_raw = _physical_cell_at(item, close_idx)
    pv_raw = _physical_cell_at(item, pv_idx)
    sv_raw = _physical_cell_at(item, sv_idx)
    cv_raw = _physical_cell_at(item, cv_idx)

    prev_qty = parse_number(prev_raw, allow_internal_spaces=True)
    if prev_qty is None or not _looks_small_qty(prev_qty):
        return False
    if abs(float(prev_qty)) <= 0.001:
        return False

    opening = _printed_float(item, "opening_qty")
    if opening is None:
        try:
            opening = float(item.get("opening_qty") or 0)
        except (TypeError, ValueError):
            return False
    receipt = _printed_float(item, "purchase_qty")
    if receipt is None:
        receipt = _printed_float(item, "receipts_qty")
    if receipt is None:
        try:
            receipt = float(
                item.get("receipts_qty")
                if item.get("receipts_qty") not in (None, "")
                else (item.get("purchase_qty") or 0)
            )
        except (TypeError, ValueError):
            receipt = 0.0
    sales = _printed_float(item, "sales_qty")
    if sales is None:
        try:
            sales = float(item.get("sales_qty") or 0)
        except (TypeError, ValueError):
            return False
    if abs((float(opening) + float(receipt) - float(sales)) - float(prev_qty)) > 0.51:
        return False

    close_money = parse_number(close_raw, allow_internal_spaces=True)
    pv_num = parse_number(pv_raw, allow_internal_spaces=True)
    sv_num = parse_number(sv_raw, allow_internal_spaces=True)
    cv_num = parse_number(cv_raw, allow_internal_spaces=True)

    close_is_money = close_money is not None and _looks_money(
        close_money, raw_text=str(close_raw) if close_raw is not None else None
    )
    cv_missing = cv_num is None or abs(float(cv_num)) <= 0.001
    close_blank = close_money is None or abs(float(close_money)) <= 0.001

    # Case A: full triad left-shift — Closing holds purchase money, Stock empty.
    case_a = close_is_money and cv_missing
    # Case B: qty only under Out; Stock already in closing_value cell.
    case_b = (
        not case_a
        and close_blank
        and cv_num is not None
        and _looks_money(
            cv_num, raw_text=str(cv_raw) if cv_raw is not None else None
        )
    )
    if not case_a and not case_b:
        return False

    # Already correct closing qty — do not reshuffle values.
    current_cq = item.get("closing_qty")
    try:
        current_cq_f = float(current_cq) if current_cq not in (None, "") else None
    except (TypeError, ValueError):
        current_cq_f = None
    if (
        case_b
        and current_cq_f is not None
        and abs(current_cq_f - float(prev_qty)) <= 0.51
    ):
        return False

    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    item["closing_qty"] = float(prev_qty)
    fs["closing_qty"] = "printed"

    if case_a:
        # Right-shift printed money: Closing→Purchase, Purchase→Sale, Sale→Stock.
        def _money_or_none(num: Any, raw: Any) -> Optional[float]:
            if num is None:
                return None
            try:
                if abs(float(num)) <= 0.001:
                    return None
            except (TypeError, ValueError):
                return None
            if _looks_money(num, raw_text=str(raw) if raw is not None else None):
                return float(num)
            return None

        purchase_slot_blank = _money_or_none(pv_num, pv_raw) is None
        # Zero purchase qty often leaves the Purchase money column blank, so
        # Closing holds Sale and Sale holds Stock (Purchase slot skipped).
        if purchase_slot_blank and abs(float(receipt)) <= 0.001:
            new_pv = None
            new_sv = _money_or_none(close_money, close_raw)
            new_cv = _money_or_none(sv_num, sv_raw)
        else:
            new_pv = _money_or_none(close_money, close_raw)
            new_sv = _money_or_none(pv_num, pv_raw)
            new_cv = _money_or_none(sv_num, sv_raw)

        if new_pv is None:
            extra["purchase_value"] = None
            fs["purchase_value"] = "missing"
        else:
            extra["purchase_value"] = new_pv
            fs["purchase_value"] = "printed"
        if new_sv is None:
            item["sales_value"] = None
            fs["sales_value"] = "missing"
        else:
            item["sales_value"] = new_sv
            fs["sales_value"] = "printed"
        if new_cv is None:
            item["closing_value"] = None
            fs["closing_value"] = "missing"
        else:
            item["closing_value"] = new_cv
            fs["closing_value"] = "printed"
    # Case B: only restore closing_qty from Out; values already aligned.

    flags = list(extra.get("flags") or [])
    if "PURCHASE_SALE_STOCK_LEFT_SHIFT" not in flags:
        flags.append("PURCHASE_SALE_STOCK_LEFT_SHIFT")
    flags = [f for f in flags if f != "CLOSING_VALUE_PARKED_IN_QTY"]
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PURCHASE_SALE_STOCK_LEFT_SHIFT product=%s "
        "closing_qty=%s purchase_value=%s sales_value=%s closing_value=%s case=%s",
        str(item.get("product_name") or "")[:60],
        item.get("closing_qty"),
        extra.get("purchase_value"),
        item.get("sales_value"),
        item.get("closing_value"),
        "A" if case_a else "B",
    )
    return True


def _apply_purchase_sale_stock_left_shift_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
    columns: Sequence[Dict[str, Any]],
) -> int:
    """Re-slot Purchase|Sale|Stock left-shift across Vision line items."""
    fixed = 0
    cols = list(columns or [])
    for item in line_items or []:
        if not isinstance(item, dict):
            continue
        item_cols = cols
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if not item_cols and isinstance(extra.get("column_map"), list):
            item_cols = extra.get("column_map") or []
        if isinstance(item, dict) and _repair_purchase_sale_stock_left_shift(
            item, item_cols
        ):
            fixed += 1
    if fixed:
        logger.info(
            "VISION_TABLE PURCHASE_SALE_STOCK_LEFT_SHIFT_PASS fixed=%s",
            fixed,
        )
    return fixed


def _closing_qty_parked_in_value_repair_enabled() -> bool:
    """Inverse of money-in-qty: qty parked in closing_value — default ON."""
    return os.getenv(
        "STOCK_VISION_CLOSING_QTY_IN_VALUE_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _row_is_zl_year_month_qty(item: Dict[str, Any]) -> bool:
    """Opening|Primary|Closing with Year|Month|Div. Qty cells are not money."""
    extra = item.get("extra") if isinstance(item, dict) else None
    return isinstance(extra, dict) and bool(extra.get("zl_year_month_qty_only"))


def _repair_closing_money_parked_in_qty(item: Dict[str, Any]) -> bool:
    """Move money parked in closing_qty into closing_value when VALUE cell is empty.

    Printed layout often has Closing Stock QTY | VALUE; Vision reads the money
    into the QTY slot and leaves VALUE null. Re-slot only — never invent qty.
    """
    if _row_is_zl_year_month_qty(item):
        return False
    if not _closing_money_in_qty_repair_enabled():
        return False
    # Qty-only ORIC (OPENING/RECEIPT/ISSUE/CLOSING) has no VALUE column.
    if _vision_headers_qty_only_oric(item):
        return False
    cq = item.get("closing_qty")
    raw = _closing_qty_raw_text(item)
    if not _looks_money(cq, raw_text=raw):
        return False
    # Cl Value often emits printed 0 while money sits in Closing — treat that
    # blank zero as missing so the money can move into closing_value.
    cv_blank_zero = False
    try:
        cv0 = item.get("closing_value")
        cv_blank_zero = cv0 is not None and abs(float(cv0)) < 0.001
    except (TypeError, ValueError):
        cv_blank_zero = False
    if not _closing_value_missing(item) and not cv_blank_zero:
        return False
    # If opening + receipt - sales ≈ closing_qty, the cell is qty — do not park.
    try:
        opening = float(item.get("opening_qty") or 0)
        receipt = float(item.get("receipts_qty") or 0)
        sales = float(item.get("sales_qty") or 0)
        cq_f = float(cq)
        if abs((opening + receipt - sales) - cq_f) <= 0.51:
            return False
    except (TypeError, ValueError):
        pass
    # Defer when shift-repair pattern applies: non-zero sales_value holds qty
    # and non-zero closing_value holds dump (zeros are missing, not dump).
    sv = item.get("sales_value")
    cv = item.get("closing_value")
    try:
        sv_f = float(sv) if sv is not None else None
        cv_f = float(cv) if cv is not None else None
    except (TypeError, ValueError):
        sv_f, cv_f = None, None
    if (
        sv_f is not None
        and cv_f is not None
        and abs(sv_f) > 0.001
        and abs(cv_f) > 0.001
        and _looks_small_qty(sv_f)
        and _looks_small_qty(cv_f)
    ):
        return False

    extra = item.setdefault("extra", {})
    item["closing_value"] = float(cq)
    item["closing_qty"] = None
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["closing_value"] = "printed"
        fs["closing_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "CLOSING_VALUE_PARKED_IN_QTY" not in flags:
        flags.append("CLOSING_VALUE_PARKED_IN_QTY")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE CLOSING_VALUE_PARKED_IN_QTY product=%s "
        "closing_value=%s closing_qty=missing",
        str(item.get("product_name") or "")[:60],
        item.get("closing_value"),
    )
    return True


def _apply_closing_money_parked_in_qty_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    """Re-slot money parked in closing_qty across a list of Vision line items."""
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_closing_money_parked_in_qty(item):
            fixed += 1
    if fixed:
        logger.info(
            "VISION_TABLE CLOSING_VALUE_PARKED_IN_QTY_PASS fixed=%s",
            fixed,
        )
    return fixed


def _pack_qty_realign_enabled() -> bool:
    """Reassign open/issue/close when pack extraction left-shifted qty cells.

    Default ON — only fires when printed numbers already satisfy
    opening - receipts ≈ sales (receipts is really issue, sales is closing).
    Never invents digits.
    """
    return os.getenv(
        "STOCK_VISION_PACK_QTY_REALIGN", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _rate_pack_peel_enabled() -> bool:
    """STOCK_VISION_RATE_PACK_PEEL — default ON.

    Treat pack-like tokens in the RATE cell (30,S CAP / 1PACK / JAR) as pack so
    unlabeled-pack peel restores OPENING qty/value instead of swapping rate↔open.
    """
    return os.getenv("STOCK_VISION_RATE_PACK_PEEL", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _columns_look_like_opening_primary_closing(
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Mrp|Secondaryrate|Opening|Primary|Closing with no sales column."""
    canons = {
        str(c.get("canonical") or "")
        for c in columns
        if isinstance(c, dict)
    }
    if "opening_qty" not in canons or "closing_qty" not in canons:
        return False
    if "purchase_qty" not in canons and "receipts_qty" not in canons:
        return False
    if "sales_qty" in canons or "sales_value" in canons or "closing_value" in canons:
        return False
    has_rate = "rate" in canons
    has_band = any(
        "secondary" in normalize_header(c.get("header_text") or "")
        or "primary" in normalize_header(c.get("header_text") or "")
        for c in columns
        if isinstance(c, dict)
    )
    return has_rate or has_band


def _canon_index(columns: Sequence[Dict[str, Any]], name: str) -> Optional[int]:
    for col in columns:
        if isinstance(col, dict) and col.get("canonical") == name:
            try:
                return int(col.get("col_index"))
            except (TypeError, ValueError):
                return None
    return None


def _whole_qty_token(raw: Any) -> bool:
    return bool(re.fullmatch(r"-?\d+", str(raw or "").strip()))


def _primary_decimal_token(raw: Any) -> bool:
    s = str(raw or "").strip()
    return bool(re.fullmatch(r"-?\d+\.\d+", s) or re.fullmatch(r"-?\d+\s+\d{2}", s))


def _repair_cells_primary_closing_decimal_swap(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Exchange printed Primary and Closing cells when Vision swapped them.

    Only exchanges two printed tokens. A blank closing cell is left blank.
    """
    if not _columns_look_like_opening_primary_closing(columns):
        return cells, column_count
    pq_idx = _canon_index(columns, "purchase_qty")
    if pq_idx is None:
        pq_idx = _canon_index(columns, "receipts_qty")
    cq_idx = _canon_index(columns, "closing_qty")
    if pq_idx is None or cq_idx is None:
        return cells, column_count
    out = list(cells)
    if len(out) < column_count:
        out = out + [None] * (column_count - len(out))
    if pq_idx >= len(out) or cq_idx >= len(out):
        return cells, column_count
    primary_cell = out[pq_idx]
    closing_cell = out[cq_idx]
    if _whole_qty_token(primary_cell) and _primary_decimal_token(closing_cell):
        out[pq_idx], out[cq_idx] = closing_cell, primary_cell
        logger.info(
            "VISION_TABLE PRIMARY_CLOSING_DECIMAL_SWAP primary_was=%r closing_was=%r",
            primary_cell,
            closing_cell,
        )
    return out, column_count


def _rate_opening_glue_enabled() -> bool:
    """STOCK_VISION_RATE_OPENING_GLUE — peel Opening glued onto Secondaryrate/rate.

    Default ON. Phone/portal grids with Mrp|Secondaryrate|Opening_bal_qty often
    merge rate+opening into one cell ("176 51 38", "101.31 0"), shifting Primary
    into the Opening column. Split printed digits only — never invent.
    """
    return os.getenv(
        "STOCK_VISION_RATE_OPENING_GLUE", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _split_rate_opening_glued_token(raw: Any) -> Optional[Tuple[str, str]]:
    """Return (rate_text, opening_text) when rate+opening share one Vision cell."""
    s = str(raw or "").strip()
    if not s:
        return None
    # "101.31 0", "79.02 49", "192.01 13", "154.68 96"
    m = re.fullmatch(r"(-?\d+\.\d+)\s+(\d+)$", s)
    if m:
        return m.group(1), m.group(2)
    # "176 51 38", "168 84 9", "94 55 0" — OCR broke the rate decimal point.
    m = re.fullmatch(r"(-?\d+)\s+(\d{2})\s+(\d+)$", s)
    if m:
        return f"{m.group(1)}.{m.group(2)}", m.group(3)
    return None


def _looks_like_primary_qty_token(raw: Any) -> bool:
    """Primary_qty may print as 0.00 / 28.00 / plain 0 / 28 (Vision drops decimals)."""
    s = str(raw or "").strip()
    if not s:
        return False
    if re.fullmatch(r"-?\d+\.\d+", s):
        return True
    # OCR space for decimal: "28 00"
    if re.fullmatch(r"-?\d+\s+\d{2}", s):
        return True
    # Plain integer Primary (common when Vision drops ".00").
    return bool(re.fullmatch(r"-?\d+", s))


def _looks_like_primary_decimal_token(raw: Any) -> bool:
    """Primary_qty with explicit decimals (0.00 / 28.00 / '0 00') — not plain ints."""
    s = str(raw or "").strip()
    if not s:
        return False
    if re.fullmatch(r"-?\d+\.\d+", s):
        return True
    return bool(re.fullmatch(r"-?\d+\s+\d{2}", s))


def _looks_like_whole_qty_token(raw: Any) -> bool:
    """Whole closing-style qty (30 / 0) — no decimal / space-decimal."""
    s = str(raw or "").strip()
    if not s or s in {"-", "--"}:
        return False
    return bool(re.fullmatch(r"-?\d+", s))


def _qty_token_as_float(raw: Any) -> Optional[float]:
    """Parse a qty/rate fragment for glue comparisons (spaces as decimal OK)."""
    s = str(raw or "").strip()
    if not s or s in {"-", "--"}:
        return None
    m = re.fullmatch(r"(-?\d+)\s+(\d{2})", s)
    if m:
        s = f"{m.group(1)}.{m.group(2)}"
    try:
        return float(s.replace(",", ""))
    except (TypeError, ValueError):
        return None


def _header_looks_like_rate_secondary(header_text: Any) -> bool:
    ht = normalize_header(header_text or "")
    if not ht:
        return False
    return ("rate" in ht) or ("mrp" in ht) or ("secondary" in ht)


def _col_index_for_canonical(
    columns: Sequence[Dict[str, Any]], canonical: str
) -> Optional[int]:
    for c in columns:
        if not isinstance(c, dict) or c.get("canonical") != canonical:
            continue
        try:
            return int(c.get("col_index"))
        except (TypeError, ValueError):
            return None
    return None


def _columns_look_like_zl_opening_primary_closing(
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Mrp|Secondaryrate|Opening_bal_qty|Primary_qty|Closing_bal_qty (no sales)."""
    canons = {
        str(c.get("canonical") or "")
        for c in columns
        if isinstance(c, dict)
    }
    if "opening_qty" not in canons or "closing_qty" not in canons:
        return False
    if "purchase_qty" not in canons and "receipts_qty" not in canons:
        return False
    if "sales_qty" in canons or "sales_value" in canons or "closing_value" in canons:
        return False
    has_rate = "rate" in canons
    has_secondary_hdr = any(
        "secondary" in normalize_header(c.get("header_text") or "")
        or "primary" in normalize_header(c.get("header_text") or "")
        for c in columns
        if isinstance(c, dict)
    )
    return has_rate or has_secondary_hdr


def _repair_cells_rate_opening_glue(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Split Secondaryrate|Opening glue and shift Primary/Closing back one slot."""
    if not _rate_opening_glue_enabled() or column_count < 3:
        return cells, column_count
    oq_idx = None
    for c in columns:
        if not isinstance(c, dict) or c.get("canonical") != "opening_qty":
            continue
        try:
            oq_idx = int(c.get("col_index"))
        except (TypeError, ValueError):
            oq_idx = None
        break
    if oq_idx is None or oq_idx <= 0:
        return cells, column_count
    left_idx = oq_idx - 1
    left_col = next(
        (
            c
            for c in columns
            if isinstance(c, dict) and int(c.get("col_index") or -1) == left_idx
        ),
        None,
    )
    if not isinstance(left_col, dict):
        return cells, column_count
    left_canon = str(left_col.get("canonical") or "ignore")
    if left_canon not in {"rate", "ignore"}:
        return cells, column_count
    if left_canon == "ignore" and not _header_looks_like_rate_secondary(
        left_col.get("header_text")
    ):
        return cells, column_count

    out = list(cells)
    if len(out) < column_count:
        out = out + [None] * (column_count - len(out))
    elif len(out) > column_count:
        out = out[:column_count]
    if left_idx >= len(out) or oq_idx >= len(out):
        return cells, column_count

    split = _split_rate_opening_glued_token(out[left_idx])
    if not split:
        return cells, column_count
    rate_txt, open_txt = split
    open_cell = out[oq_idx]
    open_from_glue = _qty_token_as_float(open_txt)
    open_in_slot = _qty_token_as_float(open_cell)
    pq_idx = _col_index_for_canonical(columns, "purchase_qty")
    if pq_idx is None:
        pq_idx = _col_index_for_canonical(columns, "receipts_qty")
    cq_idx = _col_index_for_canonical(columns, "closing_qty")
    primary_cell = out[pq_idx] if pq_idx is not None and pq_idx < len(out) else None

    # Opening column already holds the glued opening — only clean the rate cell
    # (no left-shift). Avoids duplicating opening into Primary.
    if (
        open_in_slot is not None
        and open_from_glue is not None
        and abs(open_in_slot - open_from_glue) < 0.001
    ):
        out[left_idx] = rate_txt
        logger.info(
            "VISION_TABLE RATE_OPENING_GLUE rate_only=%s opening_kept=%s "
            "col_left=%s oq=%s",
            rate_txt,
            open_txt,
            left_idx,
            oq_idx,
        )
        return out, column_count

    # Glued open + Opening holds Closing + Primary already in Primary slot
    # ("176.51 38", "30", "0 00") — do not classic-shift (that parks Closing
    # under Primary). Place opening from glue; move Opening-slot int → Closing.
    if (
        _looks_like_whole_qty_token(open_cell)
        and _looks_like_primary_decimal_token(primary_cell)
        and cq_idx is not None
        and cq_idx < len(out)
        and open_from_glue is not None
    ):
        out[left_idx] = rate_txt
        out[oq_idx] = open_txt
        out[cq_idx] = open_cell
        logger.info(
            "VISION_TABLE RATE_OPENING_GLUE closing_in_opening "
            "rate=%s opening=%s primary_kept=%r closing=%r col_left=%s oq=%s",
            rate_txt,
            open_txt,
            primary_cell,
            open_cell,
            left_idx,
            oq_idx,
        )
        return out, column_count

    if not _looks_like_primary_qty_token(open_cell):
        # Blank opening slot with glued open still counts as a shift.
        if open_cell is not None and str(open_cell).strip() not in {"", "-", "--"}:
            return cells, column_count

    # Insert opening at oq_idx; shift Primary/Closing right; drop the last slot
    # (duplicate close / Year bleed) within the current width.
    for i in range(column_count - 1, oq_idx, -1):
        out[i] = out[i - 1]
    out[oq_idx] = open_txt
    out[left_idx] = rate_txt
    logger.info(
        "VISION_TABLE RATE_OPENING_GLUE rate=%s opening=%s "
        "shifted_primary=%r col_left=%s oq=%s",
        rate_txt,
        open_txt,
        open_cell,
        left_idx,
        oq_idx,
    )
    return out, column_count


def _repair_cells_primary_closing_decimal_swap(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Swap Primary↔Closing when Closing holds Primary-style decimals (0 00).

    Opening|Primary|Closing grids often print Primary with paisa (0.00 / 28.00)
    and Closing as a whole qty. When Vision swaps those two cells, restore them.
    Also when Closing is 0/blank and Primary holds a whole qty that fits under
    Opening (stolen Closing, Primary was 0.00).
    """
    if not _columns_look_like_zl_opening_primary_closing(columns):
        return cells, column_count
    pq_idx = _col_index_for_canonical(columns, "purchase_qty")
    if pq_idx is None:
        pq_idx = _col_index_for_canonical(columns, "receipts_qty")
    cq_idx = _col_index_for_canonical(columns, "closing_qty")
    oq_idx = _col_index_for_canonical(columns, "opening_qty")
    if pq_idx is None or cq_idx is None:
        return cells, column_count
    out = list(cells)
    if len(out) < column_count:
        out = out + [None] * (column_count - len(out))
    elif len(out) > column_count:
        out = out[:column_count]
    if pq_idx >= len(out) or cq_idx >= len(out):
        return cells, column_count
    primary_cell = out[pq_idx]
    closing_cell = out[cq_idx]
    if _looks_like_whole_qty_token(primary_cell) and _looks_like_primary_decimal_token(
        closing_cell
    ):
        out[pq_idx], out[cq_idx] = closing_cell, primary_cell
        logger.info(
            "VISION_TABLE PRIMARY_CLOSING_DECIMAL_SWAP primary_was=%r closing_was=%r "
            "pq=%s cq=%s",
            primary_cell,
            closing_cell,
            pq_idx,
            cq_idx,
        )
        return out, column_count

    # Primary holds Closing, Closing slot is 0: "38 | 30 | 0" → "38 | 0 | 30".
    open_f = (
        _qty_token_as_float(out[oq_idx])
        if oq_idx is not None and oq_idx < len(out)
        else None
    )
    primary_f = _qty_token_as_float(primary_cell)
    closing_f = _qty_token_as_float(closing_cell)
    closing_blank = closing_cell is None or str(closing_cell).strip() in {
        "",
        "-",
        "--",
        "0",
        "0.0",
        "0.00",
    }
    if (
        _looks_like_whole_qty_token(primary_cell)
        and primary_f is not None
        and primary_f > 0.001
        and closing_blank
        and (closing_f is None or abs(closing_f) < 0.001)
        and open_f is not None
        and open_f + 0.001 >= primary_f
    ):
        out[pq_idx] = "0"
        out[cq_idx] = primary_cell
        logger.info(
            "VISION_TABLE PRIMARY_HOLDS_CLOSING primary_was=%r opening=%s "
            "pq=%s cq=%s",
            primary_cell,
            open_f,
            pq_idx,
            cq_idx,
        )
    return out, column_count


def _zl_opening_primary_closing_rate_value_enabled() -> bool:
    """STOCK_VISION_ZL_OPENING_PRIMARY_CLOSING_RATE_VALUE — default ON.

    No sales column on Opening_bal|Primary|Closing grids. Derive:
    sales_qty = opening + Primary − closing (printed movement only);
    sales_value / closing_value = qty × Secondaryrate when rate is printed.
    """
    return False


def _repair_zl_item_primary_holds_closing(item: Dict[str, Any]) -> bool:
    """When Closing is 0 and Primary holds a whole qty ≤ Opening, restore Closing.

    Vision often parks Closing under Primary and leaves Closing as 0 (integer),
    which then inflates derived sales to opening+Primary. Re-slot printed digits
    only — Primary becomes 0.
    """
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if str(extra.get("layout") or "") not in {"", "zl_opening_primary_closing"}:
        # Still allow when layout not stamped yet.
        headers = extra.get("vision_column_headers") or []
        blob = " ".join(str(h or "") for h in headers).lower()
        if not (
            "primary" in blob
            and ("opening" in blob or "opening_bal" in blob.replace(" ", ""))
            and ("closing" in blob or "closing_bal" in blob.replace(" ", ""))
        ):
            return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    try:
        oq = float(item.get("opening_qty")) if item.get("opening_qty") not in (None, "") else None
        pq = float(item.get("receipts_qty")) if item.get("receipts_qty") not in (None, "") else None
        if pq is None and item.get("purchase_qty") not in (None, ""):
            pq = float(item.get("purchase_qty"))
        cq = float(item.get("closing_qty")) if item.get("closing_qty") not in (None, "") else None
    except (TypeError, ValueError):
        return False
    if oq is None or pq is None:
        return False
    if pq <= 0.001:
        return False
    if cq is not None and abs(cq) > 0.001:
        return False
    if oq + 0.001 < pq:
        return False
    # Primary should look like a whole closing qty, not money.
    if abs(pq - round(pq)) > 0.001:
        return False
    item["receipts_qty"] = 0.0
    if "purchase_qty" in item:
        item["purchase_qty"] = 0.0
    item["closing_qty"] = float(pq)
    fs["purchase_qty"] = "printed"
    fs["closing_qty"] = "printed"
    logger.info(
        "VISION_TABLE ZL_PRIMARY_HOLDS_CLOSING product=%s opening=%s "
        "primary_was=%s closing_now=%s",
        str(item.get("product_name") or "")[:60],
        oq,
        pq,
        item["closing_qty"],
    )
    return True


def _apply_zl_opening_primary_closing_rate_value_pass(
    items: Sequence[Dict[str, Any]],
    column_map: Sequence[Dict[str, Any]],
) -> None:
    """Derive sales + money from printed Opening/Primary/Closing/rate."""
    if not _zl_opening_primary_closing_rate_value_enabled():
        return
    if not _columns_look_like_zl_opening_primary_closing(column_map):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        extra = item.setdefault("extra", {})
        fs = extra.setdefault("field_source", {})
        if not isinstance(fs, dict):
            continue
        extra["layout"] = "zl_opening_primary_closing"
        if _repair_zl_item_primary_holds_closing(item):
            # Closing was restored — drop stale 0 closing_value so rate×qty runs.
            item["closing_value"] = None
            fs["closing_value"] = "missing"
        rate = extra.get("unit_rate")
        if rate is None:
            rate = extra.get("secondary_rate")
        try:
            rate_f = float(rate) if rate not in (None, "") else None
        except (TypeError, ValueError):
            rate_f = None
        if rate_f is not None and rate_f > 0:
            extra["unit_rate"] = rate_f
            extra["secondary_rate"] = rate_f

        def _f(key: str) -> Optional[float]:
            raw = item.get(key)
            if raw is None and key == "receipts_qty":
                raw = item.get("purchase_qty")
            try:
                return float(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                return None

        oq_f = _f("opening_qty")
        pq_f = _f("receipts_qty")
        if pq_f is None:
            pq_f = _f("purchase_qty")
        cq_f = _f("closing_qty")

        # sales = opening + Primary − closing (Primary=0 when absent).
        # Never invent when opening or closing were not read.
        if oq_f is not None and cq_f is not None:
            primary = 0.0 if pq_f is None else pq_f
            sales_q = round(oq_f + primary - cq_f, 6)
            if sales_q < -0.001:
                item["sales_qty"] = None
                item["sales_value"] = None
                fs["sales_qty"] = "missing"
                fs["sales_value"] = "missing"
            else:
                if sales_q < 0:
                    sales_q = 0.0
                item["sales_qty"] = float(sales_q)
                fs["sales_qty"] = "derived"
                if rate_f is not None and rate_f > 0:
                    item["sales_value"] = round(float(sales_q) * rate_f, 2)
                    fs["sales_value"] = "derived"
                else:
                    item["sales_value"] = None
                    fs["sales_value"] = "missing"
                logger.info(
                    "VISION_TABLE ZL_OPENING_PRIMARY_CLOSING_DERIVED_SALES "
                    "product=%s opening=%s primary=%s closing=%s "
                    "sales_qty=%s sales_value=%s",
                    str(item.get("product_name") or "")[:60],
                    oq_f,
                    primary,
                    cq_f,
                    item.get("sales_qty"),
                    item.get("sales_value"),
                )
        else:
            item["sales_qty"] = None
            item["sales_value"] = None
            fs["sales_qty"] = "missing"
            fs["sales_value"] = "missing"

        if (
            rate_f is not None
            and rate_f > 0
            and cq_f is not None
            and abs(cq_f) > 0.001
            and _closing_value_missing(item)
        ):
            item["closing_value"] = round(cq_f * rate_f, 2)
            fs["closing_value"] = "derived"
            logger.info(
                "VISION_TABLE ZL_OPENING_PRIMARY_CLOSING_RATE_VALUE "
                "product=%s closing_qty=%s rate=%s closing_value=%s",
                str(item.get("product_name") or "")[:60],
                cq_f,
                rate_f,
                item["closing_value"],
            )


def _lstsl_close_in_order_enabled() -> bool:
    """STOCK_VISION_LSTSL_CLOSE_IN_ORDER — recover Close when Sales+Close merged."""
    return os.getenv(
        "STOCK_VISION_LSTSL_CLOSE_IN_ORDER", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _vision_headers_look_like_lstsl_open_recd(item: Dict[str, Any]) -> bool:
    """True for Product|Pack|LstSL|Open|Recd|Sales|Close|Order sheets."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)) or not headers:
        return False
    blob = " ".join(str(h or "") for h in headers)
    if not re.search(r"(?i)\bLstSL\b|\bLMS\b", blob):
        return False
    if not re.search(r"(?i)\bOpen(?:ing)?\b", blob):
        return False
    if not re.search(r"(?i)\bRecd\.?\b|\bRec(?:eipt)?s?\b", blob):
        return False
    return bool(re.search(r"(?i)\bSales?\b", blob))


def _repair_lstsl_close_parked_in_order(item: Dict[str, Any]) -> bool:
    """When Vision merges Sales+Close, printed Close often sits in order_qty.

    Re-slot only when opening+receipts-sales equals the printed order cell
    (positive). Blank-Recd rows that PACK_QTY_REALIGN already fixed are skipped
    because closing_qty is already printed.
    """
    if not _lstsl_close_in_order_enabled():
        return False
    if not _vision_headers_look_like_lstsl_open_recd(item):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("closing_qty") == "printed" and item.get("closing_qty") not in (
        None,
        "",
    ):
        try:
            if abs(float(item.get("closing_qty"))) > 0.001:
                return False
        except (TypeError, ValueError):
            return False
    order_raw = extra.get("order_qty")
    if order_raw in (None, ""):
        return False
    try:
        opening = float(item.get("opening_qty") or 0)
        receipts = float(item.get("receipts_qty") or 0)
        sales = float(item.get("sales_qty") or 0)
        order = float(order_raw)
    except (TypeError, ValueError):
        return False
    if order < -0.001:
        return False
    if abs((opening + receipts - sales) - order) > 0.51:
        return False
    # Pend often holds the real Order qty after the Close→Order shift.
    pend = None
    headers = list(extra.get("vision_column_headers") or [])
    physical = extra.get("physical_cells") if isinstance(extra.get("physical_cells"), dict) else {}
    for idx, ht in enumerate(headers):
        if re.search(r"(?i)^\s*Pend", str(ht or "")):
            pend = physical.get(str(idx))
            break
    pend_val = parse_number(pend, allow_internal_spaces=True) if pend not in (None, "") else None
    logger.info(
        "VISION_TABLE LSTSL_CLOSE_IN_ORDER product=%s open=%s rec=%s sale=%s "
        "order_as_close=%s pend_as_order=%s",
        str(item.get("product_name") or "")[:60],
        opening,
        receipts,
        sales,
        order,
        pend_val,
    )
    item["closing_qty"] = order
    fs["closing_qty"] = "printed"
    if pend_val is not None:
        extra["order_qty"] = float(pend_val)
        fs["order_qty"] = "printed"
    else:
        extra["order_qty"] = None
        fs["order_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "LSTSL_CLOSE_IN_ORDER" not in flags:
        flags.append("LSTSL_CLOSE_IN_ORDER")
    extra["flags"] = flags
    return True


def _oric_open_close_realign_enabled() -> bool:
    """STOCK_VISION_ORIC_OPEN_CLOSE_REALIGN — re-slot open=close dash rows after pack peel.

    Default OFF. Qty-only ORIC only — qty+value grids use pack-cell align instead
    so CLOSING digits are not moved out of sales after the fact.
    """
    return os.getenv(
        "STOCK_VISION_ORIC_OPEN_CLOSE_REALIGN", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _oric_qv_pack_cell_align_enabled() -> bool:
    """STOCK_VISION_ORIC_QV_PACK_CELL_ALIGN — pad missing ORIC slots after pack peel.

    Default ON. When Vision emits pack + a short QTY/VALUE grid, insert nulls so
    printed CLOSING stays under closing headers (no sales↔closing shuffle).
    """
    return os.getenv(
        "STOCK_VISION_ORIC_QV_PACK_CELL_ALIGN", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _pcs_unit_oric_null_pad_enabled() -> bool:
    """STOCK_VISION_PCS_ORIC_NULL_PAD — densify UNIT/PCS + null-padded ORIC grids.

    Default ON. Phone screenshots of OPENING STOCK|VALUE…CLOSING VALUE often
    split headers into OPENING|STOCK|VALUE words and pad a null between every
    printed number. Re-slot printed digits only — never invent.
    """
    return os.getenv(
        "STOCK_VISION_PCS_ORIC_NULL_PAD", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _looks_like_unit_header_token(text: Any) -> bool:
    return bool(
        re.fullmatch(
            r"(?i)PCS?|NOS?|UNITS?|TAB|TABS|CAP|CAPS|BOTTLE|STRIP",
            str(text or "").strip(),
        )
    )


def _looks_like_exp_date_token(text: Any) -> bool:
    s = str(text or "").strip()
    if not s or s in {"-", "--", "—"}:
        return False
    return bool(
        re.fullmatch(
            r"\d{1,2}[-/][A-Za-z]{3}(?:[-/]\d{2,4})?"
            r"|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}",
            s,
        )
    )


def _repair_pcs_unit_oric_null_pad(item: Dict[str, Any]) -> bool:
    """Re-slot OPENING…CLOSING qty|value after UNIT/PCS + interleaved null pads."""
    if not _pcs_unit_oric_null_pad_enabled() or not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    physical = extra.get("physical_cells")
    if not isinstance(physical, dict) or len(physical) < 10:
        return False
    try:
        max_idx = max(int(k) for k in physical.keys())
    except (TypeError, ValueError):
        return False
    ordered = [physical.get(str(i)) for i in range(max_idx + 1)]
    if len(ordered) < 10 or not _looks_like_unit_header_token(ordered[1]):
        return False
    body = list(ordered[2:])
    nulls = sum(1 for v in body if v is None or str(v).strip() == "")
    if nulls < 4:
        return False
    filled = [v for v in body if v is not None and str(v).strip() != ""]
    # Need at least open|value|recv|value|issue|value (closing optional).
    if len(filled) < 6:
        return False
    nums: List[float] = []
    exp_token: Optional[str] = None
    for raw in filled:
        if _looks_like_exp_date_token(raw):
            exp_token = str(raw).strip()
            continue
        parsed = parse_number(raw, allow_internal_spaces=True)
        if parsed is None:
            return False
        nums.append(float(parsed))
    # 8 = full oq|ov|rq|rv|iq|iv|cq|cv; 6 = closing band unread (EXP early).
    if len(nums) not in {6, 8}:
        return False
    oq, ov, rq, rv, iq, iv = nums[:6]
    cq = nums[6] if len(nums) == 8 else None
    cv = nums[7] if len(nums) == 8 else None
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs

    def _money_missing(field: str) -> bool:
        if fs.get(field) == "printed":
            try:
                if field == "purchase_value":
                    cur = extra.get("purchase_value")
                else:
                    cur = item.get(field)
                return abs(float(cur or 0)) < 0.01
            except (TypeError, ValueError):
                return True
        return True

    # Only when VALUE columns were lost (null-pad / split-header mapping).
    if not (
        _money_missing("opening_value")
        and _money_missing("sales_value")
        and _money_missing("closing_value")
    ):
        return False

    item["opening_qty"] = oq
    item["opening_value"] = ov
    item["receipts_qty"] = rq
    extra["purchase_value"] = rv
    item["sales_qty"] = iq
    item["sales_value"] = iv
    if cq is not None:
        item["closing_qty"] = cq
    if cv is not None:
        item["closing_value"] = cv
    if not item.get("packing"):
        item["packing"] = str(ordered[1]).strip()
    if exp_token:
        extra["expiry_stock"] = exp_token
    for field in (
        "opening_qty",
        "opening_value",
        "purchase_qty",
        "purchase_value",
        "sales_qty",
        "sales_value",
        "pack",
    ):
        fs[field] = "printed"
    fs["receipts_qty"] = "printed"
    if cq is not None:
        fs["closing_qty"] = "printed"
    if cv is not None:
        fs["closing_value"] = "printed"
    flags = list(extra.get("flags") or [])
    if "PCS_ORIC_NULL_PAD" not in flags:
        flags.append("PCS_ORIC_NULL_PAD")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PCS_ORIC_NULL_PAD product=%s "
        "oq=%s ov=%s rq=%s rv=%s iq=%s iv=%s cq=%s cv=%s",
        str(item.get("product_name") or "")[:60],
        oq,
        ov,
        rq,
        rv,
        iq,
        iv,
        cq,
        cv,
    )
    return True


def _columns_are_oric_qty_value_grid(columns: Sequence[Dict[str, Any]]) -> bool:
    """True when headers resolve to full OPENING…CLOSING × qty+value."""
    canons = {
        str(c.get("canonical") or "")
        for c in columns
        if isinstance(c, dict)
    }
    return {
        "opening_qty",
        "opening_value",
        "purchase_qty",
        "purchase_value",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    }.issubset(canons)


def _cell_numeric_or_zero(text: Any) -> Optional[float]:
    if text is None:
        return None
    s = str(text).strip()
    if s in {"", "-", "—", "–"}:
        return None
    return parse_number(s, allow_internal_spaces=True)


def _is_oric_whole_qty_token(val: Optional[float]) -> bool:
    """Whole qty including negatives (returned stock / open=close rows)."""
    if val is None:
        return False
    return abs(val - round(val)) <= 0.001


def _oric_qv_blank_receipt_qty_align_enabled() -> bool:
    """STOCK_VISION_ORIC_QV_BLANK_RECEIPT_QTY — insert null when RECEIPT QTY omitted.

    Default ON. Printed sheets often leave RECEIPT QTY blank and print only
    RECEIPT VALUE 0.00; Vision then left-shifts ISSUE into purchase_value and
    ISSUE VALUE into sales_qty. Insert a null qty slot only — never rewrite.
    """
    return os.getenv(
        "STOCK_VISION_ORIC_QV_BLANK_RECEIPT_QTY", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _oric_qv_blank_opening_qty_align_enabled() -> bool:
    """Insert null OPENING QTY when Vision dropped it after RATE (default ON).

    RATE|OPENING QTY|VALUE sheets often omit OPENING QTY; Vision then parks
    OPENING VALUE in the qty slot and left-shifts RECEIPT/ISSUE/CLOSING.
    """
    return True


def _align_oric_qv_blank_opening_qty(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Insert null OPENING QTY when the qty slot already holds OPENING VALUE.

    Requires a RATE column immediately before OPENING QTY. Patterns after RATE:
      A) ov, rq, rv, iq, iv, cq, cv [, dump]
         → None, ov, rq, rv, iq, iv, cq, cv  (rest was left-shifted)
      B) ov_in_oq, 0.00, rq, rv, iq, iv, cq, cv
         → None, ov, rq, rv, iq, iv, cq, cv  (VALUE slot zeroed; no shift)
    Never invents digits — only inserts a blank qty slot / moves the printed
    VALUE token into the VALUE column.
    """
    if not _oric_qv_blank_opening_qty_align_enabled():
        return cells, column_count
    if not _columns_are_oric_qty_value_grid(columns):
        return cells, column_count
    rate_i = _canon_col_index(columns, "rate")
    oq_i = _canon_col_index(columns, "opening_qty")
    ov_i = _canon_col_index(columns, "opening_value")
    if rate_i is None or oq_i is None or ov_i is None:
        return cells, column_count
    if rate_i + 1 != oq_i or oq_i + 1 != ov_i:
        return cells, column_count
    width = max(int(column_count or 0), ov_i + 7)
    out = list(cells)
    if len(out) < width:
        out = out + [None] * (width - len(out))
    rate_n = _cell_numeric_or_zero(out[rate_i] if rate_i < len(out) else None)
    oq_raw = out[oq_i] if oq_i < len(out) else None
    oq_n = _cell_numeric_or_zero(oq_raw)
    if rate_n is None or oq_n is None:
        return cells, column_count
    # Rate is unit money; opening slot already holds VALUE money (paisa).
    if not _has_paisa(rate_n) or not _cell_text_looks_value_token(oq_raw):
        return cells, column_count
    if _is_oric_whole_qty_token(oq_n) and not _has_paisa(oq_n):
        return cells, column_count

    ov_raw = out[ov_i] if ov_i < len(out) else None
    ov_n = _cell_numeric_or_zero(ov_raw)
    # Pattern B: VALUE parked in QTY; VALUE slot is blank/0.
    if ov_n is None or abs(ov_n) < 0.001:
        tail = out[ov_i + 1 : ov_i + 8]
        rq_i = _canon_col_index(columns, "purchase_qty")
        rv_i = _canon_col_index(columns, "purchase_value")
        iq_i = _canon_col_index(columns, "sales_qty")
        iv_i = _canon_col_index(columns, "sales_value")
        cq_i = _canon_col_index(columns, "closing_qty")
        cv_i = _canon_col_index(columns, "closing_value")
        # B2: blank RECEIPT omitted; body is ISSUE|CLOSING then a duplicated
        # closing qty (Vision echo). Require cv ≈ cq × rate and trail ≈ cq so
        # a real RECEIPT|ISSUE|CLOSING row is not misread as blank-receipt.
        if (
            len(tail) >= 5
            and rq_i is not None
            and rv_i is not None
            and iq_i is not None
            and iv_i is not None
            and cq_i is not None
            and cv_i is not None
        ):
            iq_b2 = _cell_numeric_or_zero(tail[0])
            iv_b2 = _cell_numeric_or_zero(tail[1])
            cq_b2 = _cell_numeric_or_zero(tail[2])
            cv_b2 = _cell_numeric_or_zero(tail[3])
            trail_b2 = _cell_numeric_or_zero(tail[4])
            if (
                iq_b2 is not None
                and cq_b2 is not None
                and trail_b2 is not None
                and _is_oric_whole_qty_token(iq_b2)
                and _is_oric_whole_qty_token(cq_b2)
                and abs(trail_b2 - cq_b2) <= 0.51
                and iv_b2 is not None
                and cv_b2 is not None
                and (_has_paisa(iv_b2) or abs(iv_b2) >= 1.0)
                and (_has_paisa(cv_b2) or abs(cv_b2) >= 1.0)
                and abs(cq_b2 * rate_n - cv_b2) <= max(0.51, 0.02 * abs(cv_b2))
            ):
                out[oq_i] = None
                out[ov_i] = oq_raw
                # RECEIPT omitted on the sheet — leave slots blank (do not invent).
                out[rq_i] = None
                out[rv_i] = None
                out[iq_i] = tail[0]
                out[iv_i] = tail[1]
                out[cq_i] = tail[2]
                out[cv_i] = tail[3]
                logger.info(
                    "VISION_TABLE ORIC_QV_OPENING_VALUE_IN_QTY_BLANK_RECEIPT "
                    "product=%r rate=%s opening_value=%s issue=%s closing=%s",
                    str(out[0] or "")[:40],
                    rate_n,
                    oq_n,
                    [str(tail[0]), str(tail[1])],
                    [str(tail[2]), str(tail[3])],
                )
                return out, max(width, cv_i + 1)
        # B1: RECEIPT|ISSUE|CLOSING pairs intact after the zeroed VALUE slot.
        if len(tail) >= 6:
            rq_b = _cell_numeric_or_zero(tail[0])
            rv_b = _cell_numeric_or_zero(tail[1])
            iq_b = _cell_numeric_or_zero(tail[2])
            iv_b = _cell_numeric_or_zero(tail[3])
            cq_b = _cell_numeric_or_zero(tail[4])
            cv_b = _cell_numeric_or_zero(tail[5])
            if (
                rq_b is not None
                and iq_b is not None
                and cq_b is not None
                and (_is_oric_whole_qty_token(rq_b) or abs(rq_b) < 0.001)
                and _is_oric_whole_qty_token(iq_b)
                and _is_oric_whole_qty_token(cq_b)
                and rv_b is not None
                and (_has_paisa(rv_b) or abs(rv_b) < 0.001)
                and iv_b is not None
                and (_has_paisa(iv_b) or abs(iv_b) < 0.001)
                and cv_b is not None
                and (_has_paisa(cv_b) or abs(cv_b) < 0.001 or abs(cv_b) >= 1.0)
            ):
                out[oq_i] = None
                out[ov_i] = oq_raw
                logger.info(
                    "VISION_TABLE ORIC_QV_OPENING_VALUE_IN_QTY product=%r "
                    "rate=%s opening_value=%s body=%s",
                    str(out[0] or "")[:40],
                    rate_n,
                    oq_n,
                    [str(v) if v is not None else None for v in tail[:6]],
                )
                return out, width

    # Pattern A: body after the mis-parked opening value: rq,rv,iq,iv,cq,cv [,dump]
    body = out[oq_i + 1 : oq_i + 8]
    filled = [v for v in body if _cell_numeric_or_zero(v) is not None]
    if len(filled) < 6:
        return cells, column_count
    rq = _cell_numeric_or_zero(filled[0])
    rv = _cell_numeric_or_zero(filled[1])
    iq = _cell_numeric_or_zero(filled[2])
    iv = _cell_numeric_or_zero(filled[3])
    cq = _cell_numeric_or_zero(filled[4])
    cv = _cell_numeric_or_zero(filled[5])
    if (
        rq is None
        or iq is None
        or cq is None
        or not (_is_oric_whole_qty_token(rq) or abs(rq) < 0.001)
        or not _is_oric_whole_qty_token(iq)
        or not _is_oric_whole_qty_token(cq)
        or rv is None
        or cv is None
        or not (_has_paisa(rv) or abs(rv) < 0.001)
        or not (_has_paisa(iv) or (iv is not None and abs(iv) < 0.001))
        or not (_has_paisa(cv) or abs(cv) >= 1.0)
    ):
        return cells, column_count
    # Insert blank OPENING QTY; shift VALUE…CLOSING one right.
    shifted = out[:oq_i] + [None] + out[oq_i:]
    if len(shifted) > width:
        shifted = shifted[:width]
    elif len(shifted) < width:
        shifted = shifted + [None] * (width - len(shifted))
    # Preserve trailing dump when it was the last filled token.
    if len(filled) >= 7:
        dump_i = _canon_col_index(columns, "total_qty")
        if dump_i is None:
            dump_i = oq_i + 8
        if dump_i is not None and dump_i < len(shifted) and shifted[dump_i] is None:
            shifted[dump_i] = filled[6]
            width = max(width, dump_i + 1)
    logger.info(
        "VISION_TABLE ORIC_QV_BLANK_OPENING_QTY product=%r rate=%s "
        "opening_value=%s body=%s",
        str(out[0] or "")[:40],
        rate_n,
        oq_n,
        [str(v) if v is not None else None for v in filled[:6]],
    )
    return shifted, width


def _align_oric_qv_total_dup_opening_value(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Drop a duplicated OPENING VALUE ahead of OPENING QTY on TOTAL rows.

    RATE-less TOTAL footers often emit:
      [blank_oq, ov, oq, ov, rq, rv, iq, iv, cq, cv]
    where the first ov is a duplicate of the real opening value. Drop the
    leading blank+duplicate so qty/value pairs land under the right headers.
    Never invents digits — only drops the duplicated printed VALUE token.
    """
    if not _oric_qv_blank_opening_qty_align_enabled():
        return cells, column_count
    if not _columns_are_oric_qty_value_grid(columns):
        return cells, column_count
    oq_i = _canon_col_index(columns, "opening_qty")
    ov_i = _canon_col_index(columns, "opening_value")
    if oq_i is None or ov_i is None or oq_i + 1 != ov_i:
        return cells, column_count
    width = max(int(column_count or 0), ov_i + 8)
    out = list(cells)
    if len(out) < width:
        out = out + [None] * (width - len(out))
    oq_n = _cell_numeric_or_zero(out[oq_i] if oq_i < len(out) else None)
    ov_n = _cell_numeric_or_zero(out[ov_i] if ov_i < len(out) else None)
    # Leading OPENING QTY must be blank/zero; VALUE holds aggregate money.
    if oq_n is not None and abs(oq_n) >= 0.001:
        return cells, column_count
    if ov_n is None or not (_has_paisa(ov_n) or abs(ov_n) >= 100.0):
        return cells, column_count
    # Next two after OV: real oq (whole), duplicate ov.
    if ov_i + 2 >= len(out):
        return cells, column_count
    real_oq_raw = out[ov_i + 1]
    dup_ov_raw = out[ov_i + 2]
    real_oq = _cell_numeric_or_zero(real_oq_raw)
    dup_ov = _cell_numeric_or_zero(dup_ov_raw)
    if (
        real_oq is None
        or dup_ov is None
        or not _is_oric_whole_qty_token(real_oq)
        or abs(real_oq) < 1.0
        or abs(dup_ov - ov_n) > 0.02
    ):
        return cells, column_count
    # Remainder should look like rq,rv,iq,iv,cq,cv (qty/value alternating).
    rest = out[ov_i + 3 : ov_i + 9]
    if len(rest) < 6:
        return cells, column_count
    rq = _cell_numeric_or_zero(rest[0])
    rv = _cell_numeric_or_zero(rest[1])
    iq = _cell_numeric_or_zero(rest[2])
    iv = _cell_numeric_or_zero(rest[3])
    cq = _cell_numeric_or_zero(rest[4])
    cv = _cell_numeric_or_zero(rest[5])
    if (
        rq is None
        or iq is None
        or cq is None
        or not _is_oric_whole_qty_token(rq)
        or not _is_oric_whole_qty_token(iq)
        or not _is_oric_whole_qty_token(cq)
        or rv is None
        or iv is None
        or cv is None
        or not (_has_paisa(rv) or abs(rv) >= 1.0)
        or not (_has_paisa(iv) or abs(iv) >= 1.0)
        or not (_has_paisa(cv) or abs(cv) >= 1.0)
    ):
        return cells, column_count
    new_body = [real_oq_raw, dup_ov_raw] + list(rest[:6])
    # Keep any trailing dump cells beyond cq/cv.
    trailing = out[ov_i + 9 :]
    rebuilt = out[:oq_i] + new_body + trailing
    if len(rebuilt) < width:
        rebuilt = rebuilt + [None] * (width - len(rebuilt))
    elif len(rebuilt) > width:
        rebuilt = rebuilt[:width]
    logger.info(
        "VISION_TABLE ORIC_QV_TOTAL_DUP_OPENING_VALUE oq=%s ov=%s "
        "sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s",
        real_oq,
        dup_ov,
        iq,
        iv,
        cq,
        cv,
    )
    return rebuilt, width


def _cell_text_looks_value_token(text: Any) -> bool:
    """True when the printed token looks like VALUE (decimal / 0.00), not QTY."""
    if text is None:
        return False
    s = str(text).strip().replace(",", "")
    if s in {"", "-", "—", "–"}:
        return False
    return bool(re.fullmatch(r"-?\d+\.\d+", s))


def _align_oric_qv_blank_receipt_qty(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Insert null RECEIPT QTY when Vision collapsed blank qty into VALUE 0.00.

    Pattern (8 body nums, optional DUMP at col 9):
      oq, ov, 0.00(rv), iq, iv, cq, cv [, dump]
    → oq, ov, None, 0.00, iq, iv, cq, cv  and dump stays at col 9.
    Only when opening + 0 − issue ≈ closing. Never invents digits.
    """
    if not _oric_qv_blank_receipt_qty_align_enabled():
        return cells, column_count
    if not _columns_are_oric_qty_value_grid(columns):
        return cells, column_count
    width = max(int(column_count or 0), 9)
    out = list(cells)
    if len(out) < width:
        out = out + [None] * (width - len(out))
    # Already has a receipt-qty-looking slot (whole / dash) before a value token.
    rq_raw = out[3] if len(out) > 3 else None
    if rq_raw is not None and not _cell_text_looks_value_token(rq_raw):
        return cells, column_count
    body = out[1:9]
    filled_idx = [i for i, v in enumerate(body) if _cell_numeric_or_zero(v) is not None]
    # 7 = no dump in body; 8 = dump sitting in closing_value slot or body[7].
    if len(filled_idx) not in {7, 8}:
        return cells, column_count
    filled = [body[i] for i in filled_idx]
    oq = _cell_numeric_or_zero(filled[0])
    ov = _cell_numeric_or_zero(filled[1])
    maybe_rv = filled[2]
    iq = _cell_numeric_or_zero(filled[3])
    iv = _cell_numeric_or_zero(filled[4])
    cq = _cell_numeric_or_zero(filled[5])
    cv = _cell_numeric_or_zero(filled[6])
    if (
        oq is None
        or ov is None
        or iq is None
        or cq is None
        or not _cell_text_looks_value_token(maybe_rv)
        or not _is_oric_whole_qty_token(oq)
        or not _is_oric_whole_qty_token(iq)
        or not _is_oric_whole_qty_token(cq)
        or not (_has_paisa(ov) or abs(ov) < 0.001)
        or not (_has_paisa(iv) or (iv is not None and abs(iv) < 0.001))
        or abs((oq + 0.0 - iq) - cq) > 0.51
    ):
        return cells, column_count
    # Do not fire when receipt qty is already a real whole count.
    if (
        rq_raw is not None
        and _is_oric_whole_qty_token(_cell_numeric_or_zero(rq_raw))
        and not _cell_text_looks_value_token(rq_raw)
    ):
        return cells, column_count
    new_body = [
        filled[0],
        filled[1],
        None,
        maybe_rv,
        filled[3],
        filled[4],
        filled[5],
        filled[6],
    ]
    out[1:9] = new_body
    if len(filled) >= 8:
        # Trailing dump that was sitting past closing_value.
        dump_tok = filled[7]
        if len(out) < 10:
            out = out + [None] * (10 - len(out))
        if out[9] is None:
            out[9] = dump_tok
        width = max(width, 10)
    logger.info(
        "VISION_TABLE ORIC_QV_BLANK_RECEIPT_QTY product=%r body=%s",
        str(out[0] or "")[:40],
        [str(v) if v is not None else None for v in new_body],
    )
    return out, width


def _align_oric_qv_cells_after_pack_peel(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
    *,
    peeled_pack: bool,
) -> Tuple[List[Any], int]:
    """Pad missing RECEIPT/ISSUE slots so CLOSING stays under closing headers.

    After unlabeled pack peel, Vision often emits 6–7 numbers. Left-align then
    parks CLOSING under sales. Insert nulls only — never rewrite printed digits.
    May widen column_count to 9 when fanout headers need CLOSING VALUE.
    """
    if not peeled_pack or not _oric_qv_pack_cell_align_enabled():
        return cells, column_count
    if not _columns_are_oric_qty_value_grid(columns):
        return cells, column_count
    width = max(int(column_count or 0), 9)
    out = list(cells)
    if len(out) < width:
        out = out + [None] * (width - len(out))
    body = out[1:9]
    filled_idx = [i for i, v in enumerate(body) if _cell_numeric_or_zero(v) is not None]
    # 5 = dash OPENING pair + blank ISSUE qty (rq|rv|iv|cq|cv).
    # 6–7 = existing blank ISSUE / blank receipt-VALUE pads.
    if len(filled_idx) not in {5, 6, 7}:
        return cells, column_count
    filled = [body[i] for i in filled_idx]
    new_body: Optional[List[Any]] = None

    lead_open_blank = _cell_numeric_or_zero(body[0]) is None

    if len(filled) == 5:
        # D) Dash OPENING pair + blank ISSUE qty: rq|rv|iv|cq|cv.
        # Common on STOCK & SALES ANALYSIS photos when open is "-" / 0.00
        # omitted and ISSUE qty is "-". Identity: receipt ≈ closing.
        rq = _cell_numeric_or_zero(filled[0])
        rv = _cell_numeric_or_zero(filled[1])
        iv = _cell_numeric_or_zero(filled[2])
        cq = _cell_numeric_or_zero(filled[3])
        cv = _cell_numeric_or_zero(filled[4])
        if (
            lead_open_blank
            and rq is not None
            and cq is not None
            and _is_oric_whole_qty_token(rq)
            and _is_oric_whole_qty_token(cq)
            and abs(rq - cq) <= 0.51
            and rv is not None
            and cv is not None
            and (_has_paisa(rv) or abs(rv) >= 1.0)
            and (_has_paisa(cv) or abs(cv) >= 1.0)
        ):
            new_body = [
                None,
                None,
                filled[0],
                filled[1],
                None,
                filled[2],
                filled[3],
                filled[4],
            ]
    elif len(filled) == 6:
        oq = _cell_numeric_or_zero(filled[0])
        ov = _cell_numeric_or_zero(filled[1])
        a = _cell_numeric_or_zero(filled[2])
        b = _cell_numeric_or_zero(filled[3])
        c = _cell_numeric_or_zero(filled[4])
        d = _cell_numeric_or_zero(filled[5])
        # A) open|mid|close with open≈close (blank ISSUE).
        if (
            oq is not None
            and c is not None
            and abs(oq - c) <= 0.51
            and ov is not None
            and d is not None
            and abs(ov - d) <= 0.51
        ):
            new_body = list(filled[:4]) + [None, None] + list(filled[4:6])
        # B) oq,ov,rq,iq,iv,cq — blank receipt VALUE (ABANA sell-through).
        elif (
            oq is not None
            and a is not None
            and b is not None
            and c is not None
            and d is not None
            and _is_oric_whole_qty_token(b)
            and (_has_paisa(c) or abs(c) >= 1.0)
            and abs((oq + a - b) - d) <= 0.51
            and oq > 0.01
        ):
            new_body = list(filled[:3]) + [None] + list(filled[3:6]) + [None]
        # C) negative open: Vision parked CLOSING under ISSUE and trailed 0
        #    (CLARINA FACE / AMALAKI) — restore close from the duplicate pair.
        elif (
            oq is not None
            and oq < -0.01
            and ov is not None
            and a is not None
            and b is not None
            and c is not None
            and abs(oq - b) <= 0.51
            and abs(ov - c) <= 0.51
            and d is not None
            and abs(d) <= 0.51
        ):
            new_body = [
                filled[0],
                filled[1],
                filled[2],
                None,
                None,
                None,
                filled[3],
                filled[4],
            ]
        # F) Dash OPENING qty only; blank ISSUE qty: ov|rq|rv|iv|cq|cv.
        elif lead_open_blank:
            ov_f = _cell_numeric_or_zero(filled[0])
            rq_f = _cell_numeric_or_zero(filled[1])
            rv_f = _cell_numeric_or_zero(filled[2])
            iv_f = _cell_numeric_or_zero(filled[3])
            cq_f = _cell_numeric_or_zero(filled[4])
            cv_f = _cell_numeric_or_zero(filled[5])
            if (
                ov_f is not None
                and rq_f is not None
                and cq_f is not None
                and _is_oric_whole_qty_token(rq_f)
                and _is_oric_whole_qty_token(cq_f)
                and abs(rq_f - cq_f) <= 0.51
                and rv_f is not None
                and cv_f is not None
                and (_has_paisa(rv_f) or abs(rv_f) >= 1.0)
                and (_has_paisa(cv_f) or abs(cv_f) >= 1.0)
            ):
                new_body = [
                    None,
                    filled[0],
                    filled[1],
                    filled[2],
                    None,
                    filled[3],
                    filled[4],
                    filled[5],
                ]
    elif len(filled) == 7:
        # Blank receipt VALUE: oq,ov,rq,iq,iv,cq,cv — insert null after rq.
        oq = _cell_numeric_or_zero(filled[0])
        rq = _cell_numeric_or_zero(filled[2])
        iq = _cell_numeric_or_zero(filled[3])
        iv = _cell_numeric_or_zero(filled[4])
        cq = _cell_numeric_or_zero(filled[5])
        if (
            oq is not None
            and rq is not None
            and iq is not None
            and cq is not None
            and _is_oric_whole_qty_token(iq)
            and (_has_paisa(iv) or (iv is not None and abs(iv) >= 1.0))
            and abs((oq + rq - iq) - cq) <= 0.51
        ):
            new_body = list(filled[:3]) + [None] + list(filled[3:7])
        # G) Dash OPENING qty + blank RECEIPT value:
        #    ov|rq|iq|iv|cq|cv|dump with rq often 0.00 — pad rq→rv null.
        elif lead_open_blank:
            ov = _cell_numeric_or_zero(filled[0])
            rq = _cell_numeric_or_zero(filled[1])
            iq = _cell_numeric_or_zero(filled[2])
            iv = _cell_numeric_or_zero(filled[3])
            cq = _cell_numeric_or_zero(filled[4])
            cv = _cell_numeric_or_zero(filled[5])
            if (
                ov is not None
                and rq is not None
                and iq is not None
                and cq is not None
                and _is_oric_whole_qty_token(iq)
                and (_has_paisa(iv) or (iv is not None and abs(iv) >= 1.0))
                and abs((0.0 + rq - iq) - cq) <= 0.51
            ):
                new_body = [
                    None,
                    filled[0],
                    filled[1],
                    None,
                    filled[2],
                    filled[3],
                    filled[4],
                    filled[5],
                ]
        # H) Pack peel dropped OPENING qty: ov|rq|rv|iq|iv|cq|cv (first is money).
        # Alternating money/qty after peel — do not require open=0 identity
        # (printed close may include DUMP/free and fail rq-iq≈cq).
        elif oq is not None and _has_paisa(oq):
            rq_h = _cell_numeric_or_zero(filled[1])
            rv_h = _cell_numeric_or_zero(filled[2])
            iq_h = _cell_numeric_or_zero(filled[3])
            iv_h = _cell_numeric_or_zero(filled[4])
            cq_h = _cell_numeric_or_zero(filled[5])
            cv_h = _cell_numeric_or_zero(filled[6])
            if (
                rq_h is not None
                and iq_h is not None
                and cq_h is not None
                and _is_oric_whole_qty_token(rq_h)
                and _is_oric_whole_qty_token(iq_h)
                and _is_oric_whole_qty_token(cq_h)
                and rv_h is not None
                and cv_h is not None
                and (_has_paisa(rv_h) or abs(rv_h) >= 1.0)
                and (_has_paisa(iv_h) or (iv_h is not None and abs(iv_h) >= 1.0))
                and (_has_paisa(cv_h) or abs(cv_h) >= 1.0)
            ):
                new_body = [
                    None,
                    filled[0],
                    filled[1],
                    filled[2],
                    filled[3],
                    filled[4],
                    filled[5],
                    filled[6],
                ]

    if new_body is None or len(new_body) != 8:
        return cells, column_count
    out[1:9] = new_body
    logger.info(
        "VISION_TABLE ORIC_QV_PACK_CELL_ALIGN filled=%s body=%s width=%s",
        len(filled),
        [str(v) if v is not None else None for v in new_body],
        width,
    )
    return out, width


def _repair_oric_open_close_dash_pair(item: Dict[str, Any]) -> bool:
    """Qty-only ORIC: open=close with blank mid, after pack peel left-shifted digits.

    Printed-safe pattern (never invent digits):
      opening printed, receipts missing, sales≈opening, closing missing
      → sales was CLOSING; clear ISSUE.
    """
    if not _oric_open_close_realign_enabled():
        return False
    if not _vision_headers_qty_only_oric(item):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    def _missing(field: str) -> bool:
        if fs.get(field) == "missing":
            return True
        val = item.get(field)
        if val in (None, ""):
            return True
        try:
            return abs(float(val)) < 0.001
        except (TypeError, ValueError):
            return True

    try:
        opening = float(item.get("opening_qty") or 0)
        sales = float(item.get("sales_qty") or 0)
    except (TypeError, ValueError):
        return False

    # Open printed (incl. negative stock), mid blank, sales holds closing.
    if not (
        fs.get("opening_qty") == "printed"
        and abs(opening) >= 0.01
        and _missing("receipts_qty")
        and fs.get("sales_qty") == "printed"
        and abs(opening - sales) <= 0.51
        and _missing("closing_qty")
    ):
        return False

    logger.info(
        "VISION_TABLE ORIC_OPEN_CLOSE_REALIGN kind=sales_is_closing "
        "product=%s open=%s sales_as_close=%s",
        str(item.get("product_name") or "")[:60],
        opening,
        sales,
    )
    item["closing_qty"] = sales
    item["sales_qty"] = None
    item["receipts_qty"] = None
    fs["closing_qty"] = "printed"
    fs["sales_qty"] = "missing"
    fs["purchase_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "ORIC_OPEN_CLOSE_REALIGN" not in flags:
        flags.append("ORIC_OPEN_CLOSE_REALIGN")
    extra["flags"] = flags
    return True


def _repair_pack_shifted_open_issue_close(item: Dict[str, Any]) -> bool:
    """After unlabeled pack extract: receipt holds issue, sales holds closing.

    Pattern (SSA ITEM|PACK|OPEN|ISSUE|CLOSE mapped onto OPEN|RECEIPT|ISSUE|CLOSE):
      opening_qty = printed open
      receipts_qty = printed issue
      sales_qty = printed closing
      closing_qty = missing
    Identity: opening - receipts ≈ sales. Re-slot only; never invent.
    """
    if not _pack_qty_realign_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    # Closing already printed — do not reshuffle.
    if fs.get("closing_qty") == "printed" and item.get("closing_qty") not in (
        None,
        "",
    ):
        try:
            if abs(float(item.get("closing_qty"))) > 0.001:
                return False
        except (TypeError, ValueError):
            return False
    if fs.get("opening_qty") != "printed":
        return False
    # Qty+value grids (Issue/Sales Value printed) are not pack-shifted ORIC.
    # Full sell-through (open=issue, close=0) must not steal issue into closing.
    if fs.get("sales_value") == "printed" and _looks_money(
        item.get("sales_value"),
        raw_text=str(item.get("sales_value") or ""),
    ):
        return False
    # Need the middle+right numbers that were parked in receipt/sales.
    if fs.get("purchase_qty") != "printed" or fs.get("sales_qty") != "printed":
        return False
    try:
        opening = float(item.get("opening_qty") or 0)
        parked_issue = float(item.get("receipts_qty") or 0)
        parked_close = float(item.get("sales_qty") or 0)
    except (TypeError, ValueError):
        return False
    if parked_issue < 0 or parked_close < 0:
        return False
    # All-zero rows satisfy 0-0≈0 but must not mark closing as printed 0.
    if abs(opening) < 0.01 and abs(parked_issue) < 0.01 and abs(parked_close) < 0.01:
        return False
    # Printed closing already balances (including a printed zero on a full
    # sell-through). A zero here is a printed qty, not a missing column.
    if fs.get("closing_qty") == "printed" and item.get("closing_qty") not in (
        None,
        "",
    ):
        try:
            closing_printed = float(item.get("closing_qty"))
        except (TypeError, ValueError):
            closing_printed = None
        if closing_printed is not None and abs(
            (opening + parked_issue - parked_close) - closing_printed
        ) <= 0.51:
            logger.info(
                "VISION_TABLE PACK_QTY_REALIGN_SKIP_BALANCED product=%s "
                "opening=%s receipts=%s sales=%s closing=%s",
                str(item.get("product_name") or "")[:60],
                opening,
                parked_issue,
                parked_close,
                closing_printed,
            )
            return False
    # opening - issue ≈ closing (receipts column was blank on the sheet).
    if abs((opening - parked_issue) - parked_close) > 0.51:
        return False
    # Genuine receipt rows (open + receipt - sales = close) must not match:
    # that would need closing printed. Here closing is missing/empty.
    logger.info(
        "VISION_TABLE PACK_QTY_REALIGN product=%s open=%s "
        "receipt_as_issue=%s sales_as_close=%s -> sales=%s closing=%s",
        str(item.get("product_name") or "")[:60],
        opening,
        parked_issue,
        parked_close,
        parked_issue,
        parked_close,
    )
    item["sales_qty"] = parked_issue
    item["closing_qty"] = parked_close
    item["receipts_qty"] = 0.0
    fs["sales_qty"] = "printed"
    fs["closing_qty"] = "printed"
    fs["purchase_qty"] = "missing"
    extra["receipts_value"] = None
    if "purchase_value" in extra:
        extra["purchase_value"] = None
    flags = list(extra.get("flags") or [])
    if "PACK_QTY_REALIGN" not in flags:
        flags.append("PACK_QTY_REALIGN")
    extra["flags"] = flags
    return True


def _repair_free_in_issue_closing_shift(item: Dict[str, Any]) -> bool:
    """Re-slot when ISSUE qty was mapped to free_in and values shifted left.

    Pattern (continuation page, bogus headers + proposed free_in):
      free_in_qty = ISSUE qty (small int)
      sales_qty   = ISSUE value (money)
      sales_value = CLOSING qty (small int)
      closing_*   = missing
    Identity check: opening + purchase - free_in ≈ sales_value (as closing).
    Closing value is taken from an unused printed money cell — never invented.
    """
    if not _data_header_layout_repair_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("free_in_qty") != "printed":
        return False
    free_in = extra.get("free_in_qty")
    sq = item.get("sales_qty")
    sv = item.get("sales_value")
    cq = item.get("closing_qty")
    if not _looks_small_qty(free_in):
        return False
    if not _looks_money(sq):
        return False
    if not _looks_small_qty(sv):
        return False
    # Closing already printed correctly — do not reshuffle.
    if cq is not None and fs.get("closing_qty") == "printed":
        try:
            if abs(float(cq)) > 0.001:
                return False
        except (TypeError, ValueError):
            return False
    try:
        oq = float(item.get("opening_qty") or 0)
        rq = float(item.get("receipts_qty") or 0)
        fi = float(free_in)
        closing_as_sv = float(sv)
        if abs((oq + rq - fi) - closing_as_sv) > 0.51:
            return False
    except (TypeError, ValueError):
        return False

    # Unused printed money → closing_value (not opening/purchase/issue money).
    closing_value = None
    used_money = set()
    for key in ("opening_value", "purchase_value", "receipts_value"):
        raw = item.get(key)
        if raw is None:
            raw = extra.get(key)
        try:
            if raw is not None:
                used_money.add(round(float(raw), 2))
        except (TypeError, ValueError):
            pass
    try:
        used_money.add(round(float(sq), 2))  # issue value currently in sales_qty
    except (TypeError, ValueError):
        pass
    candidates: List[Any] = []
    phys = extra.get("physical_cells")
    if isinstance(phys, dict):
        for k in sorted(phys.keys(), key=lambda x: int(x) if str(x).isdigit() else 0):
            candidates.append(phys.get(k))
    raw_cells = extra.get("vision_raw_cells")
    if isinstance(raw_cells, (list, tuple)):
        candidates.extend(raw_cells)
    for cell in candidates:
        if cell is None:
            continue
        text = str(cell).strip()
        if not text or not _looks_money(text, raw_text=text):
            continue
        try:
            val = float(text.replace(",", ""))
        except (TypeError, ValueError):
            continue
        if round(val, 2) in used_money:
            continue
        closing_value = val
        break

    item["sales_qty"] = float(free_in)
    item["sales_value"] = float(sq)
    item["closing_qty"] = float(sv)
    if closing_value is not None:
        item["closing_value"] = float(closing_value)
        fs["closing_value"] = "printed"
    else:
        item["closing_value"] = None
        fs["closing_value"] = "missing"
    extra["free_in_qty"] = None
    fs["free_in_qty"] = "missing"
    fs["sales_qty"] = "printed"
    fs["sales_value"] = "printed"
    fs["closing_qty"] = "printed"
    flags = list(extra.get("flags") or [])
    if "FREE_IN_ISSUE_CLOSING_SHIFT" not in flags:
        flags.append("FREE_IN_ISSUE_CLOSING_SHIFT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE FREE_IN_ISSUE_CLOSING_SHIFT product=%s "
        "sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        item.get("sales_qty"),
        item.get("sales_value"),
        item.get("closing_qty"),
        item.get("closing_value"),
    )
    return True


def _pur_free_sale_closing_shift_enabled() -> bool:
    """Blank PUR FREE / SALE FREE dropped → SALE/CLOSING slid left. Default ON."""
    return os.getenv(
        "STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sales_qty_in_free_out_enabled() -> bool:
    """Sales Qty parked under Sales Free while Sales Qty reads 0. Default ON."""
    return os.getenv(
        "STOCK_VISION_SALES_QTY_IN_FREE_OUT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _headers_look_like_opvalue_grid(item: Dict[str, Any]) -> bool:
    """True when Vision headers carry OpValue/ClValue (Group Wise money grid)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)):
        return False
    return any(
        re.search(r"(?i)op\s*value|opvalue|cl\s*value|clvalue", str(h or ""))
        for h in headers
    )


def _headers_look_like_opening_stk_pur_free_grid(item: Dict[str, Any]) -> bool:
    """MR Report / Stock and Sales: OPENING STK|…|PUR FREE|SALE FREE|CLOSING.

    Compact crops often drop FREE labels but keep OPENING VALUE + CLOSING VALUE
    (PUR RATE). Still treat those as this layout family.

    Not Marg ORIC OPENING STOCK|VALUE|RECEIVE|ISSUE|CLOSING — that family has
    no PUR/SALE FREE band; remapping it nulls printed zeros via the compact
    FREE-slot densifier.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)) or not headers:
        return False
    blob = " ".join(str(h or "") for h in headers).lower()
    has_open = bool(
        re.search(r"opening\s*stk|opening\s*stock|opening\s*value|opening\s*qty", blob)
    )
    has_free = bool(
        re.search(r"pur\s*free|purchase\s*free|sale\s*free|sales\s*free", blob)
    )
    has_close = bool(re.search(r"closing\s*stock|closing\s*value|closing\s*qty", blob))
    has_pur_rate = bool(re.search(r"pur\s*rate|purchase\s*rate", blob))
    # RECEIVE/ISSUE (or RECEIPT) qty|value sheets are ORIC / SSA — not FREE grids.
    has_oric_receive_issue = bool(
        re.search(
            r"\breceive(?:\s+(?:qty|quantity|value))?\b|"
            r"\breceipt(?:\s+(?:qty|quantity|value))?\b|"
            r"\bissue(?:\s+(?:qty|quantity|value))?\b",
            blob,
        )
    )
    if has_oric_receive_issue and not has_free:
        return False
    if has_open and has_free and has_close:
        return True
    # Exclude explicit 4-pair Qty|Value sheets (Purchase/Receipt Value + Sales
    # Value without Rate or Free columns) so all-zero rows are not remapped
    # into compact PUR FREE / SALE FREE slots.
    has_4pair_values = bool(
        not has_free
        and not has_pur_rate
        and re.search(r"sales\s*value|sale\s*value", blob)
        and re.search(r"(?:purchase|receipt|receipts)\s*value", blob)
    )
    if has_4pair_values:
        return False
    # Compact / word-split crops: Opening Value + Closing Value without FREE text.
    return bool(has_open and has_close and (has_pur_rate or "opening value" in blob))


def _repair_sales_qty_parked_in_free_out(item: Dict[str, Any]) -> bool:
    """Move Sales Qty out of free_out when Sales Qty is blank/0.

    Group Wise grids sometimes emit Sales Qty as 0 and park the real sales
    count under Sales Free (free_out). Only moves the printed free_out digit
    when opening + purchase − free_out ≈ closing and sales_value looks like
    money. Never invents a quantity.
    """
    if not _sales_qty_in_free_out_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("free_out_qty") != "printed":
        return False
    free_out = extra.get("free_out_qty")
    # Never promote money parked in free_out (OpValue shift residue).
    if _looks_money(free_out):
        return False
    if not _looks_small_qty(free_out):
        return False
    sq = item.get("sales_qty")
    if not (
        sq is None
        or fs.get("sales_qty") == "missing"
        or _qty_is_blank_zero(sq)
    ):
        return False
    sv = item.get("sales_value")
    if not _looks_money(sv):
        return False
    cq = item.get("closing_qty")
    if cq is None or fs.get("closing_qty") == "missing":
        return False
    try:
        oq = float(item.get("opening_qty") or 0)
        rq = float(item.get("receipts_qty") or 0)
        fo = float(free_out)
        close_n = float(cq)
    except (TypeError, ValueError):
        return False
    if abs((oq + rq - fo) - close_n) > 0.51:
        return False
    item["sales_qty"] = fo
    extra["free_out_qty"] = None
    fs["sales_qty"] = "printed"
    fs["free_out_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "SALES_QTY_IN_FREE_OUT" not in flags:
        flags.append("SALES_QTY_IN_FREE_OUT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE SALES_QTY_IN_FREE_OUT product=%s sales_qty=%s "
        "sales_value=%s closing_qty=%s",
        str(item.get("product_name") or "")[:60],
        fo,
        item.get("sales_value"),
        item.get("closing_qty"),
    )
    return True


def _clear_money_duplicate_free_out_enabled() -> bool:
    """Drop free_out when it is a copy of sales_value money. Default ON."""
    return os.getenv(
        "STOCK_VISION_CLEAR_MONEY_FREE_OUT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _repair_clear_money_duplicate_free_out(item: Dict[str, Any]) -> bool:
    """Clear free_out_qty when it holds the same money as sales_value.

    OpValue grids sometimes leave Sales Value under both sales_value and
    free_out after a reread/shift. Never invents — only drops the duplicate.
    """
    if not _clear_money_duplicate_free_out_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    fo = extra.get("free_out_qty")
    sv = item.get("sales_value")
    if not _looks_money(fo):
        return False
    if not _looks_money(sv):
        return False
    try:
        if abs(float(fo) - float(sv)) > 0.05:
            return False
    except (TypeError, ValueError):
        return False
    extra["free_out_qty"] = None
    fs["free_out_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "MONEY_DUPLICATE_FREE_OUT" not in flags:
        flags.append("MONEY_DUPLICATE_FREE_OUT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE MONEY_DUPLICATE_FREE_OUT product=%s cleared_sales_value=%s",
        str(item.get("product_name") or "")[:60],
        sv,
    )
    return True


def _pack_rate_open_sales_in_free_enabled() -> bool:
    """STOCK_VISION_PACK_RATE_OPEN_SALES_IN_FREE — default ON.

    Pack|Rate|Prev*|Opening|Receipt|Sales|Free grids: Vision parks Opening
    under Receipt and Sales under Free when Closing/Sale Value are unread.
    Reassign printed digits only — never invent Closing or Sale Value.
    """
    return os.getenv(
        "STOCK_VISION_PACK_RATE_OPEN_SALES_IN_FREE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _repair_pack_rate_opening_receipt_sales_in_free(item: Dict[str, Any]) -> bool:
    """Opening→Receipt and Sales→Free left-shift on Pack|Rate|…|Free grids.

    Symptom: opening=0, receipts=N, sales=0, free_out=S (small qtys). Moves
    N→opening and S→sales. Leaves Closing/Sale Value as Vision emitted them
    (often missing) — never invents those digits.
    """
    if not _pack_rate_open_sales_in_free_enabled():
        return False
    if not _pack_rate_sale_value_layout_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("free_out_qty") != "printed":
        return False
    headers = extra.get("vision_column_headers") or []
    header_blob = " ".join(str(h or "").lower() for h in headers)
    if headers and "free" not in header_blob:
        return False
    free_out = extra.get("free_out_qty")
    if _looks_money(free_out) or not _looks_small_qty(free_out):
        return False
    try:
        fo = float(free_out)
    except (TypeError, ValueError):
        return False
    if abs(fo) < 0.001:
        return False
    if not (
        item.get("sales_qty") is None
        or fs.get("sales_qty") == "missing"
        or _qty_is_blank_zero(item.get("sales_qty"))
    ):
        return False
    opening_blank = (
        item.get("opening_qty") is None
        or fs.get("opening_qty") == "missing"
        or _qty_is_blank_zero(item.get("opening_qty"))
    )
    receipt = item.get("receipts_qty")
    receipt_ok = (
        fs.get("purchase_qty") == "printed" or fs.get("receipts_qty") == "printed"
    ) and _looks_small_qty(receipt) and not _qty_is_blank_zero(receipt)
    if not (opening_blank and receipt_ok):
        # Sales-only in Free (Opening already correct) — still move Free→Sales
        # when Closing/Sale Value unread so Free does not hold period sales.
        if not opening_blank:
            item["sales_qty"] = fo
            extra["free_out_qty"] = None
            fs["sales_qty"] = "printed"
            fs["free_out_qty"] = "missing"
            flags = list(extra.get("flags") or [])
            if "PACK_RATE_SALES_IN_FREE" not in flags:
                flags.append("PACK_RATE_SALES_IN_FREE")
            extra["flags"] = flags
            logger.info(
                "VISION_TABLE PACK_RATE_SALES_IN_FREE product=%s sales_qty=%s",
                str(item.get("product_name") or "")[:60],
                fo,
            )
            return True
        return False
    try:
        rc = float(receipt)
    except (TypeError, ValueError):
        return False
    item["opening_qty"] = rc
    item["receipts_qty"] = 0.0
    item["sales_qty"] = fo
    extra["free_out_qty"] = None
    fs["opening_qty"] = "printed"
    fs["purchase_qty"] = "printed"
    fs["sales_qty"] = "printed"
    fs["free_out_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "PACK_RATE_OPEN_SALES_IN_FREE" not in flags:
        flags.append("PACK_RATE_OPEN_SALES_IN_FREE")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PACK_RATE_OPEN_SALES_IN_FREE product=%s "
        "opening_qty=%s sales_qty=%s",
        str(item.get("product_name") or "")[:60],
        rc,
        fo,
    )
    return True


def _closing_value_in_sales_value_enabled() -> bool:
    """STOCK_VISION_CLOSING_VALUE_IN_SALES_VALUE — default ON."""
    return os.getenv(
        "STOCK_VISION_CLOSING_VALUE_IN_SALES_VALUE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _repair_closing_value_parked_in_sales_value(
    item: Dict[str, Any],
    next_item: Optional[Dict[str, Any]] = None,
) -> bool:
    """Move Cl Value out of Sale Value when Closing Value was stolen from next.

    Pack|Rate|…|Sale Value|…|Cl Value: Vision puts this row's Cl Value under
    Sale Value and copies the next row's Cl Value into closing_value. Reassigns
    the printed Sale Value digit into closing_value; clears sales_value. Never
    invents Sale Value or Sales qty.
    """
    if not _closing_value_in_sales_value_enabled():
        return False
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    sv = item.get("sales_value")
    cv = item.get("closing_value")
    cq = item.get("closing_qty")
    if not _looks_money(sv):
        return False
    if not _looks_small_qty(cq) or _qty_is_blank_zero(cq):
        return False
    if not _looks_money(cv):
        return False
    try:
        sv_f = float(sv)
        cv_f = float(cv)
    except (TypeError, ValueError):
        return False
    if abs(sv_f - cv_f) <= 0.05:
        return False
    # Next row shares this closing_value → contamination signal.
    stolen = False
    if isinstance(next_item, dict):
        ncv = next_item.get("closing_value")
        try:
            if ncv is not None and abs(float(ncv) - cv_f) <= 0.05:
                stolen = True
        except (TypeError, ValueError):
            stolen = False
    if not stolen:
        return False
    # Current identity must fail (sales digit/value mix is wrong).
    err = _ssa_simple_identity_error(item)
    if err is not None and err <= 0.51:
        return False
    item["closing_value"] = sv_f
    item["sales_value"] = None
    extra["sales_value"] = None
    fs["closing_value"] = "printed"
    fs["sales_value"] = "missing"
    flags = list(extra.get("flags") or [])
    if "CLOSING_VALUE_IN_SALES_VALUE" not in flags:
        flags.append("CLOSING_VALUE_IN_SALES_VALUE")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE CLOSING_VALUE_IN_SALES_VALUE product=%s "
        "closing_value=%s sales_value=missing",
        str(item.get("product_name") or "")[:60],
        sv_f,
    )
    return True


def _neighbor_closing_steal_clear_enabled() -> bool:
    """STOCK_VISION_CLEAR_NEIGHBOR_CLOSING_STEAL — default ON."""
    return os.getenv(
        "STOCK_VISION_CLEAR_NEIGHBOR_CLOSING_STEAL", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _clear_neighbor_stolen_closing_fields(
    items: Sequence[Dict[str, Any]],
) -> int:
    """Clear Closing/Cl Value on row A when they match row B and A fails identity.

    Neighbor contamination on Pack|Rate grids (e.g. RUMALAYA GEL taking
    LINIMENT's Closing 65). Clears the stolen printed assignment to missing —
    never invents the correct Closing.
    """
    if not _neighbor_closing_steal_clear_enabled():
        return 0
    cleared = 0
    for i in range(len(items) - 1):
        a = items[i]
        b = items[i + 1]
        if not isinstance(a, dict) or not isinstance(b, dict):
            continue
        a_err = _ssa_simple_identity_error(a)
        b_err = _ssa_simple_identity_error(b)
        if a_err is None or a_err <= 0.51:
            continue
        if b_err is None or b_err > 0.51:
            continue
        try:
            ca = a.get("closing_qty")
            cb = b.get("closing_qty")
            if ca is None or cb is None:
                continue
            ca_f = float(ca)
            cb_f = float(cb)
        except (TypeError, ValueError):
            continue
        if abs(ca_f) < 0.001 or abs(ca_f - cb_f) > 0.05:
            continue
        extra = a.setdefault("extra", {})
        fs = extra.setdefault("field_source", {})
        if not isinstance(fs, dict):
            continue
        a["closing_qty"] = None
        fs["closing_qty"] = "missing"
        # Shared Cl Value with the neighbor is the same steal.
        try:
            av = a.get("closing_value")
            bv = b.get("closing_value")
            if (
                av is not None
                and bv is not None
                and abs(float(av) - float(bv)) <= 0.05
            ):
                a["closing_value"] = None
                extra["closing_value"] = None
                fs["closing_value"] = "missing"
        except (TypeError, ValueError):
            pass
        flags = list(extra.get("flags") or [])
        if "NEIGHBOR_CLOSING_STEAL_CLEARED" not in flags:
            flags.append("NEIGHBOR_CLOSING_STEAL_CLEARED")
        extra["flags"] = flags
        cleared += 1
        logger.info(
            "VISION_TABLE NEIGHBOR_CLOSING_STEAL_CLEARED product=%s "
            "stolen_closing=%s neighbor=%s",
            str(a.get("product_name") or "")[:60],
            ca_f,
            str(b.get("product_name") or "")[:60],
        )
    return cleared


def _pack_rate_sales_in_receipt_enabled() -> bool:
    """STOCK_VISION_PACK_RATE_SALES_IN_RECEIPT — default ON.

    Blank Receipt + Sales digits parked under Receipt while Sale Value is set.
    """
    return os.getenv(
        "STOCK_VISION_PACK_RATE_SALES_IN_RECEIPT", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _pack_rate_row_sale_return(item: Dict[str, Any]) -> float:
    """Printed sale-return qty from top-level or extra (0 when absent)."""
    if not isinstance(item, dict):
        return 0.0
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    raw = item.get("sales_return_qty")
    if raw is None:
        raw = extra.get("sale_return") if isinstance(extra, dict) else None
    try:
        return float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _pack_rate_expected_closing_variants(item: Dict[str, Any]) -> List[float]:
    """Candidate Op(+Rc)(±SR)−Sales closings, including Sales-parked-in-Receipt."""
    if not isinstance(item, dict):
        return []
    try:
        op = float(item.get("opening_qty") or 0.0)
        rc = float(item.get("receipts_qty") or 0.0)
        sl = float(item.get("sales_qty") or 0.0)
    except (TypeError, ValueError):
        return []
    sret = _pack_rate_row_sale_return(item)
    variants = [op + rc - sl + sret, op + rc - sl]
    # Sales digits under blank Receipt while Sale Value is printed.
    sales_blank = item.get("sales_qty") is None or _qty_is_blank_zero(
        item.get("sales_qty")
    )
    sv = item.get("sales_value")
    try:
        sv_ok = sv is not None and abs(float(sv)) >= 0.005
    except (TypeError, ValueError):
        sv_ok = False
    if (
        sales_blank
        and sv_ok
        and _looks_small_qty(item.get("receipts_qty"))
        and not _qty_is_blank_zero(item.get("receipts_qty"))
    ):
        variants.extend([op - rc + sret, op - rc])
    # Deduplicate while preserving order.
    out: List[float] = []
    for v in variants:
        if not any(abs(v - x) <= 0.001 for x in out):
            out.append(v)
    return out


def _repair_pack_rate_sales_parked_in_receipt(item: Dict[str, Any]) -> bool:
    """Move Receipt→Sales when that assignment is the only identity-consistent read.

    Pack|Rate grids: Vision parks period Sales under Receipt while Sale Value is
    set. Only reassigns when sales_qty is blank/0, receipts looks like a small
    qty, sales_value is printed money, and Op−Receipt≈Closing while
    Op+Receipt≠Closing. Never invents.
    """
    if not _pack_rate_sales_in_receipt_enabled():
        return False
    if not _pack_rate_sale_value_layout_enabled():
        return False
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    headers = extra.get("vision_column_headers") or []
    header_blob = " ".join(str(h or "").lower() for h in headers)
    if headers and "receipt" not in header_blob:
        return False
    if not (
        item.get("sales_qty") is None
        or fs.get("sales_qty") == "missing"
        or _qty_is_blank_zero(item.get("sales_qty"))
    ):
        return False
    receipt = item.get("receipts_qty")
    if not (
        (fs.get("purchase_qty") == "printed" or fs.get("receipts_qty") == "printed")
        and _looks_small_qty(receipt)
        and not _qty_is_blank_zero(receipt)
    ):
        return False
    sv = item.get("sales_value")
    if sv is None or fs.get("sales_value") == "missing":
        return False
    try:
        if abs(float(sv)) < 0.005:
            return False
        rc = float(receipt)
        op = float(item.get("opening_qty") or 0.0)
        cl_raw = item.get("closing_qty")
        if cl_raw is None or _qty_is_blank_zero(cl_raw):
            return False
        cl = float(cl_raw)
    except (TypeError, ValueError):
        return False
    sret = _pack_rate_row_sale_return(item)
    # Require identity to improve when Receipt is read as Sales.
    as_sales_err = abs(op - rc + sret - cl)
    as_receipt_err = abs(op + rc + sret - cl)
    if as_sales_err > 0.51 or as_receipt_err <= 0.51:
        return False
    item["sales_qty"] = rc
    item["receipts_qty"] = 0.0
    fs["sales_qty"] = "printed"
    fs["purchase_qty"] = "printed"
    fs["receipts_qty"] = "printed"
    flags = list(extra.get("flags") or [])
    if "PACK_RATE_SALES_IN_RECEIPT" not in flags:
        flags.append("PACK_RATE_SALES_IN_RECEIPT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PACK_RATE_SALES_IN_RECEIPT product=%s sales_qty=%s",
        str(item.get("product_name") or "")[:60],
        rc,
    )
    return True


def _pack_rate_closing_up_shift_enabled() -> bool:
    """STOCK_VISION_PACK_RATE_CLOSING_UP_SHIFT — default ON."""
    return os.getenv(
        "STOCK_VISION_PACK_RATE_CLOSING_UP_SHIFT", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _pack_rate_closing_already_correct(
    item: Dict[str, Any], closing: Optional[float] = None
) -> bool:
    """True when printed closing matches any Op/Rc/Sales identity variant."""
    variants = _pack_rate_expected_closing_variants(item)
    if not variants:
        return False
    try:
        cl = float(item.get("closing_qty") if closing is None else closing)
    except (TypeError, ValueError):
        return False
    return any(abs(cl - v) <= 0.51 for v in variants)


def _repair_pack_rate_closing_shifted_to_prev(
    items: Sequence[Dict[str, Any]],
) -> int:
    """Move Closing/Cl Value down when it identity-matches the next row.

    Pack|Rate symptom: Closing sits one row above its SKU (blank prev row, or
    prev row whose own identity fails). Cascades displaced wrong closings.
    Never invents digits.
    """
    if not _pack_rate_closing_up_shift_enabled():
        return 0
    if not _pack_rate_sale_value_layout_enabled():
        return 0
    has_opening_or_receipt = any(
        isinstance(it, dict)
        and (
            it.get("opening_qty") is not None
            or it.get("receipts_qty") is not None
            or (
                isinstance((it.get("extra") or {}).get("field_source"), dict)
                and (
                    (
                        it["extra"]["field_source"].get("opening_qty")
                        not in (None, "missing")
                    )
                    or (
                        it["extra"]["field_source"].get("purchase_qty")
                        not in (None, "missing")
                    )
                    or (
                        it["extra"]["field_source"].get("receipts_qty")
                        not in (None, "missing")
                    )
                )
            )
        )
        for it in (items or [])
    )
    if not has_opening_or_receipt:
        return 0
    moved = 0
    n = len(items)
    max_passes = max(2, n + 2)

    def _is_blank_movement(row: Dict[str, Any]) -> bool:
        return all(
            row.get(k) is None or _qty_is_blank_zero(row.get(k))
            for k in ("opening_qty", "receipts_qty", "sales_qty")
        )

    for _pass in range(max_passes):
        progress = 0
        for i in range(n - 1):
            a = items[i]
            if not isinstance(a, dict):
                continue
            try:
                ca = a.get("closing_qty")
                if ca is None or abs(float(ca)) < 0.001:
                    continue
                ca_f = float(ca)
            except (TypeError, ValueError):
                continue
            # Donor: movement-blank OR its closing does not match its own identity.
            a_blank = _is_blank_movement(a)
            a_correct = _pack_rate_closing_already_correct(a, ca_f)
            if not a_blank and a_correct:
                continue
            # Scan a short window so displaced closings can hop past rows that
            # were just corrected in this cascade (Pack|Rate up-shift chains).
            target_j = None
            for j in range(i + 1, min(i + 6, n)):
                b = items[j]
                if not isinstance(b, dict):
                    continue
                if _is_blank_movement(b):
                    continue
                if not any(
                    abs(ca_f - v) <= 0.51
                    for v in _pack_rate_expected_closing_variants(b)
                ):
                    continue
                if _pack_rate_closing_already_correct(b):
                    continue
                intermediates_ok = True
                for k in range(i + 1, j):
                    mid = items[k]
                    if not isinstance(mid, dict):
                        intermediates_ok = False
                        break
                    if _is_blank_movement(mid):
                        continue
                    if not _pack_rate_closing_already_correct(mid):
                        intermediates_ok = False
                        break
                if not intermediates_ok:
                    continue
                target_j = j
                break
            if target_j is None:
                continue
            b = items[target_j]
            a_extra = a.setdefault("extra", {})
            a_fs = a_extra.setdefault("field_source", {})
            b_extra = b.setdefault("extra", {})
            b_fs = b_extra.setdefault("field_source", {})
            if not isinstance(a_fs, dict) or not isinstance(b_fs, dict):
                continue
            try:
                old_bc = b.get("closing_qty")
                old_bc_f = (
                    float(old_bc)
                    if old_bc is not None and not _qty_is_blank_zero(old_bc)
                    else None
                )
            except (TypeError, ValueError):
                old_bc_f = None
            try:
                old_bv = b.get("closing_value")
                old_bv_f = (
                    float(old_bv)
                    if old_bv is not None and abs(float(old_bv)) >= 0.005
                    else None
                )
            except (TypeError, ValueError):
                old_bv_f = None
            try:
                av = a.get("closing_value")
                av_f = (
                    float(av)
                    if av is not None and abs(float(av)) >= 0.005
                    else None
                )
            except (TypeError, ValueError):
                av_f = None
            # Closing qty + Cl Value travel as a pair.
            b["closing_qty"] = ca_f
            b_fs["closing_qty"] = "printed"
            if av_f is not None:
                b["closing_value"] = av_f
                b_fs["closing_value"] = "printed"
                a["closing_value"] = None
                a_fs["closing_value"] = "missing"
                a_extra["closing_value"] = None
            elif old_bc_f is not None:
                # Qty replaced; old Cl Value belongs with the displaced qty.
                b["closing_value"] = None
                b_fs["closing_value"] = "missing"
                b_extra["closing_value"] = None
            # Keep displaced closing on the donor only when no later row already
            # holds that same correct closing (avoids duplicating a neighbor).
            keep_displaced = False
            if old_bc_f is not None and abs(old_bc_f) >= 0.001:
                already_held = False
                for j in range(i + 1, n):
                    other = items[j]
                    if not isinstance(other, dict):
                        continue
                    if not _pack_rate_closing_already_correct(other):
                        continue
                    try:
                        oc = other.get("closing_qty")
                        if oc is not None and abs(float(oc) - old_bc_f) <= 0.51:
                            already_held = True
                            break
                    except (TypeError, ValueError):
                        continue
                if not already_held:
                    keep_displaced = True
            if keep_displaced:
                a["closing_qty"] = old_bc_f
                a_fs["closing_qty"] = "printed"
                if old_bv_f is not None:
                    a["closing_value"] = old_bv_f
                    a_fs["closing_value"] = "printed"
            else:
                a["closing_qty"] = None
                a_fs["closing_qty"] = "missing"
            for it, flag in (
                (a, "PACK_RATE_CLOSING_UP_SHIFT_SRC"),
                (b, "PACK_RATE_CLOSING_UP_SHIFT_DST"),
            ):
                ex = it.setdefault("extra", {})
                flags = list(ex.get("flags") or [])
                if flag not in flags:
                    flags.append(flag)
                ex["flags"] = flags
            progress += 1
            moved += 1
            logger.info(
                "VISION_TABLE PACK_RATE_CLOSING_UP_SHIFT from=%s to=%s closing=%s",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
                ca_f,
            )
        # Inverse: blank next row holds this row's Closing (down-shift).
        for i in range(n - 1):
            a = items[i]
            b = items[i + 1]
            if not isinstance(a, dict) or not isinstance(b, dict):
                continue
            if not _is_blank_movement(b):
                continue
            try:
                cb = b.get("closing_qty")
                if cb is None or abs(float(cb)) < 0.001:
                    continue
                cb_f = float(cb)
            except (TypeError, ValueError):
                continue
            if _is_blank_movement(a):
                continue
            if not any(
                abs(cb_f - v) <= 0.51
                for v in _pack_rate_expected_closing_variants(a)
            ):
                continue
            if _pack_rate_closing_already_correct(a):
                continue
            a_extra = a.setdefault("extra", {})
            a_fs = a_extra.setdefault("field_source", {})
            b_extra = b.setdefault("extra", {})
            b_fs = b_extra.setdefault("field_source", {})
            if not isinstance(a_fs, dict) or not isinstance(b_fs, dict):
                continue
            try:
                old_ac = a.get("closing_qty")
                old_ac_f = (
                    float(old_ac)
                    if old_ac is not None and not _qty_is_blank_zero(old_ac)
                    else None
                )
            except (TypeError, ValueError):
                old_ac_f = None
            try:
                old_av = a.get("closing_value")
                old_av_f = (
                    float(old_av)
                    if old_av is not None and abs(float(old_av)) >= 0.005
                    else None
                )
            except (TypeError, ValueError):
                old_av_f = None
            a["closing_qty"] = cb_f
            a_fs["closing_qty"] = "printed"
            try:
                bv = b.get("closing_value")
                if bv is not None and abs(float(bv)) >= 0.005:
                    a["closing_value"] = float(bv)
                    a_fs["closing_value"] = "printed"
                    b["closing_value"] = None
                    b_fs["closing_value"] = "missing"
                    b_extra["closing_value"] = None
                elif old_ac_f is not None:
                    a["closing_value"] = None
                    a_fs["closing_value"] = "missing"
                    a_extra["closing_value"] = None
            except (TypeError, ValueError):
                pass
            # Drop displaced qty when a later correct row already holds it.
            keep = False
            if old_ac_f is not None and abs(old_ac_f) >= 0.001:
                already_held = False
                for j in range(i + 1, n):
                    other = items[j]
                    if not isinstance(other, dict):
                        continue
                    if other is b:
                        continue
                    if not _pack_rate_closing_already_correct(other):
                        continue
                    try:
                        oc = other.get("closing_qty")
                        if oc is not None and abs(float(oc) - old_ac_f) <= 0.51:
                            already_held = True
                            break
                    except (TypeError, ValueError):
                        continue
                keep = not already_held
            if keep:
                b["closing_qty"] = old_ac_f
                b_fs["closing_qty"] = "printed"
                if old_av_f is not None:
                    b["closing_value"] = old_av_f
                    b_fs["closing_value"] = "printed"
            else:
                b["closing_qty"] = None
                b_fs["closing_qty"] = "missing"
            for it, flag in (
                (b, "PACK_RATE_CLOSING_UP_SHIFT_SRC"),
                (a, "PACK_RATE_CLOSING_UP_SHIFT_DST"),
            ):
                ex = it.setdefault("extra", {})
                flags = list(ex.get("flags") or [])
                if flag not in flags:
                    flags.append(flag)
                ex["flags"] = flags
            progress += 1
            moved += 1
            logger.info(
                "VISION_TABLE PACK_RATE_CLOSING_DOWN_SHIFT from=%s to=%s closing=%s",
                str(b.get("product_name") or "")[:40],
                str(a.get("product_name") or "")[:40],
                cb_f,
            )
        if progress == 0:
            break
    # Orphan Closing on blank-movement rows that match no nearby identity —
    # clear to missing (never invent the true Closing).
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        if not _is_blank_movement(item):
            continue
        try:
            cl = item.get("closing_qty")
            if cl is None or abs(float(cl)) < 0.001:
                continue
            cl_f = float(cl)
        except (TypeError, ValueError):
            continue
        matched = False
        for j in range(max(0, i - 3), min(n, i + 4)):
            if j == i:
                continue
            other = items[j]
            if not isinstance(other, dict) or _is_blank_movement(other):
                continue
            if any(
                abs(cl_f - v) <= 0.51
                for v in _pack_rate_expected_closing_variants(other)
            ):
                matched = True
                break
        if matched:
            continue
        extra = item.setdefault("extra", {})
        fs = extra.setdefault("field_source", {})
        if not isinstance(fs, dict):
            continue
        item["closing_qty"] = None
        fs["closing_qty"] = "missing"
        try:
            if item.get("closing_value") is not None:
                item["closing_value"] = None
                extra["closing_value"] = None
                fs["closing_value"] = "missing"
        except (TypeError, ValueError):
            pass
        flags = list(extra.get("flags") or [])
        if "PACK_RATE_ORPHAN_CLOSING_CLEARED" not in flags:
            flags.append("PACK_RATE_ORPHAN_CLOSING_CLEARED")
        extra["flags"] = flags
        moved += 1
        logger.info(
            "VISION_TABLE PACK_RATE_ORPHAN_CLOSING_CLEARED product=%s closing=%s",
            str(item.get("product_name") or "")[:40],
            cl_f,
        )
    return moved


def _repair_pack_rate_spurious_sale_return(item: Dict[str, Any]) -> bool:
    """Clear sale_return when Closing already balances without it.

    Pack|Rate Free/Sales-RTN OCR often parks a small Free digit under
    sale_return. When Op+Rc−Sales≈Closing but Op+Rc+SR−Sales does not,
    drop the SR slot to missing — never invents Closing.
    """
    if not _pack_rate_sale_value_layout_enabled():
        return False
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    sret = _pack_rate_row_sale_return(item)
    if abs(sret) < 0.001:
        return False
    try:
        op = float(item.get("opening_qty") or 0.0)
        rc = float(item.get("receipts_qty") or 0.0)
        sl = float(item.get("sales_qty") or 0.0)
        cl = item.get("closing_qty")
        if cl is None:
            return False
        cl_f = float(cl)
    except (TypeError, ValueError):
        return False
    without = abs(op + rc - sl - cl_f)
    with_sr = abs(op + rc + sret - sl - cl_f)
    if without > 0.51 or with_sr <= 0.51:
        return False
    item["sales_return_qty"] = None
    if "sale_return" in extra:
        extra["sale_return"] = None
    fs["sales_return_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "PACK_RATE_SPURIOUS_SALE_RETURN_CLEARED" not in flags:
        flags.append("PACK_RATE_SPURIOUS_SALE_RETURN_CLEARED")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PACK_RATE_SPURIOUS_SALE_RETURN_CLEARED product=%s "
        "cleared_sr=%s closing=%s",
        str(item.get("product_name") or "")[:60],
        sret,
        cl_f,
    )
    return True


_DECIMAL_ZERO_RE = re.compile(r"^0\.0+$")


def _normalize_all_zero_decimal_qty_value_pairs(
    cells: List[Optional[str]],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Shift decimal '0.00' from qty to blank value column on all-zero rows.

    When Vision collapses leading '-' qty dashes on idle rows (`- 0.00` per pair),
    '0.00' lands in qty while value stays None. Restoring ('-', '0.00') keeps
    all-zero rows balanced with closing_value=0.0 instead of missing.
    """
    canon_to_idx: Dict[str, int] = {}
    for col in columns:
        if not isinstance(col, dict):
            continue
        canon = str(col.get("canonical") or "")
        if canon and canon != "ignore" and canon not in canon_to_idx:
            try:
                canon_to_idx[canon] = int(col["col_index"])
            except (KeyError, TypeError, ValueError):
                continue
    pair_names = (
        ("opening_qty", "opening_value"),
        ("purchase_qty", "purchase_value"),
        ("sales_qty", "sales_value"),
        ("closing_qty", "closing_value"),
    )
    pairs = [
        (canon_to_idx[q_name], canon_to_idx[v_name])
        for q_name, v_name in pair_names
        if q_name in canon_to_idx and v_name in canon_to_idx
    ]
    if len(pairs) < 3:
        return False
    shifted_pairs: List[Tuple[int, int, str]] = []
    for q_idx, v_idx in pairs:
        if max(q_idx, v_idx) >= len(cells):
            return False
        q_raw = "" if cells[q_idx] is None else str(cells[q_idx]).strip()
        v_raw = "" if cells[v_idx] is None else str(cells[v_idx]).strip()
        for tok in (q_raw, v_raw):
            if tok and tok not in {"-", "—", "–"}:
                num = parse_number(tok)
                if num is None or abs(float(num)) > 0.001:
                    return False
        if _DECIMAL_ZERO_RE.fullmatch(q_raw) and v_raw in {"", "-", "—", "–"}:
            shifted_pairs.append((q_idx, v_idx, q_raw))
    if len(shifted_pairs) < 3:
        return False
    for q_idx, v_idx, orig_zero in shifted_pairs:
        cells[q_idx] = "-"
        cells[v_idx] = orig_zero
    return True


def _repair_opening_stk_item_from_physical_cells(item: Dict[str, Any]) -> bool:
    """Re-slot MR Report fields from physical_cells by col_index (blanks kept).

    Downstream SSA remap used to left-compact blank PUR FREE / SALE FREE cells
    and rewrite Opening/Sale/Closing. When physical_cells still hold the printed
    grid, re-assign via header canons without skipping empty slots. Never invents.
    """
    if not _headers_look_like_opening_stk_pur_free_grid(item):
        return False
    extra = item.setdefault("extra", {})
    phys = extra.get("physical_cells")
    headers = extra.get("vision_column_headers") or []
    if not isinstance(phys, dict) or not isinstance(headers, (list, tuple)) or not headers:
        return False

    def _cur(key: str, *, extra_key: Optional[str] = None) -> float:
        raw = item.get(key)
        if raw in (None, "") and extra_key:
            raw = extra.get(extra_key)
        try:
            return float(raw or 0)
        except (TypeError, ValueError):
            return 0.0

    fi_now = _cur("free_in_qty", extra_key="free_in_qty")
    fo_now = _cur("free_out_qty", extra_key="free_out_qty")
    money_in_free = _looks_money(extra.get("free_in_qty")) or _looks_money(
        extra.get("free_out_qty")
    )
    fs0 = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    try:
        oq_n = float(item.get("opening_qty") or 0)
        rq_n = float(item.get("receipts_qty") or item.get("purchase_qty") or 0)
        sq_n = float(item.get("sales_qty") or 0)
        cq_raw = item.get("closing_qty")
        cq_n = float(cq_raw) if cq_raw not in (None, "") else None
    except (TypeError, ValueError):
        cq_n = None
    # open=sales and close=0/derived looks "balanced" but is the idle-row bug.
    false_idle = (
        abs(oq_n) > 0.001
        and abs(sq_n - oq_n) <= 0.51
        and abs(rq_n) <= 0.001
        and (cq_n is None or abs(cq_n) <= 0.001 or fs0.get("closing_qty") == "derived")
    )
    zero_balanced = (
        cq_n is not None
        and abs(cq_n) <= 0.001
        and abs(oq_n) <= 0.001
        and abs(rq_n) <= 0.001
        and abs(fi_now) <= 0.001
        and abs(sq_n) <= 0.001
        and abs(fo_now) <= 0.001
    )
    balanced = (
        zero_balanced
        or (
            cq_n is not None
            and abs(cq_n) > 0.001
            and abs((oq_n + rq_n + fi_now - sq_n - fo_now) - cq_n) <= 0.51
            and not false_idle
        )
    )
    if balanced and not money_in_free:
        return False

    try:
        width = max(len(headers), max((int(k) for k in phys.keys()), default=-1) + 1)
    except (TypeError, ValueError):
        return False
    if width < 8:
        return False
    cells: List[Optional[str]] = [None] * width
    for k, v in phys.items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < width:
            cells[idx] = None if v is None else str(v)
    from services.stock_header_resolver import assign_cells, resolve_columns

    header_cells = [
        {
            "text": str(headers[i]) if i < len(headers) else "",
            "x_center": None,
            "col_index": i,
            "subheader_text": None,
        }
        for i in range(width)
    ]
    resolved = resolve_columns(header_cells)
    columns = list(resolved.get("columns") or [])
    if not columns:
        return False
    tokens = [{"col_index": i, "text": cells[i]} for i in range(width)]
    assigned = assign_cells(tokens, columns)
    fields = dict(assigned.get("fields") or {})
    if not fields:
        return False

    def _pf(key: str) -> Optional[float]:
        raw = fields.get(key)
        if raw in (None, ""):
            return None
        return parse_number(raw)

    new_oq = _pf("opening_qty")
    new_ov = _pf("opening_value")
    new_pq = _pf("purchase_qty")
    new_pv = _pf("purchase_value")
    new_fi = _pf("free_in_qty")
    new_sq = _pf("sales_qty")
    new_sv = _pf("sales_value")
    new_fo = _pf("free_out_qty")
    new_cq = _pf("closing_qty")
    new_cv = _pf("closing_value")

    # Compact 10-cell crop: only the qty|value band (no SNO/ITEM/PACK).
    # Prefer densified physical order over left-compact token walks.
    phys_width = len([k for k in phys.keys()])
    use_compact_band = width <= 11 or phys_width in {10, 11}
    if not use_compact_band and width >= 18:
        # Word-split / spacer-inflated rows: still try rightmost 10 qty|value slots.
        use_compact_band = True
    if use_compact_band:
        compact = _opening_stk_values_from_compact_cells(cells)
        if compact is not None:
            (
                new_oq,
                new_ov,
                new_pq,
                new_pv,
                new_fi,
                new_sq,
                new_sv,
                new_fo,
                new_cq,
                new_cv,
            ) = compact

    # Require at least one printed movement/qty so we do not wipe a good map
    # with an empty physical densify.
    if all(v is None for v in (new_oq, new_pq, new_sq, new_cq, new_fi, new_fo)):
        return False

    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    def _set_qty(item_key: str, val: Optional[float], fs_key: str) -> None:
        item[item_key] = None if val is None else float(val)
        fs[fs_key] = "printed" if val is not None else "missing"

    def _set_extra(key: str, val: Optional[float]) -> None:
        extra[key] = None if val is None else float(val)
        fs[key] = "printed" if val is not None else "missing"

    _set_qty("opening_qty", new_oq, "opening_qty")
    if new_ov is not None:
        item["opening_value"] = float(new_ov)
        extra["opening_value"] = float(new_ov)
        fs["opening_value"] = "printed"
    elif "opening_value" in fields:
        item["opening_value"] = None
        extra["opening_value"] = None
        fs["opening_value"] = "missing"
    _set_qty("receipts_qty", new_pq, "purchase_qty")
    fs["receipts_qty"] = fs.get("purchase_qty", "missing")
    if new_pv is not None:
        extra["purchase_value"] = float(new_pv)
        extra["receipts_value"] = float(new_pv)
        item["receipts_value"] = float(new_pv)
        fs["purchase_value"] = "printed"
        fs["receipts_value"] = "printed"
    elif "purchase_value" in fields:
        extra["purchase_value"] = None
        extra["receipts_value"] = None
        item["receipts_value"] = None
        fs["purchase_value"] = "missing"
        fs["receipts_value"] = "missing"
    _set_extra("free_in_qty", new_fi)
    _set_qty("sales_qty", new_sq, "sales_qty")
    if new_sv is not None:
        item["sales_value"] = float(new_sv)
        fs["sales_value"] = "printed"
    elif "sales_value" in fields:
        item["sales_value"] = None
        fs["sales_value"] = "missing"
    _set_extra("free_out_qty", new_fo)
    _set_qty("closing_qty", new_cq, "closing_qty")
    if new_cv is not None:
        item["closing_value"] = float(new_cv)
        fs["closing_value"] = "printed"
    elif "closing_value" in fields:
        item["closing_value"] = None
        fs["closing_value"] = "missing"

    flags = list(extra.get("flags") or [])
    if "OPENING_STK_PHYSICAL_REMAP" not in flags:
        flags.append("OPENING_STK_PHYSICAL_REMAP")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE OPENING_STK_PHYSICAL_REMAP product=%s "
        "opening=%s purchase=%s sales=%s free_out=%s closing=%s",
        str(item.get("product_name") or "")[:60],
        new_oq,
        new_pq,
        new_sq,
        new_fo,
        new_cq,
    )
    return True


_OPENING_STK_COMPACT_CANONS = (
    "opening_qty",
    "opening_value",
    "purchase_qty",
    "purchase_value",
    "free_in_qty",
    "sales_qty",
    "sales_value",
    "free_out_qty",
    "closing_qty",
    "closing_value",
)


def _opening_stk_values_from_compact_cells(
    cells: Sequence[Optional[str]],
) -> Optional[Tuple[
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
    Optional[float],
]]:
    """Map a compact 10-slot qty|value band without left-compacting blanks.

    Full rows are SNO|ITEM|PACK|10 slots. Crop rows may emit only the 10 slots
    (or 10 slots after a leading name). Preserve blank free/sale cells.
    """
    if not cells:
        return None
    slots = [None if c is None else str(c) for c in cells]
    # Drop leading SNO / name / pack when present so the qty band is left-aligned.
    # Also peel a leading product name on exact 10-cell crops (name + 9 slots)
    # — otherwise opening_qty becomes None and printed zeros are wiped.
    while slots and (len(slots) > 10 or (
        len(slots) >= 9
        and parse_number(slots[0]) is None
        and str(slots[0] or "").strip() not in {"", "-", "—", "–"}
    )):
        lead = str(slots[0] or "").strip()
        if re.fullmatch(r"\d{1,4}", lead):
            slots = slots[1:]
            continue
        if lead and parse_number(lead) is None and lead not in {"-", "—", "–"}:
            slots = slots[1:]
            continue
        # Pack token (1 60 / 75GM) before the qty band.
        if re.search(r"(?i)\d+\s*(?:ml|gm|mg|tab|cap|'s|s\b)|^\d+\s+\d+", lead):
            slots = slots[1:]
            continue
        break
    # Inflated 18–22 cell rows: keep the first 10 slots of the qty|value band
    # (blanks included) — never right-trim into trailing spacer empties.
    if len(slots) > 10:
        slots = slots[:10]
    if len(slots) < 10:
        slots = slots + [None] * (10 - len(slots))
    vals = [parse_number(slots[i]) for i in range(10)]
    # Need at least one qty and one money (or matching open/close qty) to trust.
    qty_n = sum(1 for v in (vals[0], vals[2], vals[4], vals[5], vals[7], vals[8]) if v is not None)
    money_n = sum(1 for v in (vals[1], vals[3], vals[6], vals[9]) if v is not None and _looks_money(v))
    if qty_n < 1:
        return None
    if money_n < 1 and qty_n < 2:
        return None
    return (
        vals[0],
        vals[1],
        vals[2],
        vals[3],
        vals[4],
        vals[5],
        vals[6],
        vals[7],
        vals[8],
        vals[9],
    )


def _repair_opening_stk_no_movement_sales_mirror(item: Dict[str, Any]) -> bool:
    """MR Report no-movement: Opening parked under Sale (or duplicated into Sale).

    Blank PURCHASE / PUR FREE / SALE FREE rows print Opening==Closing. Vision
    often omits mid blanks and parks the opening qty/value under SALE QTY /
    SALE VALUE while Closing still holds the same digits — or leaves Opening
    blank entirely. Re-slot printed digits only; never invents.
    """
    if not _headers_look_like_opening_stk_pur_free_grid(item):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    try:
        oq = float(item.get("opening_qty") or 0)
        ov_raw = item.get("opening_value")
        if ov_raw is None:
            ov_raw = extra.get("opening_value")
        ov = float(ov_raw or 0)
        rq = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else (item.get("purchase_qty") or 0)
        )
        sq = float(item.get("sales_qty") or 0)
        sv = float(item.get("sales_value") or 0)
        cq = float(item.get("closing_qty") or 0)
        cv = float(item.get("closing_value") or 0)
        fo = float(extra.get("free_out_qty") or 0)
        fi = float(extra.get("free_in_qty") or 0)
    except (TypeError, ValueError):
        return False
    if abs(rq) > 0.001 or abs(fi) > 0.001 or abs(fo) > 0.001:
        return False

    open_qty = None
    open_val = None
    clear_sales_only = False

    # Opening blank: Sales|Sales Value mirror Closing|Closing Value.
    if abs(oq) <= 0.001 and abs(ov) <= 0.001:
        sale_qty = sq if abs(sq) > 0.001 else fo
        if (
            abs(sale_qty) > 0.001
            and abs(cq) > 0.001
            and abs(sale_qty - cq) <= 0.51
            and _looks_money(cv)
            and (abs(sv - cv) <= 0.05 or abs(sv) <= 0.001)
        ):
            open_qty, open_val = cq, cv
    # Opening already printed; Sales wrongly copies Opening==Closing.
    elif (
        abs(oq) > 0.001
        and abs(cq) > 0.001
        and abs(oq - cq) <= 0.51
        and abs(sq - oq) <= 0.51
        and abs(sq) > 0.001
        and (
            abs(sv) <= 0.001
            or abs(sv - cv) <= 0.05
            or abs(sv - ov) <= 0.05
        )
    ):
        open_qty, open_val = oq, (ov if abs(ov) > 0.001 else cv)
        clear_sales_only = True
    # Opening printed; Closing missing/0 after blank mid columns; Sales copies Opening.
    # Live KAUSHAL rows: open=54 sales=54 close=0 (then CLOSING_DERIVED).
    elif (
        abs(oq) > 0.001
        and abs(sq - oq) <= 0.51
        and abs(sq) > 0.001
        and abs(cq) <= 0.001
        and (
            abs(sv) <= 0.001
            or abs(sv - ov) <= 0.05
            or (abs(cv) <= 0.001 and abs(ov) > 0.001)
        )
    ):
        open_qty, open_val = oq, (ov if abs(ov) > 0.001 else None)
        clear_sales_only = True

    if open_qty is None:
        return False

    item["opening_qty"] = float(open_qty)
    if open_val is not None and abs(float(open_val)) > 0.001:
        item["opening_value"] = float(open_val)
        extra["opening_value"] = float(open_val)
        fs["opening_value"] = "printed"
    item["closing_qty"] = float(open_qty)
    if open_val is not None and abs(float(open_val)) > 0.001:
        item["closing_value"] = float(open_val)
        fs["closing_value"] = "printed"
    item["sales_qty"] = None
    item["sales_value"] = None
    extra["free_out_qty"] = None
    fs["opening_qty"] = "printed"
    fs["closing_qty"] = "printed"
    fs["sales_qty"] = "missing"
    fs["sales_value"] = "missing"
    fs["free_out_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "OPENING_STK_NO_MOVEMENT_SALES_MIRROR" not in flags:
        flags.append("OPENING_STK_NO_MOVEMENT_SALES_MIRROR")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE OPENING_STK_NO_MOVEMENT_SALES_MIRROR product=%s "
        "opening_qty=%s opening_value=%s clear_sales_only=%s",
        str(item.get("product_name") or "")[:60],
        open_qty,
        open_val,
        clear_sales_only,
    )
    return True


def _repair_opvalue_opening_mirrored_in_sales(item: Dict[str, Any]) -> bool:
    """Restore opening when Vision left Op blank and mirrored it under Sales/Cl.

    No-movement OpValue rows print the same qty/value under Opening and Closing.
    Vision sometimes emits Op=0 and parks the printed block under Sales Free /
    Sales Value / Cl.Stock / ClValue. Re-slot those printed digits into opening
    and clear the false sales movement. Never invents.
    """
    if not _headers_look_like_opvalue_grid(item):
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    try:
        oq = float(item.get("opening_qty") or 0)
        ov = float(
            item.get("opening_value")
            if item.get("opening_value") is not None
            else (extra.get("opening_value") or 0)
        )
        rq = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else (item.get("purchase_qty") or 0)
        )
        sq = float(item.get("sales_qty") or 0)
        fo = float(extra.get("free_out_qty") or 0)
        sv = float(item.get("sales_value") or 0)
        cq = float(item.get("closing_qty") or 0)
        cv = float(item.get("closing_value") or 0)
    except (TypeError, ValueError):
        return False
    if abs(oq) > 0.001 or abs(ov) > 0.001:
        return False
    if abs(rq) > 0.001:
        return False

    open_qty = None
    open_val = None
    # Case A: Sales/Cl still hold qty|money mirrors (pre-damage).
    if abs(cq) > 0.001 and _looks_money(cv):
        sale_qty = sq if abs(sq) > 0.001 else fo
        if abs(sale_qty - cq) <= 0.51 and abs(sv - cv) <= 0.05:
            open_qty, open_val = cq, cv
    # Case B: after parking — sale=qty, free_out=money, cq=0, cv=qty≈sale.
    elif (
        abs(cq) <= 0.001
        and _looks_small_qty(sq)
        and abs(sq) > 0.001
        and _looks_money(fo)
        and _looks_small_qty(cv)
        and abs(sq - cv) <= 0.51
    ):
        open_qty, open_val = sq, fo

    if open_qty is None or open_val is None:
        return False
    item["opening_qty"] = float(open_qty)
    item["opening_value"] = float(open_val)
    extra["opening_value"] = float(open_val)
    item["closing_qty"] = float(open_qty)
    item["closing_value"] = float(open_val)
    item["sales_qty"] = 0.0
    item["sales_value"] = 0.0
    extra["free_out_qty"] = None
    fs["opening_qty"] = "printed"
    fs["opening_value"] = "printed"
    fs["closing_qty"] = "printed"
    fs["closing_value"] = "printed"
    fs["sales_qty"] = "missing"
    fs["sales_value"] = "missing"
    fs["free_out_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "OPVALUE_OPENING_MIRRORED_IN_SALES" not in flags:
        flags.append("OPVALUE_OPENING_MIRRORED_IN_SALES")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE OPVALUE_OPENING_MIRRORED_IN_SALES product=%s "
        "opening_qty=%s opening_value=%s",
        str(item.get("product_name") or "")[:60],
        open_qty,
        open_val,
    )
    return True


def _sales_value_from_rate_times_qty_enabled() -> bool:
    """Record RATE × SALES QTY as a candidate when no Sale Value column is printed.

    Default ON. The product is not written into sales_value.
    """
    return True


def _column_map_has_rate_sales_without_value(
    columns: Optional[Sequence[Dict[str, Any]]],
) -> bool:
    """True when headers include rate + sales_qty and no sales_value column."""
    canons = {
        str(c.get("canonical") or "")
        for c in (columns or [])
        if isinstance(c, dict)
    }
    return "rate" in canons and "sales_qty" in canons and "sales_value" not in canons


def _fill_sales_value_from_rate_times_qty(
    item: Dict[str, Any],
    *,
    columns: Optional[Sequence[Dict[str, Any]]] = None,
    printed_fields: Optional[Sequence[str]] = None,
) -> bool:
    """Derive sales_value = unit_rate × sales_qty when Sale Value is not printed."""
    if not _sales_value_from_rate_times_qty_enabled():
        return False
    if not isinstance(item, dict):
        return False
    if columns is not None:
        if not _column_map_has_rate_sales_without_value(columns):
            return False
    elif printed_fields is not None:
        pf = {str(x) for x in printed_fields}
        if "rate" not in pf or "sales_qty" not in pf or "sales_value" in pf:
            return False
    else:
        return False

    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("sales_value") == "printed":
        return False

    rate = extra.get("unit_rate")
    if rate in (None, ""):
        rate = item.get("rate")
    sales = item.get("sales_qty")
    try:
        rate_f = float(rate) if rate not in (None, "") else None
    except (TypeError, ValueError):
        rate_f = None
    try:
        sales_f = float(sales) if sales not in (None, "") else None
    except (TypeError, ValueError):
        sales_f = None
    if rate_f is None or sales_f is None:
        return False
    if abs(rate_f) < 0.0001 or abs(sales_f) < 0.001:
        return False

    try:
        sv_now = float(item.get("sales_value")) if item.get("sales_value") not in (None, "") else None
    except (TypeError, ValueError):
        sv_now = None
    if sv_now is not None and abs(sv_now) >= 0.005:
        return False

    from services.stock_row_classifier import record_candidate

    new_sv = round(rate_f * sales_f, 2)
    record_candidate(
        item,
        {"sales_value": new_sv},
        "sales_value_from_rate_qty",
        "rate_times_sales_qty",
    )
    logger.info(
        "VISION_TABLE SALES_VALUE_FROM_RATE_QTY_CANDIDATE product=%s "
        "rate=%s sales_qty=%s sales_value=%s",
        str(item.get("product_name") or "")[:60],
        rate_f,
        sales_f,
        new_sv,
    )
    return True


def _purc_return_holds_sales_qty_enabled() -> bool:
    """Blank Purc. Return dropped → SALES QTY digits land under purchase_return.

    Default ON. The shifted reading is a candidate. Printed cells stay.
    """
    return True


def _repair_purc_return_holds_sales_qty(item: Dict[str, Any]) -> bool:
    """Move purchase_return → sales_qty when SALES QTY was left-shifted into Purc.

    Only when sales_qty is blank/0, purchase_return holds a printed qty, and
    opening + purchase − purchase_return ≈ closing. Never invents digits.
    """
    if not _purc_return_holds_sales_qty_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    pret = item.get("purchase_return_qty")
    if pret is None and isinstance(extra, dict):
        pret = extra.get("purchase_return_qty")
    sales = item.get("sales_qty")
    opening = item.get("opening_qty")
    closing = item.get("closing_qty")
    purchase = item.get("purchase_qty")
    if purchase is None:
        purchase = item.get("receipts_qty")

    pret_n = parse_number(pret, allow_internal_spaces=True)
    sales_n = parse_number(sales, allow_internal_spaces=True)
    open_n = parse_number(opening, allow_internal_spaces=True)
    close_n = parse_number(closing, allow_internal_spaces=True)
    pur_n = parse_number(purchase, allow_internal_spaces=True)
    if pret_n is None or abs(float(pret_n)) < 0.01:
        return False
    if sales_n is not None and abs(float(sales_n)) >= 0.01:
        return False
    if open_n is None or close_n is None:
        return False
    pur_f = float(pur_n or 0.0)
    expected = float(open_n) + pur_f - float(pret_n)
    if abs(expected - float(close_n)) > 0.51:
        return False

    from services.stock_row_classifier import record_candidate

    record_candidate(
        item,
        {"sales_qty": float(pret_n)},
        "purc_return_holds_sales_qty",
        "opening_plus_purchase_minus_return_matches_closing",
    )
    logger.info(
        "VISION_TABLE PURC_RETURN_HOLDS_SALES_CANDIDATE product=%s "
        "sales_qty=%s opening=%s closing=%s",
        str(item.get("product_name") or "")[:60],
        pret_n,
        open_n,
        close_n,
    )
    return True


def _repair_pur_free_sale_closing_left_shift(item: Dict[str, Any]) -> bool:
    """Re-slot when blank PUR FREE (or SALE FREE) was dropped and columns slid left.

    MR Report / Stock and Sales:
      OPENING|VALUE|PURCHASE|VALUE|PUR FREE|SALE QTY|SALE VALUE|SALE FREE|
      CLOSING|CLOSING VALUE
    Vision often omits the empty PUR FREE cell so:
      free_in ← sale qty, sales_qty ← sale value, free_out ← closing qty,
      closing_qty ← closing value.
    Or only SALE FREE is dropped:
      free_out ← closing qty, closing_qty ← closing value.
    Move printed digits only when opening+purchase−sales ≈ closing. Never invents.
    """
    if not _pur_free_sale_closing_shift_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    free_in = extra.get("free_in_qty")
    free_out = extra.get("free_out_qty")
    sq = item.get("sales_qty")
    sv = item.get("sales_value")
    cq = item.get("closing_qty")
    cv = item.get("closing_value")

    # Qty-only Sale|Approx Sale Free|…|Closing (no VALUE band): Sale Free is a
    # real column. Large SALE/CLOSING qtys look like money (≥500) and case_d
    # would park free_out into closing — skip on this layout family.
    hdrs = [
        str(h or "").strip().lower()
        for h in (extra.get("vision_column_headers") or [])
        if str(h or "").strip()
    ]
    if hdrs:
        has_value_band = any(re.search(r"\bval(?:ue)?\b", h) for h in hdrs)
        has_sale = any(
            re.search(r"(?i)\bsale\b", h)
            and not re.search(r"(?i)free|return|ret", h)
            for h in hdrs
        )
        has_sale_free = any(
            re.search(r"(?i)sale\s*fre|approx", h) for h in hdrs
        )
        has_closing = any(re.search(r"(?i)clos", h) for h in hdrs)
        if has_sale and has_sale_free and has_closing and not has_value_band:
            return False

    # Case A: PUR FREE blank dropped — sale parked in free_in, closing in free_out.
    case_a = (
        fs.get("free_in_qty") == "printed"
        and fs.get("free_out_qty") == "printed"
        and _looks_stock_qty_token(free_in)
        and _looks_money(sq)
        and _looks_stock_qty_token(free_out)
        and _looks_money(cq)
        and (sv is None or fs.get("sales_value") != "printed")
        and (cv is None or fs.get("closing_value") != "printed")
    )
    # Case B: only SALE FREE blank dropped — closing parked in free_out.
    case_b = (
        not case_a
        and fs.get("free_out_qty") == "printed"
        and _looks_stock_qty_token(free_out)
        and _looks_money(cq)
        and (cv is None or fs.get("closing_value") != "printed")
        and (
            fs.get("sales_qty") == "printed"
            or _qty_is_blank_zero(sq)
            or sq is None
        )
        and not _looks_money(sq)
    )
    # Case C: SALE FREE + CLOSING blank dropped — closing qty in sales_value,
    # closing money in free_out (SALE QTY/VALUE still shifted into free_in/sales).
    case_c = (
        not case_a
        and not case_b
        and fs.get("free_in_qty") == "printed"
        and fs.get("free_out_qty") == "printed"
        and fs.get("sales_value") == "printed"
        and _looks_stock_qty_token(free_in)
        and _looks_money(sq)
        and _looks_stock_qty_token(sv)
        and _looks_money(free_out)
        and (cq is None or fs.get("closing_qty") != "printed")
        and (cv is None or fs.get("closing_value") != "printed")
    )
    # Case D: LMS1 FREE holds CLOSING qty; SL.VALUE parked in SALES; SALE qty
    # unread. Closing money may still sit in closing_qty or already in
    # closing_value. Remap printed cells only — do not invent sales qty.
    sv_blank = (
        sv is None
        or fs.get("sales_value") == "missing"
        or _qty_is_blank_zero(sv)
    )
    close_money = None
    if _looks_money(cq):
        close_money = cq
    elif (
        (cq is None or fs.get("closing_qty") == "missing" or _qty_is_blank_zero(cq))
        and _looks_money(cv)
    ):
        close_money = cv
    case_d = (
        not case_a
        and not case_b
        and not case_c
        and fs.get("free_out_qty") == "printed"
        and _looks_stock_qty_token(free_out)
        and _looks_money(sq)
        and sv_blank
        and close_money is not None
    )
    # Case E: PUR FREE blank dropped but SALE FREE still printed.
    # free_in←sale_qty, sales_qty←sale_value, sales_value←sale_free,
    # free_out←closing_qty, closing_qty←closing_value.
    case_e = (
        not case_a
        and not case_b
        and not case_c
        and not case_d
        and fs.get("free_in_qty") == "printed"
        and fs.get("sales_qty") == "printed"
        and fs.get("sales_value") == "printed"
        and fs.get("free_out_qty") == "printed"
        and _looks_stock_qty_token(free_in)
        and _looks_money(sq)
        and _looks_stock_qty_token(sv)
        and _looks_stock_qty_token(free_out)
        and _looks_money(cq)
        and (cv is None or fs.get("closing_value") != "printed")
    )
    if not case_a and not case_b and not case_c and not case_d and not case_e:
        return False

    try:
        oq = float(item.get("opening_qty") or 0)
        rq = float(item.get("receipts_qty") or 0)
        if case_d:
            # Sales qty unread; only require FREE closing ≤ opening+receipt.
            close_n = float(free_out)
            if close_n - (oq + rq) > 0.51:
                return False
        elif case_e:
            sale_n = float(free_in)
            free_out_n = float(sv)
            close_n = float(free_out)
            if abs((oq + rq - sale_n - free_out_n) - close_n) > 0.51:
                return False
        else:
            if case_a:
                sale_n = float(free_in)
                close_n = float(free_out)
            elif case_c:
                sale_n = float(free_in)
                close_n = float(sv)
            else:
                sale_n = float(sq or 0)
                close_n = float(free_out)
            if abs((oq + rq - sale_n) - close_n) > 0.51:
                return False
    except (TypeError, ValueError):
        return False

    if case_a:
        item["sales_qty"] = float(free_in)
        item["sales_value"] = float(sq)
        item["closing_qty"] = float(free_out)
        item["closing_value"] = float(cq)
        extra["free_in_qty"] = None
        extra["free_out_qty"] = None
        fs["free_in_qty"] = "missing"
        fs["free_out_qty"] = "missing"
        fs["sales_qty"] = "printed"
        fs["sales_value"] = "printed"
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
        case_tag = "a"
    elif case_c:
        item["sales_qty"] = float(free_in)
        item["sales_value"] = float(sq)
        item["closing_qty"] = float(sv)
        item["closing_value"] = float(free_out)
        extra["free_in_qty"] = None
        extra["free_out_qty"] = None
        fs["free_in_qty"] = "missing"
        fs["free_out_qty"] = "missing"
        fs["sales_qty"] = "printed"
        fs["sales_value"] = "printed"
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
        case_tag = "c"
    elif case_d:
        item["sales_value"] = float(sq)
        item["sales_qty"] = None
        item["closing_qty"] = float(free_out)
        item["closing_value"] = float(close_money)
        extra["free_out_qty"] = None
        fs["free_out_qty"] = "missing"
        fs["sales_value"] = "printed"
        fs["sales_qty"] = "missing"
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
        case_tag = "d"
    elif case_e:
        item["sales_qty"] = float(free_in)
        item["sales_value"] = float(sq)
        extra["free_out_qty"] = float(sv)
        item["closing_qty"] = float(free_out)
        item["closing_value"] = float(cq)
        extra["free_in_qty"] = None
        fs["free_in_qty"] = "missing"
        fs["free_out_qty"] = "printed"
        fs["sales_qty"] = "printed"
        fs["sales_value"] = "printed"
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
        case_tag = "e"
    else:
        item["closing_qty"] = float(free_out)
        item["closing_value"] = float(cq)
        extra["free_out_qty"] = None
        fs["free_out_qty"] = "missing"
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
        case_tag = "b"

    flags = list(extra.get("flags") or [])
    if "PUR_FREE_SALE_CLOSING_SHIFT" not in flags:
        flags.append("PUR_FREE_SALE_CLOSING_SHIFT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PUR_FREE_SALE_CLOSING_SHIFT product=%s case=%s "
        "sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        case_tag,
        item.get("sales_qty"),
        item.get("sales_value"),
        item.get("closing_qty"),
        item.get("closing_value"),
    )
    return True


def _qty_copied_into_value_enabled() -> bool:
    """Clear value fields that are exact copies of the paired qty. Default ON.

    MR Report Vision sometimes repeats OPENING QTY into OPENING VALUE (19 → 19.0)
    instead of the printed money. Treat that as unread — never invent money.
    """
    return os.getenv(
        "STOCK_VISION_QTY_COPIED_INTO_VALUE", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _repair_qty_copied_into_value_fields(item: Dict[str, Any]) -> bool:
    """When a value equals its qty (or closing qty) and looks like a small whole qty, clear value."""
    if not _qty_copied_into_value_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    pairs = (
        ("opening_qty", "opening_value", "opening_value"),
        ("receipts_qty", "purchase_value", "purchase_value"),
        ("receipts_qty", "receipts_value", "receipts_value"),
        ("sales_qty", "sales_value", "sales_value"),
        ("closing_qty", "closing_value", "closing_value"),
        # ISSUE VALUE often receives a copy of CLOSING STOCK on ORIC|VALUE grids.
        ("closing_qty", "sales_value", "sales_value"),
    )
    changed = False
    for qty_key, val_item_key, fs_key in pairs:
        qty = item.get(qty_key)
        if qty_key == "receipts_qty" and val_item_key in {"purchase_value", "receipts_value"}:
            val = extra.get(val_item_key)
            if val is None:
                val = item.get(val_item_key)
        else:
            val = item.get(val_item_key)
            if val is None:
                val = extra.get(val_item_key)
        try:
            qf = float(qty) if qty not in (None, "") else None
            vf = float(val) if val not in (None, "") else None
        except (TypeError, ValueError):
            continue
        if qf is None or vf is None:
            continue
        if abs(qf - vf) > 0.001:
            continue
        # Both zero is not a qty-copied-into-value bug — skip (no flag).
        if abs(qf) < 0.001 and abs(vf) < 0.001:
            continue
        if _looks_money(vf) or not _looks_small_qty(vf):
            continue
        if fs.get(fs_key) not in {"printed", None}:
            continue
        if val_item_key in {"opening_value", "sales_value", "closing_value"}:
            item[val_item_key] = None
        extra[val_item_key] = None
        if val_item_key == "purchase_value":
            extra["receipts_value"] = None
            item["receipts_value"] = None
            fs["receipts_value"] = "missing"
        fs[fs_key] = "missing"
        changed = True
        logger.info(
            "VISION_TABLE QTY_COPIED_INTO_VALUE product=%s cleared=%s qty=%s",
            str(item.get("product_name") or "")[:60],
            val_item_key,
            qf,
        )
    if changed:
        flags = list(extra.get("flags") or [])
        if "QTY_COPIED_INTO_VALUE" not in flags:
            flags.append("QTY_COPIED_INTO_VALUE")
        extra["flags"] = flags
    return changed


def _rate_parked_in_opening_enabled() -> bool:
    """RATE cell empty, unit rate parked in OPENING — default ON.

    STOCK & SALES ANALYSIS: ITEM|RATE|OPENING QTY/VALUE|RECEIPT|ISSUE|CLOSING.
    Vision often leaves RATE null and puts 133.99 / 79.24 in opening_qty.
    Re-slot printed cells only. Never invents a digit.
    """
    return os.getenv(
        "STOCK_VISION_RATE_IN_OPENING_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _vision_cell_is_empty(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    return s == "" or s in {"-", "—", "–", "None", "null"}


def _vision_cell_is_zero(val: Any) -> bool:
    try:
        return abs(float(str(val).replace(",", "").strip())) < 0.001
    except (TypeError, ValueError):
        return False


def _pair_qty_value_tokens(
    tokens: Sequence[Any],
) -> List[Tuple[Optional[float], Optional[float]]]:
    """Walk remaining RATE-row numbers into (qty, value) pairs. No invented digits."""
    pairs: List[Tuple[Optional[float], Optional[float]]] = []
    i = 0
    while i < len(tokens) and len(pairs) < 4:
        a = tokens[i]
        b = tokens[i + 1] if i + 1 < len(tokens) else None
        a_qty = _looks_small_qty(a) or _vision_cell_is_zero(a)
        b_is_value = False
        if b is not None:
            if _looks_money(b, raw_text=str(b)):
                b_is_value = True
            elif a_qty and _vision_cell_is_zero(b):
                b_is_value = True
        if a_qty and b_is_value:
            pairs.append((parse_number(a), parse_number(b)))
            i += 2
        else:
            pairs.append((parse_number(a), None))
            i += 1
    return pairs


def _repair_rate_parked_in_opening_qty(item: Dict[str, Any]) -> bool:
    """Move a unit rate that landed in OPENING back to RATE.

    When the RATE cell is blank, Vision assigns the rate (paisa money) to
    opening_qty and slides the qty/value pairs. TOTAL rows keep integer
    opening qty (64) and are not touched.
    """
    if not _rate_parked_in_opening_enabled():
        return False
    extra = item.setdefault("extra", {})
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)):
        return False
    if not any(re.search(r"(?i)\bRATE\b", str(h or "")) for h in headers):
        return False
    rate_now = extra.get("unit_rate")
    try:
        if rate_now not in (None, "") and abs(float(rate_now)) > 0.001:
            return False
    except (TypeError, ValueError):
        return False
    cells = extra.get("vision_raw_cells")
    if not isinstance(cells, (list, tuple)) or len(cells) < 8:
        return False
    if not _vision_cell_is_empty(cells[1]):
        return False
    parked = cells[2]
    if _vision_cell_is_empty(parked):
        return False
    if not _looks_money(parked, raw_text=str(parked)):
        return False
    rate = parse_number(parked)
    if rate is None:
        return False
    body = [c for c in list(cells[3:]) if not _vision_cell_is_empty(c)]
    pairs = _pair_qty_value_tokens(body)
    if not pairs:
        return False
    keys = (
        ("opening_qty", "opening_value"),
        ("receipts_qty", "receipts_value"),
        ("sales_qty", "sales_value"),
        ("closing_qty", "closing_value"),
    )
    extra["unit_rate"] = float(rate)
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["rate"] = "printed"
    for idx, (qty_key, val_key) in enumerate(keys):
        qty, val = pairs[idx] if idx < len(pairs) else (None, None)
        item[qty_key] = None if qty is None else float(qty)
        if val_key == "opening_value":
            extra["opening_value"] = None if val is None else float(val)
            item["opening_value"] = extra["opening_value"]
        elif val_key == "receipts_value":
            extra["receipts_value"] = None if val is None else float(val)
            extra["purchase_value"] = extra["receipts_value"]
            item["receipts_value"] = extra["receipts_value"]
        else:
            item[val_key] = None if val is None else float(val)
        if isinstance(fs, dict):
            fs[qty_key] = "printed" if qty is not None else "missing"
            fs_val = (
                "purchase_value" if val_key == "receipts_value" else val_key
            )
            fs[fs_val] = "printed" if val is not None else "missing"
            if val_key == "receipts_value":
                fs["receipts_value"] = fs[fs_val]
    flags = list(extra.get("flags") or [])
    if "RATE_PARKED_IN_OPENING" not in flags:
        flags.append("RATE_PARKED_IN_OPENING")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE RATE_PARKED_IN_OPENING product=%s rate=%s "
        "opening_qty=%s opening_value=%s receipts_qty=%s sales_qty=%s "
        "closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        rate,
        item.get("opening_qty"),
        extra.get("opening_value"),
        item.get("receipts_qty"),
        item.get("sales_qty"),
        item.get("closing_qty"),
        item.get("closing_value"),
    )
    return True


def _repair_rate_taken_as_opening_qty(item: Dict[str, Any]) -> bool:
    """Rate landed in opening_qty; the next whole number is the real opening.

    Printed: rate | open | [blank rec] | sales | close.
    Vision: opening=rate, purchase=open, sales, closing.
    Re-slot only when current identity fails and purchase − sales = closing.
    Never invents a digit. Flag: STOCK_VISION_RATE_IN_OPENING_REPAIR.
    """
    if not _rate_parked_in_opening_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    try:
        rate_now = extra.get("unit_rate")
        if rate_now not in (None, "") and abs(float(rate_now)) > 0.001:
            return False
    except (TypeError, ValueError):
        return False
    oq = _printed_float(item, "opening_qty")
    rq = _printed_float(item, "purchase_qty")
    if rq is None:
        rq = _printed_float(item, "receipts_qty")
    sq = _printed_float(item, "sales_qty")
    cq = _printed_float(item, "closing_qty")
    if oq is None or rq is None or sq is None or cq is None:
        return False
    if abs((oq + rq - sq) - cq) <= 0.51:
        return False
    if not _is_whole_qty(rq) or not _is_whole_qty(sq) or not _is_whole_qty(cq):
        return False
    if abs((rq - sq) - cq) > 0.51:
        return False
    headers = extra.get("vision_column_headers") or []
    has_rate_header = isinstance(headers, (list, tuple)) and any(
        re.search(r"(?i)\bRATE\b", str(h or "")) for h in headers
    )
    # Group Wise OpValue/ClValue grids have no RATE column — a large opening
    # qty with zeroed closing is still opening, not a unit rate.
    has_opvalue_grid = isinstance(headers, (list, tuple)) and any(
        re.search(r"(?i)op\s*value|opvalue|cl\s*value|clvalue", str(h or ""))
        for h in headers
    )
    if has_opvalue_grid and not has_rate_header:
        return False
    max_move = max(abs(rq), abs(sq), abs(cq), 1.0)
    looks_like_rate = (
        _has_paisa(oq)
        or has_rate_header
        or (oq >= 50.0 and oq > 2.0 * max_move)
    )
    if not looks_like_rate:
        return False
    logger.info(
        "VISION_TABLE RATE_TAKEN_AS_OPENING product=%s rate=%s "
        "opening_qty=%s receipts_qty=0 sales_qty=%s closing_qty=%s",
        str(item.get("product_name") or "")[:60],
        oq,
        rq,
        sq,
        cq,
    )
    extra["unit_rate"] = float(oq)
    item["opening_qty"] = float(rq)
    item["receipts_qty"] = 0.0
    fs["rate"] = "printed"
    fs["opening_qty"] = "printed"
    fs["purchase_qty"] = "missing"
    fs["receipts_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "RATE_TAKEN_AS_OPENING" not in flags:
        flags.append("RATE_TAKEN_AS_OPENING")
    extra["flags"] = flags
    return True


def _repair_paisa_parked_in_qty_fields(item: Dict[str, Any]) -> bool:
    """When two or more qty slots hold rupees, move them to value/rate.

    Does not invent the missing qty — those fields become missing.
    Reuses STOCK_VISION_CLOSING_MONEY_IN_QTY_REPAIR.
    """
    if not _closing_money_in_qty_repair_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    # MR Report free-column shift: free_in/free_out still hold real qtys while
    # sales_qty/closing_qty look like money — leave for PUR_FREE shift, do not
    # clear the qty slots.
    free_in = extra.get("free_in_qty")
    free_out = extra.get("free_out_qty")
    if (
        (fs.get("free_in_qty") == "printed" and _looks_small_qty(free_in))
        or (fs.get("free_out_qty") == "printed" and _looks_small_qty(free_out))
    ):
        return False
    oq = _printed_float(item, "opening_qty")
    rq = _printed_float(item, "purchase_qty")
    if rq is None:
        rq = _printed_float(item, "receipts_qty")
    sq = _printed_float(item, "sales_qty")
    cq = _printed_float(item, "closing_qty")
    # Blank receipt VALUE left-shift: purchase_value holds issue qty and
    # sales_qty holds issue value — leave for QTY_VALUE_PAIR_SHIFT.
    pv = _printed_float(item, "purchase_value")
    sv = _printed_float(item, "sales_value")
    if (
        pv is not None
        and _is_whole_qty(pv)
        and pv > 0.001
        and _has_paisa(sq)
        and sv is not None
        and _is_whole_qty(sv)
    ):
        return False
    money_open = _has_paisa(oq)
    money_rec = _has_paisa(rq)
    money_sale = _has_paisa(sq)
    money_close = _has_paisa(cq)
    money_n = sum(bool(x) for x in (money_open, money_rec, money_sale, money_close))
    if money_n < 2:
        return False
    moved = False
    if money_open and oq is not None:
        if oq < 500.0:
            extra["unit_rate"] = float(oq)
            fs["rate"] = "printed"
        else:
            extra["opening_value"] = float(oq)
            item["opening_value"] = float(oq)
            fs["opening_value"] = "printed"
        item["opening_qty"] = None
        fs["opening_qty"] = "missing"
        moved = True
    if money_rec and rq is not None:
        extra["purchase_value"] = float(rq)
        extra["receipts_value"] = float(rq)
        item["receipts_value"] = float(rq)
        item["receipts_qty"] = None
        fs["purchase_value"] = "printed"
        fs["receipts_value"] = "printed"
        fs["purchase_qty"] = "missing"
        fs["receipts_qty"] = "missing"
        moved = True
    if money_sale and sq is not None:
        item["sales_value"] = float(sq)
        item["sales_qty"] = None
        fs["sales_value"] = "printed"
        fs["sales_qty"] = "missing"
        moved = True
    if money_close and cq is not None:
        item["closing_value"] = float(cq)
        item["closing_qty"] = None
        fs["closing_value"] = "printed"
        fs["closing_qty"] = "missing"
        moved = True
    if not moved:
        return False
    flags = list(extra.get("flags") or [])
    if "PAISA_PARKED_IN_QTY" not in flags:
        flags.append("PAISA_PARKED_IN_QTY")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE PAISA_PARKED_IN_QTY product=%s rate=%s "
        "opening_qty=missing closing_value=%s",
        str(item.get("product_name") or "")[:60],
        extra.get("unit_rate"),
        item.get("closing_value"),
    )
    return True


def _sales_value_slot_blank(item: Dict[str, Any]) -> bool:
    """True when SL.VALUE was empty (missing) or Vision emitted a blank 0.00."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get("sales_value") == "missing":
        return True
    raw = item.get("sales_value")
    if raw is None or raw == "":
        return True
    try:
        return abs(float(str(raw).replace(",", "").strip())) < 0.001
    except (TypeError, ValueError):
        return True


def _sales_value_parked_in_closing_enabled() -> bool:
    """STOCK_VISION_SALES_VALUE_IN_CLOSING_REPAIR — default ON.

    Group Wise OpValue grids often drop ClValue and leave:
    sales_value blank, closing_qty=sales money, closing_value=closing qty.
    Kill switch: false.
    """
    return os.getenv(
        "STOCK_VISION_SALES_VALUE_IN_CLOSING_REPAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _repair_sales_value_parked_in_closing(item: Dict[str, Any]) -> bool:
    """Move sales money out of closing_qty when ClValue holds the closing qty.

    Printed: …|Sales Free|Sales Value|Cl.Stock|ClValue. Vision drops ClValue
    and slides Sales Value into Cl.Stock while Cl qty lands in ClValue.
    Re-slots printed digits only — never invents closing money.
    """
    if not _sales_value_parked_in_closing_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if not _sales_value_slot_blank(item):
        return False
    cq = item.get("closing_qty")
    cv = item.get("closing_value")
    if not _looks_money(cq):
        return False
    if not _looks_small_qty(cv):
        return False
    try:
        opening = float(item.get("opening_qty") or 0)
        receipt = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else (item.get("purchase_qty") or 0)
        )
        sales = float(item.get("sales_qty") or 0)
        free_out = float(extra.get("free_out_qty") or 0)
        # Sales Free often holds the real out qty while Sales Qty reads 0.
        sale_n = sales if abs(sales) > 0.001 else free_out
        close_n = float(cv)
        if abs((opening + receipt - sale_n) - close_n) > 0.51:
            return False
    except (TypeError, ValueError):
        return False

    money = float(cq)
    item["sales_value"] = money
    item["closing_qty"] = close_n
    item["closing_value"] = None
    fs["sales_value"] = "printed"
    fs["closing_qty"] = "printed"
    fs["closing_value"] = "missing"
    # On OpValue grids free_out stays free_out (identity subtracts it).
    # Elsewhere promote free_out → sales_qty only when sales_qty was blank.
    if (
        abs(sales) <= 0.001
        and abs(free_out) > 0.001
        and not _headers_look_like_opvalue_grid(item)
    ):
        item["sales_qty"] = free_out
        extra["free_out_qty"] = None
        fs["sales_qty"] = "printed"
        fs["free_out_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "SALES_VALUE_PARKED_IN_CLOSING" not in flags:
        flags.append("SALES_VALUE_PARKED_IN_CLOSING")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE SALES_VALUE_PARKED_IN_CLOSING product=%s "
        "sales_value=%s closing_qty=%s closing_value=missing",
        str(item.get("product_name") or "")[:60],
        money,
        close_n,
    )
    return True


def _repair_sales_money_parked_in_qty(item: Dict[str, Any]) -> bool:
    """Move a lone SL.VALUE parked in SALES qty when the value cell is blank/0.

    Paisa repair needs two money qty slots; LMS1 often parks only sales_value
    under sales_qty (e.g. 1139.57 or whole-rupee 4876) after FREE/CL drift.
    Re-slots the printed number only — never invents the missing sales qty.
    Flag: STOCK_VISION_SALES_MONEY_IN_QTY_REPAIR.
    """
    if not _sales_money_in_qty_repair_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    # SALE AND STOCK ANALYSIS phone grids print large Sale* qtys (e.g. 1255).
    # Never park those into sales_value — lines are qty-only.
    try:
        from services.sale_and_stock_analysis_grid import (
            item_chrome_looks_like_sale_and_stock_analysis_grid,
        )

        if item_chrome_looks_like_sale_and_stock_analysis_grid(item):
            return False
    except Exception:
        pass
    # Defer when free columns still hold real qtys (MR free-shift path).
    free_in = extra.get("free_in_qty")
    free_out = extra.get("free_out_qty")
    if (
        (fs.get("free_in_qty") == "printed" and _looks_small_qty(free_in))
        or (fs.get("free_out_qty") == "printed" and _looks_small_qty(free_out))
    ):
        return False
    sq = item.get("sales_qty")
    if not _looks_money(sq):
        return False
    if not _sales_value_slot_blank(item):
        return False
    # If SALES already balances as a qty, leave it.
    try:
        opening = float(item.get("opening_qty") or 0)
        receipt = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else (item.get("purchase_qty") or 0)
        )
        sales = float(sq)
        cq_raw = item.get("closing_qty")
        if cq_raw is not None and fs.get("closing_qty") != "missing":
            cq_f = float(cq_raw)
            if abs((opening + receipt - sales) - cq_f) <= 0.51:
                return False
    except (TypeError, ValueError):
        pass
    money = float(sq)
    item["sales_value"] = money
    item["sales_qty"] = None
    fs["sales_value"] = "printed"
    fs["sales_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "SALES_VALUE_PARKED_IN_QTY" not in flags:
        flags.append("SALES_VALUE_PARKED_IN_QTY")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE SALES_VALUE_PARKED_IN_QTY product=%s "
        "sales_value=%s sales_qty=missing",
        str(item.get("product_name") or "")[:60],
        money,
    )
    return True


def _looks_decimal_dropped_whole(val: float) -> bool:
    """True for a whole amount large enough to be money with a dropped decimal.

    Covers both 2457.00 → 245700 and 4966.74 → 496674. Rate checks decide
    whether to divide by 100; this only gates on shape.
    """
    if abs(val) < 1000.0:
        return False
    return abs(val - round(val)) <= 0.001


def _unit_money_rate(qty: Any, value: Any) -> Optional[float]:
    """Absolute unit rate from printed qty/value, or None when unusable."""
    try:
        q = float(qty)
        v = float(value)
    except (TypeError, ValueError):
        return None
    if abs(q) < 0.001 or abs(v) < 0.01:
        return None
    rate = abs(v / q)
    if rate < 0.01:
        return None
    return rate


def _item_stock_unit_rates(item: Dict[str, Any]) -> List[float]:
    """Closing / opening / purchase unit rates for decimal-drop scale checks.

    Unique Op/Op val sheets price Sa val at sale rate and Cl val at cost, so
    sale≈100×close alone can miss; open/purc rates recover 4814,00→481400.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    opening_value = item.get("opening_value")
    if opening_value is None:
        opening_value = extra.get("opening_value")
    purchase_value = item.get("receipts_value")
    if purchase_value is None:
        purchase_value = extra.get("purchase_value")
    pairs = (
        (item.get("closing_qty"), item.get("closing_value")),
        (item.get("opening_qty"), opening_value),
        (
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else item.get("purchase_qty"),
            purchase_value,
        ),
    )
    rates: List[float] = []
    for qty, value in pairs:
        rate = _unit_money_rate(qty, value)
        if rate is not None:
            rates.append(rate)
    return rates


def _repair_sales_value_hundredx_scale(item: Dict[str, Any]) -> bool:
    """Fix SL.VALUE when OCR dropped the decimal point (2457.00 → 245700).

    Fires only when qty identity already balances and the sale unit rate is
    ~100× a printed stock unit rate (closing, else opening/purchase); divides
    the printed sales_value by 100. Never invents digits.
    Flag: STOCK_VISION_SALES_VALUE_SCALE_REPAIR.
    """
    if not _sales_value_scale_repair_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("sales_value") != "printed":
        return False
    try:
        sv = float(item.get("sales_value"))
        sq = float(item.get("sales_qty"))
        cq = float(item.get("closing_qty") or 0)
        opening = float(item.get("opening_qty") or 0)
        receipt = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else (item.get("purchase_qty") or 0)
        )
    except (TypeError, ValueError):
        return False
    if abs(sq) < 0.001:
        return False
    if not _looks_decimal_dropped_whole(sv):
        return False
    # Qty identity must already hold; this is a value-scale fix only.
    if abs((opening + receipt - sq) - cq) > 0.51:
        return False
    rate_sale = abs(sv / sq)
    ref_rates = _item_stock_unit_rates(item)
    if not ref_rates:
        return False
    fixed = float(sv) / 100.0
    fixed_rate = abs(fixed / sq)
    matched_ref: Optional[float] = None
    for rate_ref in ref_rates:
        ratio = rate_sale / rate_ref
        if abs(ratio - 100.0) > 2.0:
            continue
        if abs(fixed_rate - rate_ref) > max(0.51, rate_ref * 0.02):
            continue
        matched_ref = rate_ref
        break
    if matched_ref is None:
        return False
    logger.info(
        "VISION_TABLE SALES_VALUE_HUNDREDX_SCALE product=%s "
        "sales_value_was=%s sales_value=%s ref_rate=%s",
        str(item.get("product_name") or "")[:60],
        sv,
        fixed,
        matched_ref,
    )
    item["sales_value"] = fixed
    fs["sales_value"] = "printed"
    flags = list(extra.get("flags") or [])
    if "SALES_VALUE_HUNDREDX_SCALE" not in flags:
        flags.append("SALES_VALUE_HUNDREDX_SCALE")
    extra["flags"] = flags
    return True


def _repair_closing_value_hundredx_scale(item: Dict[str, Any]) -> bool:
    """Fix CL.VALUE when OCR dropped the decimal point (4966.74 → 496674).

    Uses the sale unit rate as reference when qty identity already balances.
    Never invents digits. Flag: STOCK_VISION_SALES_VALUE_SCALE_REPAIR.
    """
    if not _sales_value_scale_repair_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    if fs.get("closing_value") != "printed":
        return False
    try:
        sv = float(item.get("sales_value"))
        sq = float(item.get("sales_qty"))
        cq = float(item.get("closing_qty"))
        cv = float(item.get("closing_value"))
        opening = float(item.get("opening_qty") or 0)
        receipt = float(
            item.get("receipts_qty")
            if item.get("receipts_qty") is not None
            else (item.get("purchase_qty") or 0)
        )
    except (TypeError, ValueError):
        return False
    if abs(sq) < 0.001 or abs(cq) < 0.001 or abs(sv) < 0.001:
        return False
    if not _looks_decimal_dropped_whole(cv):
        return False
    if abs((opening + receipt - sq) - cq) > 0.51:
        return False
    rate_sale = abs(sv / sq)
    rate_close = abs(cv / cq)
    if rate_sale < 0.01:
        return False
    ratio = rate_close / rate_sale
    if abs(ratio - 100.0) > 2.0:
        return False
    fixed = float(cv) / 100.0
    if abs((fixed / cq) - rate_sale) > max(0.51, rate_sale * 0.02):
        return False
    logger.info(
        "VISION_TABLE CLOSING_VALUE_HUNDREDX_SCALE product=%s "
        "closing_value_was=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        cv,
        fixed,
    )
    item["closing_value"] = fixed
    fs["closing_value"] = "printed"
    flags = list(extra.get("flags") or [])
    if "CLOSING_VALUE_HUNDREDX_SCALE" not in flags:
        flags.append("CLOSING_VALUE_HUNDREDX_SCALE")
    extra["flags"] = flags
    return True


def _apply_sales_money_parked_in_qty_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_sales_money_parked_in_qty(item):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE SALES_VALUE_PARKED_IN_QTY_PASS fixed=%s", fixed)
    return fixed


def _sales_value_slot_needs_physical_money(item: Dict[str, Any]) -> bool:
    """True when sales_value is blank or a qty-sized stand-in (not real SVal)."""
    try:
        sq_f = float(item.get("sales_qty") or 0)
    except (TypeError, ValueError):
        sq_f = 0.0
    # Only recover SVal when Sale qty is present — blank Sale means no Issue money.
    if abs(sq_f) < 0.05:
        return False
    sv = item.get("sales_value")
    if sv in (None, "", 0, 0.0):
        return True
    try:
        sv_f = float(sv)
    except (TypeError, ValueError):
        return False
    # Qty copy into SVal, or any small whole amount that cannot be rupee SVal.
    if _looks_small_qty(sv_f) and not _looks_money(sv_f, raw_text=str(sv)):
        return True
    return False


def _repair_sval_money_from_physical_cells(item: Dict[str, Any]) -> bool:
    """Note SVal from physical_cells when Sale|SVal headers collapsed.

    A printed money token already present in physical_cells is a candidate
    only. Printed sales_value stays. Prefer mid-band Issue columns.
    """
    if not _sales_value_slot_needs_physical_money(item):
        return False
    extra = item.setdefault("extra", {})
    phys = extra.get("physical_cells")
    if not isinstance(phys, dict) or not phys:
        return False
    qty_vals: List[float] = []
    for key in (
        "opening_qty",
        "purchase_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "total_qty",
    ):
        raw = item.get(key)
        if raw in (None, ""):
            continue
        try:
            qty_vals.append(float(raw))
        except (TypeError, ValueError):
            continue
    # Also exclude other small whole tokens printed in physical_cells (totals).
    for raw in phys.values():
        num = parse_number(raw, allow_internal_spaces=True)
        if num is None:
            continue
        try:
            nf = float(num)
        except (TypeError, ValueError):
            continue
        if _looks_small_qty(nf):
            qty_vals.append(nf)
    candidates: List[Tuple[int, float]] = []
    for key, raw in phys.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if idx < 2:
            continue
        num = parse_number(raw, allow_internal_spaces=True)
        if num is None:
            continue
        try:
            nf = float(num)
        except (TypeError, ValueError):
            continue
        if abs(nf) < 100.0:
            continue
        if any(abs(nf - q) <= 0.01 for q in qty_vals):
            continue
        # Prefer clear money; allow whole-rupee SVal (>=100) not matching qtys.
        if not (
            _looks_money(nf, raw_text=str(raw) if raw is not None else None)
            or (abs(nf - int(nf)) <= 0.001 and abs(nf) >= 100.0)
        ):
            continue
        candidates.append((idx, nf))
    if not candidates:
        return False
    candidates.sort(key=lambda x: x[0])
    mid = [c for c in candidates if 5 <= c[0] <= 12]
    pick = mid[-1] if mid else candidates[-1]
    from services.stock_row_classifier import record_candidate

    record_candidate(
        item,
        {"sales_value": pick[1]},
        "sval_from_physical_cells",
        "money_token_in_physical_cells",
    )
    logger.info(
        "VISION_TABLE SVAL_FROM_PHYSICAL_CELLS_CANDIDATE product=%s "
        "sales_value=%s physical_col=%s",
        str(item.get("product_name") or "")[:60],
        pick[1],
        pick[0],
    )
    return True


def _headers_look_like_collapsed_receipts_issue(
    columns: Optional[Sequence[Dict[str, Any]]] = None,
    header_used: Optional[Sequence[Any]] = None,
) -> bool:
    """True for Op.|Receipts|Issue group headers without Sale/SVal subcolumns."""
    texts: List[str] = []
    for col in columns or []:
        if not isinstance(col, dict):
            continue
        texts.append(normalize_header(col.get("header_text") or ""))
    if header_used:
        for cell in header_used:
            if isinstance(cell, dict):
                texts.append(normalize_header(cell.get("text") or ""))
            else:
                texts.append(normalize_header(str(cell or "")))
    blob = " | ".join(t for t in texts if t)
    if not blob:
        return False
    has_op = bool(re.search(r"(^|\|)\s*op\.?\s*(\||$)", blob))
    has_receipts = "receipt" in blob
    has_issue = bool(re.search(r"(^|\|)\s*issue\s*(\||$)", blob)) or "issue" in blob
    has_sval = bool(
        re.search(r"\bs\s*val\b|\bsval\b|sale\s*val|sales\s*value|sa\s*val", blob)
    )
    has_sale = bool(re.search(r"(^|\|)\s*sale\s*(\||$)", blob))
    # Collapsed groups: Op + Receipts + Issue without Sale/SVal subheaders.
    if has_op and has_receipts and has_issue and not has_sval and not has_sale:
        return True
    return False


def _apply_sval_money_from_physical_cells_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
    columns: Optional[Sequence[Dict[str, Any]]] = None,
    header_used: Optional[Sequence[Any]] = None,
) -> int:
    # Only for collapsed Receipts/Issue Stock and Sales report headers — never
    # ORIC qty|value sheets (would steal CLOSING/ISSUE VALUE into sales_value).
    if not _headers_look_like_collapsed_receipts_issue(columns, header_used):
        # Per-item gate: QTY_COPIED_INTO_VALUE cleared a Sale|SVal money cell.
        gated_items = []
        for item in line_items or []:
            if not isinstance(item, dict):
                continue
            flags = ((item.get("extra") or {}).get("flags") or [])
            if "QTY_COPIED_INTO_VALUE" in flags:
                gated_items.append(item)
        if not gated_items:
            return 0
        fixed = 0
        for item in gated_items:
            if _repair_sval_money_from_physical_cells(item):
                fixed += 1
        if fixed:
            logger.info(
                "VISION_TABLE SVAL_FROM_PHYSICAL_CELLS_PASS fixed=%s "
                "reason=qty_copied_flag",
                fixed,
            )
        return fixed
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_sval_money_from_physical_cells(item):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE SVAL_FROM_PHYSICAL_CELLS_PASS fixed=%s", fixed)
    return fixed


def _apply_sales_value_hundredx_scale_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    fixed = 0
    for item in line_items or []:
        if not isinstance(item, dict):
            continue
        if _repair_sales_value_hundredx_scale(item):
            fixed += 1
        if _repair_closing_value_hundredx_scale(item):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE VALUE_HUNDREDX_SCALE_PASS fixed=%s", fixed)
    return fixed


def _rate_truncated_zero_enabled() -> bool:
    """Unread OPENING/CLOSING after RATE peel emitted 0 — default ON."""
    return os.getenv(
        "STOCK_VISION_RATE_TRUNCATED_ZERO", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _qty_is_blank_zero(val: Any) -> bool:
    if val is None or val == "":
        return True
    try:
        return abs(float(str(val).replace(",", "").strip())) < 0.001
    except (TypeError, ValueError):
        return False


def _letterhead_stockist_enabled() -> bool:
    """STOCK_VISION_LETTERHEAD_STOCKIST — default OFF.

    When Vision puts the only printed org name into company_name and leaves
    stockist_name empty, move letterhead to stockist. Does not invent company.
    """
    return os.getenv(
        "STOCK_VISION_LETTERHEAD_STOCKIST", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _reject_negative_qty_enabled() -> bool:
    """STOCK_VISION_REJECT_NEGATIVE_QTY — default OFF.

    Opening/purchase/sales/closing are not printed negative on stock sheets.
    A leading minus is an unread dash — mark missing, never keep -3 as purchase.
    """
    return os.getenv(
        "STOCK_VISION_REJECT_NEGATIVE_QTY", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _unread_zero_opening_enabled() -> bool:
    """STOCK_VISION_UNREAD_ZERO_OPENING — default OFF.

    When opening is 0/blank but a printed digit is parked in sales==closing
    (no-movement row), re-slot that digit into opening. Never invents a qty.
    """
    return os.getenv(
        "STOCK_VISION_UNREAD_ZERO_OPENING", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _unread_zero_closing_enabled() -> bool:
    """STOCK_VISION_UNREAD_ZERO_CLOSING — default OFF.

    When opening is printed and closing is 0 but identity fails, the 0 is an
    unread ClosStock cell — mark missing. Never fill closing from arithmetic.
    """
    return os.getenv(
        "STOCK_VISION_UNREAD_ZERO_CLOSING", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


_HIMALAYA_COMPANY_LINE = re.compile(
    r"(?i)\bHIMALAYA\b|WELLNESS\s*CO|\bZANDRA\b|\bZENITH\b|\b(?:HIM-?)?ZEAL\b"
)


def _prefer_customer_name_stockist(
    result: Dict[str, Any],
    column_map: Sequence[Dict[str, Any]],
    products: Sequence[Dict[str, Any]],
) -> bool:
    """Prefer Customer_name cell when Vision stockist_name is OCR garbage.

    Opening_bal|Primary|Closing grids print the agency in Customer_name on
    every row. Use that when the header stockist looks contaminated (SKU codes,
    long digit runs, glued product text).
    """
    if not isinstance(result, dict):
        return False
    if not _columns_look_like_zl_opening_primary_closing(column_map):
        return False
    cust_idx = None
    for col in column_map or []:
        if not isinstance(col, dict):
            continue
        ht = normalize_header(col.get("header_text") or "")
        if "customer" in ht and "code" not in ht and "name" in ht.replace(" ", ""):
            try:
                cust_idx = int(col.get("col_index"))
            except (TypeError, ValueError):
                cust_idx = None
            break
        if ht in {"customer name", "customer_name", "customername"}:
            try:
                cust_idx = int(col.get("col_index"))
            except (TypeError, ValueError):
                cust_idx = None
            break
    if cust_idx is None:
        # Fall back: first ignore column labeled customer, or physical cell 0.
        for col in column_map or []:
            if not isinstance(col, dict):
                continue
            ht = normalize_header(col.get("header_text") or "")
            if "customer" in ht and "code" not in ht:
                try:
                    cust_idx = int(col.get("col_index"))
                except (TypeError, ValueError):
                    cust_idx = None
                break
    if cust_idx is None:
        cust_idx = 0

    candidate = None
    for item in products or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        cells = extra.get("vision_raw_cells") or extra.get("physical_cells")
        text = None
        if isinstance(cells, (list, tuple)) and cust_idx < len(cells):
            text = cells[cust_idx]
        elif isinstance(cells, dict):
            text = cells.get(str(cust_idx), cells.get(cust_idx))
        if text is None:
            continue
        name = str(text).strip()
        if not name or len(name) < 4:
            continue
        # Reject material codes / pure digits.
        if re.fullmatch(r"\d{5,}", name):
            continue
        if re.search(r"(?i)\b(?:tablets?|syrup|capsules?|gel|lozenges?)\b", name):
            continue
        candidate = name
        break
    if not candidate:
        return False

    current = str(result.get("stockist_name") or "").strip()
    contaminated = False
    if not current:
        contaminated = True
    elif len(current) > 60:
        contaminated = True
    elif re.search(r"\d{6,}", current):
        contaminated = True
    elif re.search(
        r"(?i)\b(?:tablets?|syrup|capsules?|gel|lozenges?|gasex|ashwagandha)\b",
        current,
    ):
        contaminated = True
    elif candidate.lower() not in current.lower() and current.lower() not in candidate.lower():
        # Header OCR drifted entirely away from the Customer_name cell.
        if re.search(r"\d", current) and not re.search(r"\d", candidate):
            contaminated = True
    if not contaminated:
        return False
    result["stockist_name"] = candidate
    logger.info(
        "VISION_TABLE CUSTOMER_NAME_STOCKIST was=%r now=%r",
        current[:80] if current else None,
        candidate[:80],
    )
    return True


def _correct_letterhead_stockist(result: Dict[str, Any]) -> bool:
    """Move a lone letterhead out of company_name into stockist_name.

    Also swaps Himalaya-in-stockist / distributor-in-company so Vision-table
    does not skip that correction. Never invents a company name.
    """
    if not _letterhead_stockist_enabled() or not isinstance(result, dict):
        return False
    stockist = str(result.get("stockist_name") or "").strip()
    company = str(result.get("company_name") or "").strip()
    if not company:
        return False
    stockist_u = stockist.upper()
    company_u = company.upper()
    if stockist and re.search(r"\bHIMALAYA\b", stockist_u) and not re.search(
        r"\bHIMALAYA\b", company_u
    ) and re.search(
        r"MEDISALES|DISTRIBUT|AGENC|STORES|MEDICO|PRIVATE\s+LIMITED|PVT\.?\s*LTD|"
        r"PHARMA(?:CEUTICALS?)?",
        company_u,
    ):
        result["stockist_name"], result["company_name"] = company, stockist
        logger.info(
            "STOCK_VISION_LETTERHEAD_STOCKIST swapped stockist=%r company=%r",
            result.get("stockist_name"),
            result.get("company_name"),
        )
        return True
    if stockist:
        return False
    if _HIMALAYA_COMPANY_LINE.search(company):
        return False
    result["stockist_name"] = company
    result["company_name"] = None
    logger.info(
        "STOCK_VISION_LETTERHEAD_STOCKIST moved company_name=%r -> stockist_name",
        company,
    )
    return True


def _repair_negative_core_qty(item: Dict[str, Any]) -> bool:
    """Treat negative opening/purchase/sales/closing as unread (not printed)."""
    if _row_is_zl_year_month_qty(item):
        return False
    if not _reject_negative_qty_enabled() or not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    pairs = (
        ("opening_qty", "opening_qty"),
        ("receipts_qty", "purchase_qty"),
        ("sales_qty", "sales_qty"),
        ("closing_qty", "closing_qty"),
    )
    changed = False
    for item_key, fs_key in pairs:
        raw = item.get(item_key)
        if raw in (None, ""):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value >= -0.001:
            continue
        item[item_key] = None
        fs[fs_key] = "missing"
        if fs_key == "purchase_qty":
            fs["receipts_qty"] = "missing"
        changed = True
        logger.info(
            "VISION_TABLE NEGATIVE_QTY_UNREAD product=%s field=%s value=%s",
            str(item.get("product_name") or "")[:60],
            item_key,
            value,
        )
    if changed:
        flags = list(extra.get("flags") or [])
        if "NEGATIVE_QTY_UNREAD" not in flags:
            flags.append("NEGATIVE_QTY_UNREAD")
        extra["flags"] = flags
    return changed


def _repair_unread_zero_closing(item: Dict[str, Any]) -> bool:
    """Printed closing 0 that cannot be the identity remainder is unread.

    Does not write expected closing onto the row (no arithmetic rewrite).
    """
    if not _unread_zero_closing_enabled() or not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    if fs.get("closing_qty") == "missing":
        return False
    if not _qty_is_blank_zero(item.get("closing_qty")):
        return False
    try:
        opening = float(item.get("opening_qty") or 0)
    except (TypeError, ValueError):
        return False
    if opening < 0.01:
        return False
    fields = read_row_fields(item)
    fields["closing"] = 0.0
    expected = expected_closing(fields)
    if expected is None:
        return False
    # Negative remainder means sales exceeded opening — closing 0 may be
    # printed; do not treat it as unread ClosStock.
    if float(expected) <= 0.001:
        return False
    # Small remainder (OCR on another column) is not a blank right-edge cell.
    min_remain = max(1.0, 0.25 * abs(opening))
    if float(expected) + 1e-9 < min_remain:
        return False
    item["closing_qty"] = None
    fs["closing_qty"] = "missing"
    extra["calculated_closing_qty"] = float(expected)
    flags = list(extra.get("flags") or [])
    if "UNREAD_ZERO_CLOSING" not in flags:
        flags.append("UNREAD_ZERO_CLOSING")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE UNREAD_ZERO_CLOSING product=%s opening=%s expected_close=%s",
        str(item.get("product_name") or "")[:60],
        opening,
        expected,
    )
    return True


def _physical_opening_qty(item: Dict[str, Any]) -> Optional[float]:
    """Printed digit under an OPENING header in physical/raw cells, if any."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)):
        return None
    physical = extra.get("physical_cells") if isinstance(extra.get("physical_cells"), dict) else {}
    raw_cells = extra.get("vision_raw_cells") if isinstance(extra.get("vision_raw_cells"), (list, tuple)) else []
    for idx, ht in enumerate(headers):
        text = str(ht or "")
        if not re.search(r"(?i)\bop(?:en(?:ing)?|n|stk)?\b|\bopening\b", text):
            continue
        if re.search(r"(?i)value|val\b|amt|amount|rate", text):
            continue
        raw = physical.get(str(idx))
        if raw in (None, "") and idx < len(raw_cells):
            raw = raw_cells[idx]
        parsed = parse_number(raw, allow_internal_spaces=True)
        if parsed is not None and abs(float(parsed)) >= 0.01:
            return float(parsed)
    return None


def _repair_unread_zero_opening(item: Dict[str, Any]) -> bool:
    """Restore unread opening from a printed cell; never invent a digit.

    1) Nonzero under the OPENING header in physical/raw cells.
    2) No-movement shift: opening blank, receipts blank, sales==closing>0
       → that digit is opening, sales was the blank mid column.
    3) Printed opening 0 that cannot identity-match → mark missing only.
    """
    if not _unread_zero_opening_enabled() or not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    opening_blank = _qty_is_blank_zero(item.get("opening_qty")) or fs.get(
        "opening_qty"
    ) == "missing"
    if not opening_blank:
        return False

    phys = _physical_opening_qty(item)
    if phys is not None:
        try:
            current = float(item.get("opening_qty") or 0)
        except (TypeError, ValueError):
            current = 0.0
        if abs(phys - current) > 0.51:
            item["opening_qty"] = phys
            fs["opening_qty"] = "printed"
            flags = list(extra.get("flags") or [])
            if "UNREAD_OPENING_FROM_PHYSICAL" not in flags:
                flags.append("UNREAD_OPENING_FROM_PHYSICAL")
            extra["flags"] = flags
            logger.info(
                "VISION_TABLE UNREAD_OPENING_FROM_PHYSICAL product=%s opening=%s",
                str(item.get("product_name") or "")[:60],
                phys,
            )
            return True

    receipts_blank = _qty_is_blank_zero(item.get("receipts_qty"))
    try:
        sales = float(item.get("sales_qty") or 0) if item.get("sales_qty") not in (None, "") else 0.0
    except (TypeError, ValueError):
        sales = 0.0
    try:
        closing = (
            float(item.get("closing_qty"))
            if item.get("closing_qty") not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        closing = None
    if (
        receipts_blank
        and closing is not None
        and sales >= 0.01
        and abs(sales - float(closing)) <= 0.51
        and abs(sales - round(sales)) <= 0.001
    ):
        item["opening_qty"] = sales
        fs["opening_qty"] = "printed"
        item["sales_qty"] = None
        fs["sales_qty"] = "missing"
        flags = list(extra.get("flags") or [])
        if "UNREAD_OPENING_FROM_SALES_CLOSE" not in flags:
            flags.append("UNREAD_OPENING_FROM_SALES_CLOSE")
        extra["flags"] = flags
        logger.info(
            "VISION_TABLE UNREAD_OPENING_FROM_SALES_CLOSE product=%s "
            "sales_as_open=%s closing=%s",
            str(item.get("product_name") or "")[:60],
            sales,
            closing,
        )
        return True

    if fs.get("opening_qty") == "missing":
        return False
    if closing is None:
        return False
    try:
        receipts = float(item.get("receipts_qty") or 0)
    except (TypeError, ValueError):
        receipts = 0.0
    expected_close = receipts - sales
    tol = max(1.0, 0.005 * max(abs(float(closing)), abs(sales)))
    if abs(expected_close - float(closing)) <= tol:
        return False
    item["opening_qty"] = None
    fs["opening_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "UNREAD_ZERO_OPENING" not in flags:
        flags.append("UNREAD_ZERO_OPENING")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE UNREAD_ZERO_OPENING product=%s sales=%s closing=%s",
        str(item.get("product_name") or "")[:60],
        sales,
        closing,
    )
    return True


def _apply_unread_zero_opening_pass(items: Sequence[Dict[str, Any]]) -> None:
    for item in items or []:
        if isinstance(item, dict):
            _repair_unread_zero_opening(item)


def _opening_in_purchase_repair_enabled() -> bool:
    """STOCK_VISION_REPAIR_OPENING_IN_PURCHASE — default ON (kill-switch)."""
    return os.getenv(
        "STOCK_VISION_REPAIR_OPENING_IN_PURCHASE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _item_extra_qty(item: Dict[str, Any], *keys: str) -> Any:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    for key in keys:
        if item.get(key) not in (None, ""):
            return item.get(key)
        if isinstance(extra, dict) and extra.get(key) not in (None, ""):
            return extra.get(key)
    return None


def _opening_parked_in_purchase_candidate(item: Dict[str, Any]) -> bool:
    """OPENING blank, PURCHASE holds digit, FREE/returns blank, purchase−sale≈close."""
    if not isinstance(item, dict):
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    opening_blank = _qty_is_blank_zero(item.get("opening_qty")) or fs.get(
        "opening_qty"
    ) == "missing"
    if not opening_blank:
        return False
    for slot in (
        "free_in_qty",
        "free_out_qty",
        "purchase_return_qty",
        "sales_return_qty",
        "other_outward_qty",
    ):
        val = _item_extra_qty(item, slot, slot.replace("_qty", ""))
        # Non-zero FREE/return means columns were populated — do not slide.
        if not _qty_is_blank_zero(val):
            return False
    try:
        purchase_raw = item.get("purchase_qty")
        if purchase_raw in (None, ""):
            purchase_raw = item.get("receipts_qty")
        purchase = float(purchase_raw) if purchase_raw not in (None, "") else None
    except (TypeError, ValueError):
        purchase = None
    if purchase is None or purchase < 0.01:
        return False
    try:
        sales = (
            float(item.get("sales_qty"))
            if item.get("sales_qty") not in (None, "")
            else None
        )
        closing = (
            float(item.get("closing_qty"))
            if item.get("closing_qty") not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        return False
    if sales is None or closing is None:
        return False
    tol = max(0.51, 0.005 * max(abs(purchase), abs(float(closing))))
    return abs(float(purchase) - float(sales) - float(closing)) <= tol


def _repair_opening_parked_in_purchase(item: Dict[str, Any]) -> bool:
    """Move PURCHASE digit back to OPENING when dash FREEs caused a left-shift.

    Never invents numbers — only re-slots an already printed purchase digit.
    """
    if not _opening_parked_in_purchase_candidate(item):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        fs = {}
        extra["field_source"] = fs
    try:
        purchase_raw = item.get("purchase_qty")
        if purchase_raw in (None, ""):
            purchase_raw = item.get("receipts_qty")
        purchase = float(purchase_raw)
    except (TypeError, ValueError):
        return False
    item["opening_qty"] = purchase
    fs["opening_qty"] = "printed"
    item["purchase_qty"] = None
    item["receipts_qty"] = None
    fs["purchase_qty"] = "missing"
    fs["receipts_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "OPENING_PARKED_IN_PURCHASE" not in flags:
        flags.append("OPENING_PARKED_IN_PURCHASE")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE OPENING_PARKED_IN_PURCHASE product=%s opening=%s",
        str(item.get("product_name") or "")[:60],
        purchase,
    )
    return True


def _apply_item_pack_free_opening_in_purchase_pass(
    items: Sequence[Dict[str, Any]],
    column_map: Sequence[Dict[str, Any]],
) -> int:
    """Epidemic OPENING→PURCHASE slide on FREE/P.RETURN qty-only grids."""
    if not _opening_in_purchase_repair_enabled():
        return 0
    if not _column_map_item_pack_free_return(column_map):
        return 0
    candidates: List[Dict[str, Any]] = []
    both_filled = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        fs = (
            extra.get("field_source")
            if isinstance(extra.get("field_source"), dict)
            else {}
        )
        open_printed = fs.get("opening_qty") == "printed" and not _qty_is_blank_zero(
            item.get("opening_qty")
        )
        pur_raw = item.get("purchase_qty")
        if pur_raw in (None, ""):
            pur_raw = item.get("receipts_qty")
        pur_printed = (
            fs.get("purchase_qty") == "printed" or fs.get("receipts_qty") == "printed"
        ) and not _qty_is_blank_zero(pur_raw)
        if open_printed and pur_printed:
            both_filled += 1
            continue
        if _opening_parked_in_purchase_candidate(item):
            candidates.append(item)
    # Require systematic shift (≥2 rows) and no genuine open+purchase pairs.
    if both_filled > 0 or len(candidates) < 2:
        return 0
    repaired = 0
    for item in candidates:
        if _repair_opening_parked_in_purchase(item):
            repaired += 1
    if repaired:
        logger.info(
            "VISION_TABLE OPENING_IN_PURCHASE_PASS repaired=%s candidates=%s",
            repaired,
            len(candidates),
        )
    return repaired


def _item_pack_free_sale_in_free_enabled() -> bool:
    """STOCK_VISION_ITEM_PACK_FREE_SALE_IN_FREE — SALE digit under FREE. Default ON."""
    return os.getenv(
        "STOCK_VISION_ITEM_PACK_FREE_SALE_IN_FREE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _cell_blank_or_dash(val: Any) -> bool:
    if val is None:
        return True
    text = str(val).strip()
    if not text or text in {"-", "—", "–", ".", "null", "None"}:
        return True
    return False


def _align_item_pack_free_sale_left_shift_cells(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], int]:
    """Move SALE digit out of free_in when blank FREE/P.RETURN/FREE were collapsed.

    PRODUCT|PACK|OPENING|PURCHASE|FREE|P.RETURN|FREE|SALE|…: Vision often puts the
    SALE qty in the first FREE slot and leaves SALE null. Move the printed digit
    only — never invent SALE/CLOSING.
    """
    if not _item_pack_free_sale_in_free_enabled():
        return list(cells or []), column_count
    if not _column_map_item_pack_free_return(columns):
        return list(cells or []), column_count
    by_canon: Dict[str, int] = {}
    for col in columns:
        if not isinstance(col, dict):
            continue
        canon = str(col.get("canonical") or "")
        if not canon or canon == "ignore":
            continue
        try:
            idx = int(col.get("col_index"))
        except (TypeError, ValueError):
            continue
        by_canon.setdefault(canon, idx)
    free_i = by_canon.get("free_in_qty")
    sale_i = by_canon.get("sales_qty")
    if free_i is None or sale_i is None or sale_i <= free_i:
        return list(cells or []), column_count
    out = list(cells or [])
    while len(out) < max(column_count, sale_i + 1):
        out.append(None)
    if not _cell_blank_or_dash(out[sale_i]) and not _qty_is_blank_zero(out[sale_i]):
        return out, column_count
    free_val = out[free_i]
    if _cell_blank_or_dash(free_val) or not _looks_small_qty(free_val):
        return out, column_count
    if _qty_is_blank_zero(free_val):
        return out, column_count
    # Middle FREE/P.RETURN/FREE must be blank — otherwise free_in is real.
    for mid in range(free_i + 1, sale_i):
        if mid < len(out) and not _cell_blank_or_dash(out[mid]) and not _qty_is_blank_zero(
            out[mid]
        ):
            return out, column_count
    out[sale_i] = free_val
    out[free_i] = None
    logger.info(
        "VISION_TABLE ALIGN_ITEM_PACK_FREE_SALE_IN_FREE free_col=%s sale_col=%s val=%r",
        free_i,
        sale_i,
        free_val,
    )
    return out, column_count


def _sale_parked_in_free_in_candidate(item: Dict[str, Any]) -> bool:
    """SALE blank/0 with a printed free_in qty and blank return chrome."""
    if not isinstance(item, dict):
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get("free_in_qty") != "printed":
        return False
    free_in = extra.get("free_in_qty")
    if _looks_money(free_in) or not _looks_small_qty(free_in) or _qty_is_blank_zero(
        free_in
    ):
        return False
    sq = item.get("sales_qty")
    if not (
        sq is None
        or fs.get("sales_qty") == "missing"
        or _qty_is_blank_zero(sq)
    ):
        return False
    # Real purchase-free rows usually also print P.RETURN / sale-free digits.
    for slot in ("purchase_return_qty", "sales_return_qty", "free_out_qty"):
        val = _item_extra_qty(item, slot, slot.replace("_qty", ""))
        if not _qty_is_blank_zero(val):
            return False
    cq = item.get("closing_qty")
    closing_printed = (
        cq is not None
        and fs.get("closing_qty") == "printed"
        and not _qty_is_blank_zero(cq)
    )
    if closing_printed:
        try:
            oq = float(item.get("opening_qty") or 0)
            rq = float(item.get("receipts_qty") or item.get("purchase_qty") or 0)
            fi = float(free_in)
            close_n = float(cq)
        except (TypeError, ValueError):
            return False
        # Identity with free_in treated as SALE.
        if abs((oq + rq - fi) - close_n) > 0.51:
            return False
    return True


def _repair_sale_parked_in_free_in(item: Dict[str, Any]) -> bool:
    """Move free_in → sales_qty on FREE/P.RETURN grids when SALE was left-shifted."""
    if not _item_pack_free_sale_in_free_enabled():
        return False
    if not _sale_parked_in_free_in_candidate(item):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    try:
        sale = float(extra.get("free_in_qty"))
    except (TypeError, ValueError):
        return False
    item["sales_qty"] = sale
    extra["free_in_qty"] = None
    fs["sales_qty"] = "printed"
    fs["free_in_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "SALE_PARKED_IN_FREE_IN" not in flags:
        flags.append("SALE_PARKED_IN_FREE_IN")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE SALE_PARKED_IN_FREE_IN product=%s sales_qty=%s",
        str(item.get("product_name") or "")[:60],
        sale,
    )
    return True


def _headers_look_like_item_pack_free_return(headers: Sequence[Any]) -> bool:
    blob = " ".join(str(h or "") for h in (headers or [])).upper()
    if not blob or re.search(r"\bVAL(?:UE)?\b", blob):
        return False
    return bool(
        re.search(r"\bOPENING\b", blob)
        and re.search(r"\bPURCHASE\b", blob)
        and re.search(r"\bFREE\b", blob)
        and re.search(r"P\.?\s*RETURN", blob)
        and re.search(r"\bSALE\b", blob)
        and re.search(r"\bCLOSING\b", blob)
    )


def _apply_item_pack_free_sale_in_free_pass(
    items: Sequence[Dict[str, Any]],
    column_map: Sequence[Dict[str, Any]],
) -> int:
    """Move SALE digits out of free_in on ITEM|PACK|…|FREE|P.RETURN|…|SALE grids."""
    if not _item_pack_free_sale_in_free_enabled():
        return 0
    layout_ok = bool(column_map) and _column_map_item_pack_free_return(column_map)
    if not layout_ok:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            if _headers_look_like_item_pack_free_return(
                extra.get("vision_column_headers") or []
            ):
                layout_ok = True
                break
    if not layout_ok:
        return 0
    repaired = 0
    for item in items or []:
        if isinstance(item, dict) and _repair_sale_parked_in_free_in(item):
            repaired += 1
    if repaired:
        logger.info(
            "VISION_TABLE SALE_IN_FREE_PASS repaired=%s",
            repaired,
        )
    return repaired


def _apply_negative_qty_unread_pass(items: Sequence[Dict[str, Any]]) -> None:
    for item in items or []:
        if isinstance(item, dict):
            _repair_negative_core_qty(item)


def _apply_unread_zero_closing_pass(items: Sequence[Dict[str, Any]]) -> None:
    for item in items or []:
        if isinstance(item, dict):
            _repair_unread_zero_closing(item)


def _repair_rate_truncated_zero_row(item: Dict[str, Any]) -> bool:
    """RATE grid: opening VALUE printed but every qty cell is 0 → unread.

    Vision often emits 0 for unread OPENING/ISSUE/CLOSING after peeling RATE,
    which makes identity 0=0 and skips reread. Mark those qty cells missing
    so reconciliation recovery re-reads the printed digits. Never invents a qty.
    """
    if not _rate_truncated_zero_enabled():
        return False
    extra = item.setdefault("extra", {})
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)):
        return False
    if not any(re.search(r"(?i)\bRATE\b", str(h or "")) for h in headers):
        return False
    try:
        rate = extra.get("unit_rate")
        if rate in (None, "") or abs(float(rate)) < 0.001:
            return False
    except (TypeError, ValueError):
        return False
    ov = extra.get("opening_value")
    if ov is None:
        ov = item.get("opening_value")
    try:
        ov_f = float(ov) if ov not in (None, "") else 0.0
    except (TypeError, ValueError):
        ov_f = 0.0
    if ov_f < 1.0:
        return False
    if not _qty_is_blank_zero(item.get("opening_qty")):
        return False
    if not _qty_is_blank_zero(item.get("receipts_qty")):
        return False
    if not _qty_is_blank_zero(item.get("sales_qty")):
        return False
    if not _qty_is_blank_zero(item.get("closing_qty")):
        return False
    fs = extra.setdefault("field_source", {})
    item["opening_qty"] = None
    item["closing_qty"] = None
    if isinstance(fs, dict):
        fs["opening_qty"] = "missing"
        fs["closing_qty"] = "missing"
    flags = list(extra.get("flags") or [])
    if "RATE_TRUNCATED_ZERO_ROW" not in flags:
        flags.append("RATE_TRUNCATED_ZERO_ROW")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE RATE_TRUNCATED_ZERO_ROW product=%s rate=%s "
        "opening_value=%s",
        str(item.get("product_name") or "")[:60],
        rate,
        ov_f,
    )
    return True


def _ssa_qty_value_dump_tail_repair_enabled() -> bool:
    """Re-window Opening..DUMP qty|value from raw cells; drop SEP/AUG/AVG LMS.

    Default ON. STOCK & SALES ANALYSIS sheets print DUMP QTY then month LMS
    (SEP|AUG|AVG). Token-order mapping parks LMS into sales_qty / closing_qty.
    The alternate window is a candidate. Printed cells are not overwritten.
    Kill switch: STOCK_VISION_SSA_QTY_VALUE_DUMP_TAIL=false.
    """
    return True


def _repair_ssa_qty_value_dump_tail_from_raw(item: Dict[str, Any]) -> bool:
    """Re-slot Opening..DUMP from raw numeric cells when identity fails.

    Uses the shared SSA tail selector (drops trailing SEP/AUG/AVG). Never invents
    a digit — only re-windows printed tokens already on the row.
    """
    if not _ssa_qty_value_dump_tail_repair_enabled() or not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    headers = extra.get("vision_column_headers") or []
    header_blob = " ".join(str(h or "") for h in headers).upper()
    layout = str(extra.get("layout") or "")
    # qty|value SSA chrome: VALUE children, ORIC parents, DUMP/SEP LMS, or layout.
    ssa_chrome = bool(
        re.search(r"VALUE", header_blob)
        or re.search(
            r"OPEN(?:ING)?|RECEIPT|ISSUE|CLOSING|\bDUMP\b|\bSEP\b|\bAUG\b|\bAVG\b|\bLMS\b",
            header_blob,
        )
        or layout.startswith("ssa_")
        or extra.get("dump_qty") not in (None, "")
        or extra.get("lms") not in (None, "")
    )
    if not ssa_chrome and not re.search(r"QTY", header_blob):
        return False

    def _f(key: str) -> float:
        try:
            return float(item.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    oq, rq, sq, cq = (
        _f("opening_qty"),
        _f("receipts_qty"),
        _f("sales_qty"),
        _f("closing_qty"),
    )
    identity_ok = abs((oq + rq - sq) - cq) <= 0.51
    hollow = abs(oq) + abs(rq) + abs(sq) + abs(cq) < 0.01
    # Proceed when identity fails, money sits in a qty slot, or the row is an
    # all-zero hollow while raw cells still hold Opening..DUMP digits.
    money_in_qty = any(
        abs(v) >= 1.0 and abs(v - int(v)) > 0.001 for v in (oq, rq, sq, cq)
    )
    if identity_ok and not money_in_qty and not hollow:
        return False

    tokens: List[str] = []
    raw = extra.get("vision_raw_cells")
    if isinstance(raw, (list, tuple)):
        for cell in raw:
            text = str(cell or "").strip().replace(",", "")
            if not text or text in {"-", "—", "–", "--"}:
                if text in {"-", "—", "–", "--"}:
                    tokens.append("-")
                continue
            if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
                tokens.append(text)
    if len(tokens) < 9:
        phys = extra.get("physical_cells")
        if isinstance(phys, dict):
            ordered = []
            for k in sorted(
                phys.keys(),
                key=lambda x: int(x) if str(x).lstrip("-").isdigit() else 999,
            ):
                text = str(phys.get(k) or "").strip().replace(",", "")
                if text in {"-", "—", "–", "--"}:
                    ordered.append("-")
                elif re.fullmatch(r"-?\d+(?:\.\d+)?", text):
                    ordered.append(text)
            if len(ordered) >= len(tokens):
                tokens = ordered
    if len(tokens) < 9:
        return False

    try:
        from services.sales_statement_extractor import (
            _ssa_ori_number,
            _ssa_ori_select_qty_value_tail,
        )
    except Exception:
        return False

    selected = _ssa_ori_select_qty_value_tail(tokens)
    if not selected:
        return False
    tail, _drop_n = selected
    new_oq = _ssa_ori_number(tail[0])
    new_ov = _ssa_ori_number(tail[1])
    new_rq = _ssa_ori_number(tail[2])
    new_rv = _ssa_ori_number(tail[3])
    new_sq = _ssa_ori_number(tail[4])
    new_sv = _ssa_ori_number(tail[5])
    new_cq = _ssa_ori_number(tail[6])
    new_cv = _ssa_ori_number(tail[7])
    new_dump = _ssa_ori_number(tail[8])
    if abs((new_oq + new_rq - new_sq) - new_cq) > 0.51:
        return False
    # Must change something meaningful (avoid no-op / worse money-in-qty).
    if (
        abs(new_oq - oq) <= 0.01
        and abs(new_rq - rq) <= 0.01
        and abs(new_sq - sq) <= 0.01
        and abs(new_cq - cq) <= 0.01
    ):
        return False

    from services.stock_row_classifier import record_candidate

    record_candidate(
        item,
        {
            "opening_qty": float(new_oq),
            "opening_value": float(new_ov),
            "receipts_qty": float(new_rq),
            "receipts_value": float(new_rv),
            "sales_qty": float(new_sq),
            "sales_value": float(new_sv),
            "closing_qty": float(new_cq),
            "closing_value": float(new_cv),
            "extra.dump_qty": float(new_dump),
        },
        "ssa_qty_value_dump_tail",
        "printed_opening_dump_window",
    )
    logger.info(
        "VISION_TABLE SSA_QTY_VALUE_DUMP_TAIL_CANDIDATE product=%s "
        "sales %s→%s closing %s→%s dump=%s",
        str(item.get("product_name") or "")[:60],
        sq,
        new_sq,
        cq,
        new_cq,
        new_dump,
    )
    return True


def _qty_value_pair_shift_enabled() -> bool:
    """Re-slot ISSUE/CLOSING when a blank receipt-value cell slid the pairs left.

    Default ON — fires only when printed digits already satisfy
    opening + receipt − sales = closing. Never invents a number.
    """
    return os.getenv(
        "STOCK_VISION_QTY_VALUE_PAIR_SHIFT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _printed_float(item: Dict[str, Any], field: str) -> Optional[float]:
    """Printed number for a canonical field, or None when the cell was empty."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get(field) != "printed":
        return None
    key = _TOP_LEVEL_QTY.get(field) or _EXTRA_FIELDS.get(field) or field
    raw = item.get(key)
    if raw is None:
        raw = extra.get(key)
    if raw is None and key != field:
        raw = item.get(field)
        if raw is None:
            raw = extra.get(field)
    try:
        if raw is None or raw == "":
            return None
        return float(raw)
    except (TypeError, ValueError):
        return None


def _has_paisa(val: Optional[float]) -> bool:
    if val is None:
        return False
    return abs(val) >= 1.0 and abs(val - int(val)) > 0.001


def _is_whole_qty(val: Optional[float]) -> bool:
    if val is None:
        return False
    return val >= -0.001 and abs(val - int(val)) <= 0.001


def _dropped_pair_value_shift_enabled() -> bool:
    """STOCK_VISION_DROPPED_PAIR_VALUE_SHIFT — blank PURCV/SALEV left-shift repair.

    Default ON. When Vision drops a blank pair-value cell (0.00), SALE qty lands
    under PURCV and money under SALE, with manufacturer text under STOCKV.
    Kill switch: STOCK_VISION_DROPPED_PAIR_VALUE_SHIFT=false.
    """
    return os.getenv(
        "STOCK_VISION_DROPPED_PAIR_VALUE_SHIFT", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _cell_text_is_manufacturer(text: Any) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if parse_number(s, allow_internal_spaces=True) is not None and not re.search(
        r"[A-Za-z]{3,}", s
    ):
        return False
    return bool(
        re.search(
            r"(?i)HIMALAYA|DRUG|WELLNESS|MANUFACTUR|DIVISION|COMPANY|OTX|ZEAL|ZANDRA",
            s,
        )
    )


def _canon_col_index(columns: Sequence[Dict[str, Any]], canon: str) -> Optional[int]:
    for c in columns:
        if isinstance(c, dict) and c.get("canonical") == canon:
            try:
                return int(c["col_index"])
            except (TypeError, ValueError, KeyError):
                return None
    return None


def _insert_missing_sales_value_enabled() -> bool:
    """When Vision drops Sales Value from headers but keeps it in row cells.

    Default ON. Group Wise / OpValue grids often emit
    …|Sales|Sales|Cl.Stock|Cl.Value while rows still carry
    …|sales_qty|free|sales_value|closing_qty|closing_value. Truncating to
    header width parks sales money under closing. Kill switch: false.
    """
    return os.getenv(
        "STOCK_VISION_INSERT_MISSING_SALES_VALUE", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _insert_missing_sales_value_column(
    columns: List[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    column_count: int,
    errors: List[str],
) -> Tuple[List[Dict[str, Any]], int]:
    """Insert sales_value before closing when rows are one cell wider.

    Does not invent digits — only renames/shifts header slots so the printed
    sales-value cell is no longer truncated or mapped to closing_qty.
    """
    if not _insert_missing_sales_value_enabled():
        return columns, column_count
    if not columns or column_count < 6:
        return columns, column_count

    canons = {
        str(c.get("canonical"))
        for c in columns
        if isinstance(c, dict) and c.get("canonical") not in {None, "ignore"}
    }
    if "sales_value" in canons:
        return columns, column_count
    if not {"sales_qty", "closing_qty", "closing_value"}.issubset(canons):
        return columns, column_count
    if "opening_value" not in canons and "purchase_value" not in canons:
        return columns, column_count

    cq_i = _canon_col_index(columns, "closing_qty")
    cv_i = _canon_col_index(columns, "closing_value")
    sq_i = _canon_col_index(columns, "sales_qty")
    fo_i = _canon_col_index(columns, "free_out_qty")
    oq_i = _canon_col_index(columns, "opening_qty")
    pq_i = _canon_col_index(columns, "purchase_qty")
    if cq_i is None or cv_i is None or sq_i is None:
        return columns, column_count
    if cv_i != cq_i + 1:
        return columns, column_count
    # Sales Free (or Sales Qty) must sit immediately before the mislabeled Cl.Stock.
    if fo_i is not None:
        if fo_i != cq_i - 1:
            return columns, column_count
    elif sq_i != cq_i - 1:
        return columns, column_count

    checked = 0
    votes = 0
    for row in rows or []:
        if not isinstance(row, dict) or row.get("is_total_row"):
            continue
        cells = list(row.get("cells") or [])
        if len(cells) < cq_i + 3:
            continue
        sv_n = parse_number(cells[cq_i], allow_internal_spaces=True)
        clq_n = parse_number(cells[cq_i + 1], allow_internal_spaces=True)
        clv_n = parse_number(cells[cq_i + 2], allow_internal_spaces=True)
        if sv_n is None or clq_n is None or clv_n is None:
            continue
        checked += 1
        sale_money_ok = (
            abs(sv_n) < 0.001
            or _has_paisa(sv_n)
            or (not _is_whole_qty(sv_n) and abs(sv_n) >= 1.0)
        )
        close_qty_ok = abs(clq_n) < 0.001 or _is_whole_qty(clq_n)
        close_val_ok = (
            abs(clv_n) < 0.001
            or _has_paisa(clv_n)
            or (not _is_whole_qty(clv_n) and abs(clv_n) >= 1.0)
        )
        if not (sale_money_ok and close_qty_ok and close_val_ok):
            continue
        # Prefer identity when opening/purchase/sales qty cells are readable.
        if oq_i is not None and pq_i is not None and sq_i is not None:
            oq = parse_number(cells[oq_i], allow_internal_spaces=True)
            pq = parse_number(cells[pq_i], allow_internal_spaces=True)
            sq = parse_number(cells[sq_i], allow_internal_spaces=True)
            if oq is not None and pq is not None and sq is not None:
                if abs((float(oq) + float(pq) - float(sq)) - float(clq_n)) > 0.51:
                    continue
        votes += 1

    if checked < 2 or votes < max(2, (checked + 1) // 2):
        return columns, column_count

    widened: List[Dict[str, Any]] = []
    for col in columns:
        if not isinstance(col, dict):
            continue
        entry = dict(col)
        try:
            idx = int(entry.get("col_index"))
        except (TypeError, ValueError):
            widened.append(entry)
            continue
        if idx >= cq_i:
            entry["col_index"] = idx + 1
        widened.append(entry)
    widened.append(
        {
            "col_index": cq_i,
            "header_text": "Sales Value",
            "canonical": "sales_value",
            "group": "sales",
            "is_value": True,
            "confidence": 0.91,
            "reason": "insert_missing_sales_value",
        }
    )
    widened.sort(
        key=lambda c: int(c.get("col_index") or 0) if isinstance(c, dict) else 0
    )
    new_count = max(int(column_count or 0) + 1, cq_i + 3)
    errors.append("INSERT_MISSING_SALES_VALUE")
    logger.info(
        "VISION_TABLE INSERT_MISSING_SALES_VALUE at_col=%s "
        "column_count %s->%s votes=%s/%s",
        cq_i,
        column_count,
        new_count,
        votes,
        checked,
    )
    return widened, new_count


def _repair_cells_dropped_pair_value_shift(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
) -> Tuple[List[Any], bool]:
    """Insert a blank at PURCV when Vision dropped 0.00 and left-shifted SALE+.

    Operates on printed cell strings only — never invents quantity digits.
    """
    if not _dropped_pair_value_shift_enabled():
        return cells, False
    pv_i = _canon_col_index(columns, "purchase_value")
    sq_i = _canon_col_index(columns, "sales_qty")
    sv_i = _canon_col_index(columns, "sales_value")
    cq_i = _canon_col_index(columns, "closing_qty")
    cv_i = _canon_col_index(columns, "closing_value")
    if None in (pv_i, sq_i, sv_i, cq_i, cv_i):
        return cells, False
    if not (pv_i + 1 == sq_i == sv_i - 1 and sv_i + 1 == cq_i and cq_i + 1 == cv_i):
        # Require contiguous PURCV|SALE|SALEV|STOCK|STOCKV.
        if not (pv_i < sq_i < sv_i < cq_i < cv_i):
            return cells, False
    out = list(cells)
    if len(out) < cv_i + 1:
        out = out + [None] * (cv_i + 1 - len(out))
    pv_raw, sq_raw, sv_raw, cq_raw, cv_raw = (
        out[pv_i],
        out[sq_i],
        out[sv_i],
        out[cq_i],
        out[cv_i],
    )
    pv_n = parse_number(pv_raw, allow_internal_spaces=True)
    sq_n = parse_number(sq_raw, allow_internal_spaces=True)
    sv_n = parse_number(sv_raw, allow_internal_spaces=True)
    cq_n = parse_number(cq_raw, allow_internal_spaces=True)
    if pv_n is None or sq_n is None or sv_n is None or cq_n is None:
        return cells, False
    mfr_in_stockv = _cell_text_is_manufacturer(cv_raw)
    if not (
        _is_whole_qty(pv_n)
        and _has_paisa(sq_n)
        and _is_whole_qty(sv_n)
        and _has_paisa(cq_n)
        and (mfr_in_stockv or cv_raw is None or str(cv_raw).strip() == "")
    ):
        return cells, False
    # Insert blank PURCV; shift SALE..STOCKV one right; keep manufacturer if present.
    shifted = out[:pv_i] + [None] + out[pv_i:]
    if len(shifted) > column_count:
        # Prefer keeping manufacturer on the last header slot when present.
        if mfr_in_stockv and column_count > 0:
            shifted[column_count - 1] = cv_raw
        shifted = shifted[:column_count]
    elif len(shifted) < column_count:
        shifted = shifted + [None] * (column_count - len(shifted))
    logger.info(
        "VISION_TABLE DROPPED_PAIR_VALUE_SHIFT cells "
        "purcv_was=%r sale_was=%r salev_was=%r stock_was=%r",
        pv_raw,
        sq_raw,
        sv_raw,
        cq_raw,
    )
    return shifted, True


def _collapsed_sale_into_closing_enabled() -> bool:
    """STOCK_VISION_COLLAPSED_SALE_INTO_CLOSING — SALE|SALEV dropped into STOCK.

    Default ON. When Vision emits SALE=0 and parks sale money under STOCKV
    (unit rate vs opening fails), recover SALE/SALEV from those printed cells
    and derive closing_value from opening unit rate. Kill switch:
    STOCK_VISION_COLLAPSED_SALE_INTO_CLOSING=false.
    """
    return os.getenv(
        "STOCK_VISION_COLLAPSED_SALE_INTO_CLOSING", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _repair_collapsed_sale_into_closing(item: Dict[str, Any]) -> bool:
    """Recover SALE|SALEV when Vision zeroed them and left sale money in STOCKV.

    Signal: sales≈0, closing_qty whole, closing_value money, but
    closing_value/closing_qty disagrees with opening unit rate (so STOCKV is
    really SALEV). SALE qty equals the printed STOCK digit Vision kept.
    closing_value is then derived from opening rate × closing_qty (closing
    money cell was the mis-parked sale value, not a printed closing amount).
    Never invents the sale qty digit — only reuses the printed STOCK digit.
    """
    if not _collapsed_sale_into_closing_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})

    # Guard: table with explicit separate SALE-QTY and CL-STOCK column headers.
    # When the SALE cell is empty but the CL-STOCK cell has data, the closing
    # values are genuine — empty sale columns mean no sales, not a collapse.
    _hdrs = extra.get("vision_column_headers") or []
    _pcells = extra.get("physical_cells") or {}
    if isinstance(_hdrs, list) and isinstance(_pcells, dict) and len(_hdrs) >= 8:
        _sq_idx = _cq_idx = None
        for _i, _h in enumerate(_hdrs):
            _hu = (_h or "").upper().strip()
            if _sq_idx is None and re.search(
                r"\bSALE\s*(QTY|QUANTITY)\b", _hu
            ):
                _sq_idx = _i
            if _cq_idx is None and re.search(
                r"\b(CL|CLOSING)\s*(STOCK|STK|QTY|QUANTITY)\b", _hu
            ):
                _cq_idx = _i
        if (
            _sq_idx is not None
            and _cq_idx is not None
            and _sq_idx != _cq_idx
        ):
            _sale_cell = (_pcells.get(str(_sq_idx)) or "").strip()
            _cl_cell = (_pcells.get(str(_cq_idx)) or "").strip()
            if not _sale_cell and _cl_cell:
                return False
    if not isinstance(fs, dict):
        return False
    oq = _printed_float(item, "opening_qty")
    ov = _printed_float(item, "opening_value")
    sq = _printed_float(item, "sales_qty")
    sv = _printed_float(item, "sales_value")
    cq = _printed_float(item, "closing_qty")
    cv = _printed_float(item, "closing_value")
    if oq is None or ov is None or cq is None or cv is None:
        return False
    pq = _printed_float(item, "purchase_qty") or 0.0
    if oq <= 0.001 or cq <= 0.001:
        return False
    # Never copy Closing Qty -> Sales Qty when doing so makes stock identity
    # (opening + purchase - sales = closing) worse than leaving Sales = 0.
    cur_diff = abs((float(oq) + float(pq)) - float(cq))
    collapsed_diff = abs((float(oq) + float(pq) - float(cq)) - float(cq))
    if collapsed_diff > cur_diff + 0.51:
        return False
    if not _is_whole_qty(oq) or not _is_whole_qty(cq):
        return False
    if not _has_paisa(ov) or not _has_paisa(cv):
        return False
    # Sale must look empty / zeroed.
    sale_empty = sq is None or abs(sq) <= 0.001
    salev_empty = sv is None or abs(sv) <= 0.001
    if not (sale_empty and salev_empty):
        return False
    rate = float(ov) / float(oq)
    if rate <= 0.001:
        return False
    # #29557: with receipts printed, O + R == C means the row already balances
    # with zero sales — a rate gap there is an old opening price, not a
    # collapsed sale (CYSTONE 1 + 28 = 29, LUKOL 1 + 56 = 57).
    rq = _printed_float(item, "receipts_qty")
    if rq is None:
        rq = _printed_float(item, "purchase_qty")
    if rq is not None and rq > 0.001 and abs(float(oq) + float(rq) - float(cq)) <= 0.001:
        return False
    implied = float(cv) / float(cq)
    # STOCKV disagrees with opening unit rate → it is sale money, not closing.
    if abs(implied - rate) / rate <= 0.05:
        return False
    new_sale = float(cq)
    new_salev = float(cv)
    new_clv = round(rate * float(cq), 2)
    item["sales_qty"] = new_sale
    item["sales_value"] = new_salev
    item["closing_value"] = new_clv
    fs["sales_qty"] = "printed"
    fs["sales_value"] = "printed"
    fs["closing_qty"] = "printed"
    fs["closing_value"] = "derived"
    flags = list(extra.get("flags") or [])
    if "COLLAPSED_SALE_INTO_CLOSING" not in flags:
        flags.append("COLLAPSED_SALE_INTO_CLOSING")
    extra["flags"] = flags
    extra["collapsed_sale_into_closing"] = {
        "sale_qty": new_sale,
        "sale_value": new_salev,
        "derived_closing_value": new_clv,
        "opening_rate": round(rate, 6),
    }
    logger.info(
        "VISION_TABLE COLLAPSED_SALE_INTO_CLOSING product=%s "
        "sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s "
        "rate=%s",
        str(item.get("product_name") or "")[:60],
        new_sale,
        new_salev,
        cq,
        new_clv,
        round(rate, 4),
    )
    return True


def _repair_dropped_pair_value_left_shift(item: Dict[str, Any]) -> bool:
    """Field-level fallback when PURCV blank was dropped (money under sales_qty).

    Does not require identity balance — printed closing may disagree with
    opening+purchase-sales. Only re-slots already printed numbers.
    """
    if not _dropped_pair_value_shift_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    oq = _printed_float(item, "opening_qty")
    ov = _printed_float(item, "opening_value")
    rq = _printed_float(item, "purchase_qty")
    if rq is None:
        rq = _printed_float(item, "receipts_qty")
    pv = _printed_float(item, "purchase_value")
    sq = _printed_float(item, "sales_qty")
    sv = _printed_float(item, "sales_value")
    cq = _printed_float(item, "closing_qty")
    cv = _printed_float(item, "closing_value")
    if oq is None or pv is None or sq is None or sv is None:
        return False
    # Already balanced with money in the right places — leave alone.
    if (
        cq is not None
        and not _has_paisa(sq)
        and _has_paisa(sv)
        and abs((oq + (rq or 0.0) - sq) - cq) <= 0.51
    ):
        return False
    # Pre-paisa: purchase_value=sale qty, sales_qty=money, sales_value=close qty,
    # closing_qty=money, closing_value missing.
    pre = (
        _is_whole_qty(pv)
        and _has_paisa(sq)
        and _is_whole_qty(sv)
        and cq is not None
        and _has_paisa(cq)
        and cv is None
    )
    # Post-paisa: closing money already parked in closing_value, qty cleared.
    post = (
        _is_whole_qty(pv)
        and _has_paisa(sq)
        and _is_whole_qty(sv)
        and (cq is None or abs(cq) <= 0.001)
        and cv is not None
        and _has_paisa(cv)
    )
    if not (pre or post):
        return False
    # Prefer paired opening value present (OPSTK/OPV grids).
    if ov is not None and not (_has_paisa(ov) or ov == 0):
        if ov > 0 and _is_whole_qty(ov) and ov < 20:
            # Tiny whole "opening value" is suspicious; still allow shift.
            pass

    new_sales = float(pv)
    new_sales_value = float(sq)
    new_close = float(sv)
    new_close_value = float(cq) if pre else float(cv)  # type: ignore[arg-type]

    item["sales_qty"] = new_sales
    item["sales_value"] = new_sales_value
    item["closing_qty"] = new_close
    item["closing_value"] = new_close_value
    extra["purchase_value"] = None
    fs["sales_qty"] = "printed"
    fs["sales_value"] = "printed"
    fs["closing_qty"] = "printed"
    fs["closing_value"] = "printed"
    fs["purchase_value"] = "missing"
    flags = list(extra.get("flags") or [])
    if "DROPPED_PAIR_VALUE_SHIFT" not in flags:
        flags.append("DROPPED_PAIR_VALUE_SHIFT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE DROPPED_PAIR_VALUE_SHIFT product=%s "
        "sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        new_sales,
        new_sales_value,
        new_close,
        new_close_value,
    )
    return True


def _repair_qty_value_pair_left_shift(item: Dict[str, Any]) -> bool:
    """Re-slot qty/value when receipt VALUE absorbed the next qty column.

    Layout OPENING|VALUE|RECEIPT|VALUE|ISSUE|VALUE|CLOSING|VALUE. A blank
    receipt-value cell makes Vision place:
      receipt value ← issue qty, issue qty ← issue value,
      issue value ← closing qty, closing qty ← closing value.
    Zero-sale rows instead park closing qty in sales_value and closing value
    in closing_qty. Move printed numbers only when
    opening + receipt − sales = closing. Never invents a digit.
    """
    if not _qty_value_pair_shift_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    oq = _printed_float(item, "opening_qty")
    if oq is None:
        return False
    rq = _printed_float(item, "purchase_qty")
    if rq is None:
        rq = _printed_float(item, "receipts_qty") or 0.0
    pv = _printed_float(item, "purchase_value")
    sq = _printed_float(item, "sales_qty")
    sv = _printed_float(item, "sales_value")
    cq = _printed_float(item, "closing_qty")
    cv = _printed_float(item, "closing_value")

    # Current assignment already balances — do not reshuffle.
    if (
        sq is not None
        and cq is not None
        and abs((oq + rq - sq) - cq) <= 0.51
    ):
        return False

    new_sales: Optional[float] = None
    new_sales_value: Optional[float] = None
    new_close: Optional[float] = None
    new_close_value: Optional[float] = None
    clear_purchase_value = False
    dump: Optional[float] = None

    # Receipt VALUE holds issue qty; following cells are each one slot left.
    if (
        pv is not None
        and _is_whole_qty(pv)
        and pv > 0.001
        and _has_paisa(sq)
        and _is_whole_qty(sv)
        and sv is not None
        and abs((oq + rq - pv) - sv) <= 0.51
        and _has_paisa(cq)
    ):
        new_sales = pv
        new_sales_value = sq
        new_close = sv
        new_close_value = cq
        clear_purchase_value = True
        if _is_whole_qty(cv):
            dump = cv
    elif (
        pv is not None
        and _is_whole_qty(pv)
        and pv > 0.001
        and _has_paisa(sq)
        and sv is None
        and _is_whole_qty(cq)
        and abs((oq + rq - pv) - float(cq)) <= 0.51
    ):
        # Closing qty stayed put (often 0); issue value slid into sales qty.
        new_sales = pv
        new_sales_value = sq
        new_close = cq
        new_close_value = None
        clear_purchase_value = True
    elif (
        (sq is None or abs(sq) <= 0.001)
        and _is_whole_qty(sv)
        and _has_paisa(cq)
        and abs((oq + rq) - float(sv)) <= 0.51
        and (cv is None or _is_whole_qty(cv))
    ):
        # Blank issue value: closing qty sits in sales_value, money in closing_qty.
        new_sales = 0.0 if sq is not None else None
        new_sales_value = None
        new_close = sv
        new_close_value = cq
        if _is_whole_qty(cv):
            dump = cv
    else:
        return False

    logger.info(
        "VISION_TABLE QTY_VALUE_PAIR_SHIFT product=%s "
        "sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        new_sales,
        new_sales_value,
        new_close,
        new_close_value,
    )
    if new_sales is None:
        item["sales_qty"] = None
        fs["sales_qty"] = "missing"
    else:
        item["sales_qty"] = float(new_sales)
        fs["sales_qty"] = "printed"
    if new_sales_value is None:
        item["sales_value"] = None
        fs["sales_value"] = "missing"
    else:
        item["sales_value"] = float(new_sales_value)
        fs["sales_value"] = "printed"
    if new_close is None:
        item["closing_qty"] = None
        fs["closing_qty"] = "missing"
    else:
        item["closing_qty"] = float(new_close)
        fs["closing_qty"] = "printed"
    if new_close_value is None:
        item["closing_value"] = None
        fs["closing_value"] = "missing"
    else:
        item["closing_value"] = float(new_close_value)
        fs["closing_value"] = "printed"
    if clear_purchase_value:
        extra["purchase_value"] = None
        extra["receipts_value"] = None
        item["receipts_value"] = None
        fs["purchase_value"] = "missing"
        fs["receipts_value"] = "missing"
    if dump is not None:
        extra["dump_qty"] = float(dump)
        fs["dump_qty"] = "printed"
    flags = list(extra.get("flags") or [])
    if "QTY_VALUE_PAIR_SHIFT" not in flags:
        flags.append("QTY_VALUE_PAIR_SHIFT")
    extra["flags"] = flags
    return True


def _issue_value_left_shift_enabled() -> bool:
    """Re-slot ISSUE value / CLOSING qty / CLOSING value after a dropped issue qty.

    Default ON. Moves printed numbers only. Does not fill the missing issue qty.
    """
    return os.getenv(
        "STOCK_VISION_ISSUE_VALUE_SHIFT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _repair_issue_value_left_shift(item: Dict[str, Any]) -> bool:
    """Issue qty cell was dropped, so the next three numbers sit one column left.

    ISSUE holds the sales value (paisa), VALUE holds the closing qty (whole),
    CLOSING holds the closing value (paisa), and the last VALUE cell is empty.
    Move those printed numbers back. The missing issue qty stays missing.
    """
    if not _issue_value_left_shift_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    sq = _printed_float(item, "sales_qty")
    sv = _printed_float(item, "sales_value")
    if not _has_paisa(sq) or not _is_whole_qty(sv) or sv is None or sv < -0.001:
        return False
    cq = _printed_float(item, "closing_qty")
    cv = _printed_float(item, "closing_value")
    if _has_paisa(cq):
        close_money = cq
    elif cq is None and _has_paisa(cv):
        close_money = cv
    else:
        return False
    oq = _printed_float(item, "opening_qty")
    if oq is None:
        oq = 0.0
    rq = _printed_float(item, "purchase_qty")
    if rq is None:
        rq = _printed_float(item, "receipts_qty") or 0.0
    # A real issue qty cannot exceed opening + receipt.
    if (oq + rq - float(sq)) >= -0.51:
        return False
    # The whole number parked in sales value must fit as a closing qty.
    if float(sv) - (oq + rq) > 0.51:
        return False
    logger.info(
        "VISION_TABLE ISSUE_VALUE_LEFT_SHIFT product=%s "
        "sales_value=%s closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        sq,
        sv,
        close_money,
    )
    item["sales_qty"] = None
    fs["sales_qty"] = "missing"
    item["sales_value"] = float(sq)
    fs["sales_value"] = "printed"
    item["closing_qty"] = float(sv)
    fs["closing_qty"] = "printed"
    item["closing_value"] = float(close_money)
    fs["closing_value"] = "printed"
    flags = list(extra.get("flags") or [])
    if "ISSUE_VALUE_LEFT_SHIFT" not in flags:
        flags.append("ISSUE_VALUE_LEFT_SHIFT")
    extra["flags"] = flags
    return True


def _apply_issue_value_left_shift_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_issue_value_left_shift(item):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE ISSUE_VALUE_LEFT_SHIFT_PASS fixed=%s", fixed)
    return fixed


def _closing_pair_unswap_enabled() -> bool:
    """Put a whole qty back in closing_qty when it landed in closing_value.

    Default ON. Moves the two printed closing numbers only; never invents one.
    """
    return os.getenv(
        "STOCK_VISION_CLOSING_PAIR_UNSWAP", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _repair_closing_pair_interchanged(item: Dict[str, Any]) -> bool:
    """Swap closing_qty and closing_value when those two cells are reversed.

    Fires when closing_qty is a rupee amount and closing_value is a whole
    quantity that is the printed closing qty (opening + receipt − sales, or
    the same rate as opening). Does not touch other columns.
    """
    if not _closing_pair_unswap_enabled():
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    cq = _printed_float(item, "closing_qty")
    cv = _printed_float(item, "closing_value")
    if cq is None or cv is None:
        return False
    if not _has_paisa(cq) or not _is_whole_qty(cv) or abs(cv) < 0.001:
        return False
    oq = _printed_float(item, "opening_qty")
    if oq is None:
        oq = 0.0
    rq = _printed_float(item, "purchase_qty")
    if rq is None:
        rq = _printed_float(item, "receipts_qty") or 0.0
    sq = _printed_float(item, "sales_qty")
    if sq is None:
        sq = 0.0
    # Fractional closing that already balances stays put.
    if abs((oq + rq - sq) - cq) <= 0.51:
        return False
    identity = abs((oq + rq - sq) - cv) <= 0.51
    rate_ok = False
    ov = _printed_float(item, "opening_value")
    if ov is None:
        try:
            raw_ov = item.get("opening_value")
            if raw_ov is None:
                raw_ov = extra.get("opening_value")
            ov = float(raw_ov) if raw_ov not in (None, "") else None
        except (TypeError, ValueError):
            ov = None
    if ov is not None and abs(oq) > 0.001:
        expected_money = (ov / oq) * cv
        tol = max(0.51, abs(cq) * 0.02)
        if abs(expected_money - cq) <= tol:
            rate_ok = True
    if not identity and not rate_ok:
        return False
    logger.info(
        "VISION_TABLE CLOSING_PAIR_UNSWAP product=%s "
        "closing_qty=%s closing_value=%s",
        str(item.get("product_name") or "")[:60],
        cv,
        cq,
    )
    item["closing_qty"] = float(cv)
    item["closing_value"] = float(cq)
    fs["closing_qty"] = "printed"
    fs["closing_value"] = "printed"
    flags = list(extra.get("flags") or [])
    if "CLOSING_PAIR_UNSWAP" not in flags:
        flags.append("CLOSING_PAIR_UNSWAP")
    extra["flags"] = flags
    return True


def _apply_closing_pair_unswap_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_closing_pair_interchanged(item):
            fixed += 1
    if fixed:
        logger.info("VISION_TABLE CLOSING_PAIR_UNSWAP_PASS fixed=%s", fixed)
    return fixed


def _tot_qty_value_header_shift_enabled() -> bool:
    """Re-slot Tot Sales/Tot Closing when a phantom branch header shifted money.

    Default ON — only moves printed cells under Tot Sales / Tot Closing /
    Stock Value headers. Never invents a digit.
    """
    return os.getenv(
        "STOCK_VISION_TOT_QTY_VALUE_SHIFT", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _physical_cell_list(item: Dict[str, Any]) -> List[Any]:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    phys = extra.get("physical_cells")
    if isinstance(phys, dict) and phys:
        idxs: List[int] = []
        for k in phys:
            try:
                idxs.append(int(k))
            except (TypeError, ValueError):
                continue
        if not idxs:
            return []
        n = max(idxs) + 1
        return [phys.get(str(i), phys.get(i)) for i in range(n)]
    raw = extra.get("vision_raw_cells")
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


def _header_index_matching(
    headers: Sequence[Any],
    *needles: str,
) -> Optional[int]:
    want = {normalize_header(n) for n in needles if n}
    for i, h in enumerate(headers or []):
        if normalize_header(h) in want:
            return i
    return None


def _cell_looks_empty_or_zero(raw: Any) -> bool:
    if raw is None:
        return True
    text = str(raw).strip()
    if text in {"", "-", "—", "–", "null"}:
        return True
    parsed = parse_number(raw)
    return parsed is not None and abs(parsed) <= 0.001


def _repair_tot_qty_value_header_shift(item: Dict[str, Any]) -> bool:
    """When Tot Closing/Tot Sales cells hold money, take the previous qty cell.

    Wide branch-sales sheets print Tot Sales then Sales Value, Tot Closing
    then Stock Value. An extra branch header (Pharmacy, a city) shifts those
    pairs one slot left so Stock Value lands in Tot Closing. Re-slot the
    printed cells only — never compute a replacement.
    """
    if not _tot_qty_value_header_shift_enabled():
        return False
    extra = item.setdefault("extra", {})
    headers = extra.get("vision_column_headers") or []
    if not isinstance(headers, (list, tuple)) or not headers:
        return False
    cells = _physical_cell_list(item)
    if not cells:
        return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    changed = False

    tot_sales_i = _header_index_matching(
        headers, "tot sales", "total sales", "tot sale", "total sale"
    )
    if tot_sales_i is not None and 0 < tot_sales_i < len(cells):
        tot_raw = cells[tot_sales_i]
        prev_raw = cells[tot_sales_i - 1]
        if _looks_money(tot_raw, raw_text=str(tot_raw) if tot_raw is not None else None):
            prev_n = parse_number(prev_raw)
            tot_n = parse_number(tot_raw)
            if (
                prev_n is not None
                and tot_n is not None
                and _looks_small_qty(prev_n)
            ):
                item["sales_qty"] = float(prev_n)
                item["sales_value"] = float(tot_n)
                fs["sales_qty"] = "printed"
                fs["sales_value"] = "printed"
                changed = True
                logger.info(
                    "VISION_TABLE TOT_QTY_VALUE_HEADER_SHIFT product=%s "
                    "sales_qty=%s sales_value=%s",
                    str(item.get("product_name") or "")[:60],
                    item["sales_qty"],
                    item["sales_value"],
                )

    tot_close_i = _header_index_matching(
        headers,
        "tot closing",
        "total closing",
        "tot close",
        "total close",
        "tot cl",
    )
    stock_val_i = _header_index_matching(
        headers, "stock value", "stk value", "stk val", "stock val"
    )
    if tot_close_i is not None and 0 < tot_close_i < len(cells):
        tot_raw = cells[tot_close_i]
        prev_raw = cells[tot_close_i - 1]
        stock_raw = (
            cells[stock_val_i]
            if stock_val_i is not None and 0 <= stock_val_i < len(cells)
            else None
        )
        if _looks_money(
            tot_raw, raw_text=str(tot_raw) if tot_raw is not None else None
        ) and (
            stock_val_i is None
            or _cell_looks_empty_or_zero(stock_raw)
        ):
            prev_n = parse_number(prev_raw)
            tot_n = parse_number(tot_raw)
            if (
                prev_n is not None
                and tot_n is not None
                and _looks_small_qty(prev_n)
            ):
                item["closing_qty"] = float(prev_n)
                item["closing_value"] = float(tot_n)
                fs["closing_qty"] = "printed"
                fs["closing_value"] = "printed"
                changed = True
                logger.info(
                    "VISION_TABLE TOT_QTY_VALUE_HEADER_SHIFT product=%s "
                    "closing_qty=%s closing_value=%s",
                    str(item.get("product_name") or "")[:60],
                    item["closing_qty"],
                    item["closing_value"],
                )

    if changed:
        flags = list(extra.get("flags") or [])
        if "TOT_QTY_VALUE_HEADER_SHIFT" not in flags:
            flags.append("TOT_QTY_VALUE_HEADER_SHIFT")
        extra["flags"] = flags
    return changed


def _apply_tot_qty_value_header_shift_pass(
    line_items: Optional[Sequence[Dict[str, Any]]],
) -> int:
    fixed = 0
    for item in line_items or []:
        if isinstance(item, dict) and _repair_tot_qty_value_header_shift(item):
            fixed += 1
    if fixed:
        logger.info(
            "VISION_TABLE TOT_QTY_VALUE_HEADER_SHIFT_PASS fixed=%s",
            fixed,
        )
    return fixed


def _repair_missing_pair_null_shift(item: Dict[str, Any]) -> bool:
    """Reassign trailing fields when a blank ISSUE/VALUE cell was dropped.

    Pattern after a pack-column shift: sales_value holds closing_qty (small int),
    closing_qty holds closing_value (money), closing_value holds dump (small int).
    Move printed numbers right by one field; set sales_value to 0 (blank). Does
    not invent new digits — only re-slots already printed numbers.
    """
    if not _cell_layout_repair_enabled():
        return False
    # Opening|Primary|Closing with Year|Month has no value pair. A closing
    # qty of 500 or more is still a qty.
    if _row_is_zl_year_month_qty(item):
        return False
    extra = item.setdefault("extra", {})
    sq = item.get("sales_qty")
    sv = item.get("sales_value")
    cq = item.get("closing_qty")
    cv = item.get("closing_value")
    oq = item.get("opening_qty")
    rq = item.get("receipts_qty")
    if not (
        (sq is None or float(sq or 0) == 0)
        and _looks_small_qty(sv)
        and _looks_money(cq)
        and _looks_small_qty(cv)
    ):
        return False
    try:
        opening = float(oq or 0) + float(rq or 0)
        # Identity: opening+receipts - 0 sales ≈ the value parked in sales_value.
        if abs(opening - float(sv)) > 0.51 and float(sv) != 0:
            # Still allow when dump-like trailing pattern is strong.
            if not (_looks_money(cq) and _looks_small_qty(cv)):
                return False
    except (TypeError, ValueError):
        return False

    dump = cv
    item["closing_value"] = float(cq)
    item["closing_qty"] = float(sv)
    item["sales_value"] = 0.0
    # sales_qty stays 0/None
    extra["dump_qty"] = float(dump) if dump is not None else extra.get("dump_qty")
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        fs["sales_value"] = "missing"
        fs["closing_qty"] = "printed"
        fs["closing_value"] = "printed"
        fs["dump_qty"] = "printed"
    flags = list(extra.get("flags") or [])
    if "MISSING_PAIR_NULL_SHIFT" not in flags:
        flags.append("MISSING_PAIR_NULL_SHIFT")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE MISSING_PAIR_NULL_SHIFT product=%s "
        "sales_value=%s closing_qty=%s closing_value=%s dump=%s",
        str(item.get("product_name") or "")[:60],
        sv,
        cq,
        item.get("closing_value"),
        dump,
    )
    return True


def _iter_vision_row_cell_texts(row: Dict[str, Any]) -> List[str]:
    """Flatten printed cell texts from a Vision line/total row."""
    texts: List[str] = []
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    raw = extra.get("vision_raw_cells") if isinstance(extra, dict) else None
    if isinstance(raw, (list, tuple)):
        for cell in raw:
            if cell is None:
                continue
            s = str(cell).strip()
            if s:
                texts.append(s)
    physical = extra.get("physical_cells") if isinstance(extra, dict) else None
    if isinstance(physical, dict) and not texts:
        for key in sorted(physical.keys(), key=lambda k: int(k) if str(k).isdigit() else 0):
            cell = physical.get(key)
            if cell is None:
                continue
            s = str(cell).strip()
            if s:
                texts.append(s)
    name = str(row.get("product_name") or "").strip()
    if name and name not in texts:
        texts.insert(0, name)
    return texts


def _extract_lstsl_footer_money(
    totals_rows: Sequence[Dict[str, Any]],
) -> Dict[str, float]:
    """Pull labeled footer money (Last Month Sales / Open. Value / …) from cells."""
    label_map = (
        (r"last\s*month\s*sales", "last_month_sales_value"),
        (r"open\.?\s*value|opening\s*(?:stock\s*)?value", "opening_value"),
        (r"receipt\s*value", "receipts_value"),
        (r"sales\s*(?:stock\s*)?value", "sales_value"),
        (r"closing\s*(?:stock\s*)?value", "closing_value"),
    )
    found: Dict[str, float] = {}
    money_re = re.compile(r"^[0-9]{1,3}(?:,[0-9]{2,3})*(?:\.\d+)?$|^[0-9]+\.\d+$")
    for row in totals_rows or []:
        if not isinstance(row, dict):
            continue
        texts = _iter_vision_row_cell_texts(row)
        for i, tok in enumerate(texts):
            norm = re.sub(r"\s+", " ", tok).strip()
            for pat, key in label_map:
                if key in found:
                    continue
                if not re.search(rf"(?i)^{pat}$", norm):
                    continue
                # Value may be the next numeric cell, or on the same token after the label.
                candidates: List[str] = []
                trail = re.split(rf"(?i){pat}", tok, maxsplit=1)
                if len(trail) == 2 and trail[1].strip():
                    candidates.append(trail[1].strip(" :\t"))
                if i + 1 < len(texts):
                    candidates.append(texts[i + 1])
                for cand in candidates:
                    cleaned = str(cand).strip().replace(" ", "")
                    if not money_re.match(cleaned.replace(",", "")) and not money_re.match(
                        cleaned
                    ):
                        # Allow Indian grouping 2,23,657.39
                        if not re.match(
                            r"^[0-9][0-9,]*(?:\.\d+)?$", cleaned
                        ):
                            continue
                    parsed = parse_number(cleaned, allow_internal_spaces=True)
                    if parsed is None:
                        continue
                    found[key] = float(parsed)
                    break
    return found


def _filter_lstsl_footer_total_rows(
    totals_rows: Optional[List[Dict[str, Any]]],
) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
    """Drop footer label rows from total_rows and return extracted money."""
    rows = [r for r in (totals_rows or []) if isinstance(r, dict)]
    money = _extract_lstsl_footer_money(rows)
    kept = [
        r
        for r in rows
        if not _is_lstsl_footer_label_name(str(r.get("product_name") or ""))
    ]
    return kept, money


def _money_from_total_raw_cells(
    printed: Dict[str, Any],
) -> Dict[str, float]:
    """Read Sale Value / Cl Value from printed TOTAL raw cells when shifted.

    TOTAL footers often omit Rate, so mapped slots drift. Prefer:
    - rightmost paisa / large money → closing_value
    - equal pair ``N, 0, N`` ahead of that → sales_value (=N)
    Never invents digits — only parses printed cell strings.
    """
    if not _pack_rate_sale_value_layout_enabled():
        return {}
    extra = printed.get("extra") if isinstance(printed.get("extra"), dict) else {}
    cells = extra.get("vision_raw_cells") or extra.get("physical_cells")
    texts: List[str] = []
    if isinstance(cells, dict):
        try:
            keys = sorted(int(k) for k in cells.keys())
        except (TypeError, ValueError):
            keys = []
        texts = [str(cells.get(str(k), cells.get(k)) or "").strip() for k in keys]
    elif isinstance(cells, (list, tuple)):
        texts = [str(c or "").strip() for c in cells]
    if len(texts) < 6:
        return {}

    def _parse(tok: str) -> Optional[float]:
        if not tok or tok in {"-", "—", "–"}:
            return None
        return parse_number(tok, allow_internal_spaces=True)

    parsed = [_parse(t) for t in texts]
    found: Dict[str, float] = {}
    # Rightmost money-with-paisa (or large whole) is Cl Value.
    for i in range(len(parsed) - 1, 1, -1):
        v = parsed[i]
        if v is None:
            continue
        tok = texts[i]
        if re.search(r"\.\d{1,2}\s*$", tok) and abs(float(v)) >= 1.0:
            found["closing_value"] = float(v)
            break
        if abs(float(v)) >= 500.0 and abs(float(v) - int(float(v))) <= 0.001:
            found["closing_value"] = float(v)
            break
    # Sales|Sales RTN|Sale Value often prints as N|0|N before Purchase R.
    for i in range(1, len(parsed) - 3):
        a, b, c = parsed[i], parsed[i + 1], parsed[i + 2]
        if a is None or c is None:
            continue
        if abs(float(a) - float(c)) > 0.01:
            continue
        if abs(float(a)) < 1.0:
            continue
        if b is not None and abs(float(b)) > 0.01:
            continue
        # Next cell should look like a distinct money/qty (Purchase R / Others).
        nxt = parsed[i + 3] if i + 3 < len(parsed) else None
        if nxt is None:
            continue
        found["sales_value"] = float(a)
        break
    return found


def _is_printed_qty_total_row_name(name: Any) -> bool:
    """TOTAL QTY / TOTAL QUANTITY — never treat as TOTAL VALUE money."""
    text = str(name or "").strip()
    return bool(
        re.search(
            r"(?i)\btotal\s*(?:quantity|qty|qnty)\b",
            text,
        )
        and not re.search(r"(?i)\bvalue\b|\bamount\b|\bamt\b", text)
    )


def _is_printed_value_total_row_name(name: Any) -> bool:
    """TOTAL VALUE / Value in Rs. money footers."""
    text = str(name or "").strip()
    return bool(
        re.search(
            r"(?i)\btotal\s*(?:value|values|amount|amt)\b|\bvalue\s+in\s+rs\.?\b",
            text,
        )
    )


def _marg_os_pur_sret_recv_sale_footer_roles(
    headers: Sequence[Any],
) -> Optional[Dict[str, int]]:
    """Opening|Purchase|Sale Return|…|Total Received|Sale|…|Closing|Order roles.

    Distinct from 4-col Open|Receipts|Sales|Closing — Sale Return and Total
    Received must not land in sales_qty / closing_qty.
    """
    roles: Dict[str, int] = {}
    for i, raw in enumerate(headers or []):
        lab = re.sub(r"\s+", " ", str(raw or "").replace("\n", " ")).strip().upper()
        if not lab:
            continue
        if re.search(r"OPENING", lab) and not re.search(r"VALUE|AMT", lab):
            roles.setdefault("opening", i)
        elif (
            lab in {"PURCHASE", "PURCHASE QUANTITY", "PURCHASE QTY", "PRIMARY"}
            or (
                "PURCHASE" in lab
                and "RETURN" not in lab
                and "VALUE" not in lab
                and "RATE" not in lab
            )
        ):
            roles.setdefault("purchase", i)
        elif re.search(r"SALE\s*RETURN|SALES\s*RETURN", lab):
            roles.setdefault("sale_return", i)
        elif re.search(r"REPLACE|REPL\.?\s*/?\s*OTHER", lab):
            roles.setdefault("replace", i)
        elif re.search(r"TOTAL\s+RECEIV", lab):
            roles.setdefault("total_receive", i)
        elif lab in {
            "SALE QUANTITY",
            "SALE QTY",
            "SALES QUANTITY",
            "SALES QTY",
            "SALE",
            "SALES",
        } or re.fullmatch(r"SALES?", lab):
            roles.setdefault("sale", i)
        elif lab in {"P/R", "P/R QUANTITY", "P/R QTY", "PR QUANTITY", "PR QTY", "PR"}:
            roles.setdefault("pr", i)
        elif re.search(r"CLOSING", lab) and not re.search(r"VALUE|AMT", lab):
            roles.setdefault("closing", i)
        elif re.search(r"\bORDER\b|\bRE-?ORDER\b", lab):
            roles.setdefault("order", i)
    needed = {"opening", "purchase", "sale_return", "total_receive", "sale", "closing"}
    if not needed.issubset(roles):
        return None
    # Sale Return / Total Received must not share the Sale / Closing slots.
    if roles["sale_return"] == roles["sale"] or roles["total_receive"] == roles["closing"]:
        return None
    return roles


def _footer_cell_number(cells: Sequence[Any], idx: Optional[int]) -> Optional[float]:
    if idx is None or idx < 0 or idx >= len(cells):
        return None
    raw = cells[idx]
    if raw in (None, ""):
        return None
    text = str(raw).strip()
    if text in {"-", "—", "–", "--"}:
        return 0.0
    return parse_number(text, allow_internal_spaces=True)


def _repair_marg_dual_footer_column_map(
    totals_rows: Sequence[Dict[str, Any]],
) -> int:
    """Remap TOTAL QTY / TOTAL VALUE cells by Marg header columns.

    Fixes the Open|Rec|Sale|Close collapse that parks Sale Return → sales_qty
    and Total Received → closing_qty. Never invents digits.
    """
    repaired = 0
    for row in totals_rows or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("product_name") or "")
        is_qty = _is_printed_qty_total_row_name(name)
        is_val = _is_printed_value_total_row_name(name)
        if not is_qty and not is_val:
            continue
        extra = row.setdefault("extra", {})
        if not isinstance(extra, dict):
            continue
        headers = extra.get("vision_column_headers") or []
        if not isinstance(headers, (list, tuple)) or not headers:
            continue
        roles = _marg_os_pur_sret_recv_sale_footer_roles(headers)
        if not roles:
            continue
        cells = extra.get("vision_raw_cells")
        if not isinstance(cells, (list, tuple)) or len(cells) < 6:
            physical = extra.get("physical_cells")
            if isinstance(physical, dict):
                try:
                    keys = sorted(int(k) for k in physical.keys())
                except (TypeError, ValueError):
                    keys = []
                cells = [physical.get(str(k), physical.get(k)) for k in keys]
            else:
                continue
        if not isinstance(cells, (list, tuple)) or len(cells) < 6:
            continue

        opening = _footer_cell_number(cells, roles.get("opening"))
        purchase = _footer_cell_number(cells, roles.get("purchase"))
        sale_ret = _footer_cell_number(cells, roles.get("sale_return"))
        total_recv = _footer_cell_number(cells, roles.get("total_receive"))
        sale = _footer_cell_number(cells, roles.get("sale"))
        closing = _footer_cell_number(cells, roles.get("closing"))
        order = _footer_cell_number(cells, roles.get("order"))
        pr_qty = _footer_cell_number(cells, roles.get("pr"))

        if is_qty:
            if opening is not None:
                row["opening_qty"] = float(opening)
            if purchase is not None:
                row["purchase_qty"] = float(purchase)
                # Keep receipts as Purchase only — Total Received is separate.
                row["receipts_qty"] = float(purchase)
                extra["purchase_qty"] = float(purchase)
            if sale_ret is not None:
                extra["sale_return"] = float(sale_ret)
            if total_recv is not None:
                extra["total_receive_qty"] = float(total_recv)
                extra["total_stock"] = float(total_recv)
            if sale is not None:
                row["sales_qty"] = float(sale)
                row["sales_value"] = None
            if closing is not None:
                row["closing_qty"] = float(closing)
                row["closing_value"] = None
            if order is not None:
                extra["order_qty"] = float(order)
            if pr_qty is not None:
                extra["purchase_return"] = float(pr_qty)
            extra["marg_footer_qty_remap"] = True
            repaired += 1
            logger.info(
                "VISION_TABLE MARG_FOOTER_QTY_REMAP sales_qty=%s closing_qty=%s "
                "total_receive=%s sale_return=%s order=%s",
                row.get("sales_qty"),
                row.get("closing_qty"),
                extra.get("total_receive_qty"),
                extra.get("sale_return"),
                extra.get("order_qty"),
            )
        else:
            # TOTAL VALUE: money under qty headers. Sale Return value ≠ sales.
            if sale is not None:
                row["sales_value"] = float(sale)
                row["sales_qty"] = None
            if closing is not None:
                row["closing_value"] = float(closing)
                row["closing_qty"] = None
            if opening is not None:
                row["opening_value"] = float(opening)
                row["opening_qty"] = None
                extra["opening_value"] = float(opening)
            if purchase is not None:
                extra["purchase_value"] = float(purchase)
                row["receipts_qty"] = None
            if sale_ret is not None:
                extra["sale_return_value"] = float(sale_ret)
                # Clear any mistaken sales_qty == sale-return value.
                try:
                    if (
                        row.get("sales_qty") is not None
                        and abs(float(row.get("sales_qty")) - float(sale_ret)) < 0.01
                    ):
                        row["sales_qty"] = None
                except (TypeError, ValueError):
                    pass
            if total_recv is not None:
                extra["total_receive_value"] = float(total_recv)
                try:
                    if (
                        row.get("closing_qty") is not None
                        and abs(float(row.get("closing_qty")) - float(total_recv))
                        < 0.01
                    ):
                        row["closing_qty"] = None
                except (TypeError, ValueError):
                    pass
            extra["marg_footer_value_remap"] = True
            repaired += 1
            logger.info(
                "VISION_TABLE MARG_FOOTER_VALUE_REMAP sales_value=%s "
                "closing_value=%s sale_return_value=%s",
                row.get("sales_value"),
                row.get("closing_value"),
                extra.get("sale_return_value"),
            )
    return repaired


def _bare_total_is_qty_identity(printed: Dict[str, Any]) -> bool:
    """Bare TOTAL whose four whole numbers already balance as quantities.

    Opening + receipt − sales = closing means the footer is the qty grand
    total. Leave those cells in the qty slots.
    """
    if not isinstance(printed, dict):
        return False
    name = str(printed.get("product_name") or "").strip()
    # Explicit TOTAL QTY / TOTAL QUANTITY is always a qty footer.
    if _is_printed_qty_total_row_name(name):
        return True
    if not re.fullmatch(r"(?i)total", name):
        return False
    keys = (
        ("opening_qty", None),
        ("receipts_qty", "purchase_qty"),
        ("sales_qty", None),
        ("closing_qty", None),
    )
    vals: List[float] = []
    for key, alt in keys:
        raw = printed.get(key)
        if raw in (None, "") and alt:
            raw = printed.get(alt)
        if raw in (None, ""):
            return False
        try:
            num = float(raw)
        except (TypeError, ValueError):
            return False
        if abs(num - round(num)) > 0.001:
            return False
        vals.append(num)
    return abs((vals[0] + vals[1] - vals[2]) - vals[3]) < 0.01


def _ssa_purchase_footer_nums_from_physical(
    row: Dict[str, Any],
) -> Optional[List[float]]:
    """Left-to-right numeric cells after the Total Quantity / Value in Rs. label."""
    if not isinstance(row, dict):
        return None
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    physical = extra.get("physical_cells") if isinstance(extra, dict) else None
    values: List[Any] = []
    if isinstance(physical, dict) and physical:
        try:
            ordered = sorted(
                ((int(k), v) for k, v in physical.items()),
                key=lambda kv: kv[0],
            )
        except (TypeError, ValueError):
            ordered = []
        values = [v for _k, v in ordered]
    if len(values) < 8:
        cells = extra.get("vision_raw_cells") if isinstance(extra, dict) else None
        if isinstance(cells, (list, tuple)) and len(cells) >= 8:
            values = list(cells)
    if len(values) < 8:
        return None
    start = 1 if values and re.search(r"[A-Za-z]{2,}", str(values[0] or "")) else 0
    nums: List[float] = []
    for raw in values[start:]:
        if raw in (None, ""):
            continue
        text = str(raw).strip()
        if text in {"-", "—", "–", "--"}:
            nums.append(0.0)
            continue
        parsed = parse_number(text, allow_internal_spaces=True)
        if parsed is None:
            # Stop at RATE / M.EXP / non-numeric trailers.
            if nums:
                break
            continue
        nums.append(float(parsed))
    return nums if len(nums) >= 8 else None


def _ssa_purchase_footer_slots_from_nums(
    nums: Sequence[float],
) -> Optional[Dict[str, float]]:
    """Map OPENING…CLOSING footer digits for the PURCHASES|TOTAL STOCK|SALES grid."""
    body = [float(n) for n in nums]
    if len(body) < 8:
        return None

    def _ok(o: float, p: float, sr: float, ri: float, tot: float) -> bool:
        expected = o + p + sr + ri
        tol = max(1.01, 0.002 * abs(expected))
        return abs(expected - tot) <= tol

    if len(body) >= 9:
        o, p, sr, ri, tot, sales, pr, ro, close = (float(x) for x in body[:9])
        if _ok(o, p, sr, ri, tot):
            return {
                "opening": o,
                "purchase": p,
                "sale_return": sr,
                "repl_in": ri,
                "total": tot,
                "sales": sales,
                "purchase_return": pr,
                "repl_out": ro,
                "closing": close,
            }
    o, p, sr, ri, tot, sales, mid, close = (float(x) for x in body[:8])
    if not _ok(o, p, sr, ri, tot):
        return None
    return {
        "opening": o,
        "purchase": p,
        "sale_return": sr,
        "repl_in": ri,
        "total": tot,
        "sales": sales,
        "purchase_return": mid,
        "repl_out": 0.0,
        "closing": close,
    }


def _repair_ssa_purchase_grid_footer_from_physical(row: Dict[str, Any]) -> bool:
    """Re-slot Total Quantity / Value in Rs. from physical L→R digits.

    Split SALE/TOTAL/STOCK headers park SALES under total_* and CLOSING under
    sales_*; ITEMS_TOTAL_VALUE_RATE_SLOT then copies opening → sales_value.
    Re-slot printed footer digits only — never invents amounts.
    """
    if not isinstance(row, dict):
        return False
    name = str(row.get("product_name") or "")
    is_qty = _is_printed_qty_total_row_name(name)
    is_val = _is_printed_value_total_row_name(name)
    if not is_qty and not is_val:
        return False
    nums = _ssa_purchase_footer_nums_from_physical(row)
    if not nums:
        return False
    slots = _ssa_purchase_footer_slots_from_nums(nums)
    if not slots:
        return False
    extra = row.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False

    if is_val:
        row["opening_value"] = float(slots["opening"])
        row["opening_qty"] = None
        row["sales_value"] = float(slots["sales"])
        row["sales_qty"] = None
        row["closing_value"] = float(slots["closing"])
        row["closing_qty"] = None
        row["receipts_qty"] = None
        if "purchase_qty" in row:
            row["purchase_qty"] = None
        extra["opening_value"] = float(slots["opening"])
        extra["purchase_value"] = float(slots["purchase"])
        extra["receipts_value"] = float(slots["purchase"])
        extra["sale_return_value"] = float(slots["sale_return"])
        extra["total_stock_value"] = float(slots["total"])
        extra["ssa_purchase_value_footer_physical"] = True
        logger.info(
            "VISION_TABLE SSA_PURCHASE_VALUE_FOOTER_PHYSICAL "
            "opening=%s purchase=%s sales=%s closing=%s",
            slots["opening"],
            slots["purchase"],
            slots["sales"],
            slots["closing"],
        )
        return True

    row["opening_qty"] = float(slots["opening"])
    row["receipts_qty"] = float(slots["purchase"])
    row["purchase_qty"] = float(slots["purchase"])
    row["sales_qty"] = float(slots["sales"])
    row["closing_qty"] = float(slots["closing"])
    # Qty footer — do not leave money parked from a prior mistaken remap.
    if row.get("sales_value") not in (None, ""):
        try:
            if abs(float(row.get("sales_value"))) >= 0.005:
                # Only clear when it matches a qty slot (opening/closing steal).
                sv = float(row["sales_value"])
                if abs(sv - float(slots["opening"])) < 0.01 or abs(
                    sv - float(slots["closing"])
                ) < 0.01:
                    row["sales_value"] = None
        except (TypeError, ValueError):
            pass
    extra["sale_return"] = float(slots["sale_return"])
    extra["total_stock"] = float(slots["total"])
    extra["purchase_return"] = float(slots["purchase_return"])
    extra["ssa_purchase_qty_footer_physical"] = True
    logger.info(
        "VISION_TABLE SSA_PURCHASE_QTY_FOOTER_PHYSICAL "
        "opening=%s purchase=%s sales=%s closing=%s",
        slots["opening"],
        slots["purchase"],
        slots["sales"],
        slots["closing"],
    )
    return True


def _repair_ssa_purchase_grid_footers_from_physical(
    totals_rows: Sequence[Dict[str, Any]],
) -> int:
    fixed = 0
    for row in totals_rows or []:
        if isinstance(row, dict) and _repair_ssa_purchase_grid_footer_from_physical(row):
            fixed += 1
    return fixed


def _remap_items_or_total_value_rate_slot_money(printed: Dict[str, Any]) -> bool:
    """TOTAL VALUE IN Rs. under RATE parks in opening_qty when the label is omitted.

    Items: N footers keep that printed money on extra.total_value, off sales_value.
    Other TOTAL VALUE rows may re-slot it into sales_value. Paisa under closing_qty
    moves to closing_value. Never invent digits.
    """
    if not isinstance(printed, dict):
        return False
    name = str(printed.get("product_name") or "")
    # Multi-column Value in Rs. / Total Values span OPENING..CLOSING — opening
    # must never be re-slotted as a lone TOTAL VALUE under RATE.
    if re.search(r"(?i)\bvalues?\s+in\s+rs\b|\btotal\s+values\b", name):
        return False
    if not (
        _is_items_count_footer_name(name)
        or _is_printed_value_total_row_name(name)
        or re.search(r"(?i)\btotal\s+value\b", name)
    ):
        return False
    # Already correctly slotted from SSA purchase-grid physical cells.
    extra0 = printed.get("extra") if isinstance(printed.get("extra"), dict) else {}
    if extra0.get("ssa_purchase_value_footer_physical"):
        return False

    def _f(key: str) -> Optional[float]:
        raw = printed.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    changed = False
    oq = _f("opening_qty")
    sv = _f("sales_value")
    items_footer = _is_items_count_footer_name(name)
    # Multi-column Value in Rs. (opening+purchases+…) — opening is not a lone
    # TOTAL VALUE under RATE. Stealing it into sales_value is the 57.png bug.
    # Items: N still keeps the opening cell as the printed TOTAL VALUE.
    pq = _f("receipts_qty")
    if pq is None:
        pq = _f("purchase_qty")
    if (
        not items_footer
        and oq is not None
        and pq is not None
        and abs(float(oq)) >= 100.0
        and abs(float(pq)) >= 100.0
    ):
        oq = None
    # Large whole rupees under opening with blank sales_value → TOTAL VALUE.
    if (
        oq is not None
        and abs(oq) >= 100.0
        and (sv is None or abs(sv) < 0.005)
    ):
        ex = printed.setdefault("extra", {})
        if items_footer and isinstance(ex, dict):
            ex["total_value"] = float(oq)
            ex["total_value_source"] = "rate_column_total_value"
            printed["opening_qty"] = None
        else:
            printed["sales_value"] = float(oq)
            printed["opening_qty"] = None
            if isinstance(ex, dict):
                # Clear mistaken opening_value if the money was also mirrored there.
                try:
                    ov = (
                        float(ex.get("opening_value"))
                        if ex.get("opening_value") not in (None, "")
                        else None
                    )
                except (TypeError, ValueError):
                    ov = None
                if ov is not None and abs(ov - float(oq)) < 0.01:
                    ex["opening_value"] = None
        changed = True

    cq = _f("closing_qty")
    cv = _f("closing_value")
    if (
        cq is not None
        and abs(cq - round(cq)) > 0.001
        and abs(cq) >= 1.0
        and (cv is None or abs(cv) < 0.005)
    ):
        printed["closing_value"] = float(cq)
        printed["closing_qty"] = None
        changed = True

    if changed:
        logger.info(
            "VISION_TABLE ITEMS_TOTAL_VALUE_RATE_SLOT name=%s "
            "sales_value=%s closing_value=%s",
            name[:60],
            printed.get("sales_value"),
            printed.get("closing_value"),
        )
    return changed


def _extract_dump_and_near_expiry_cells(
    item: Dict[str, Any],
    cells: Sequence[Any],
    columns: Sequence[Any],
) -> None:
    """Copy printed Dump Stock and Near Expiry cells into item['extra']."""
    if not isinstance(item, dict) or not columns:
        return
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return
    fs = extra.setdefault("field_source", {})
    for pos, col in enumerate(columns):
        if not isinstance(col, dict):
            continue
        ci = col.get("col_index")
        try:
            idx = int(ci) if ci is not None else pos
        except (TypeError, ValueError):
            idx = pos
        hn = normalize_header(col.get("header_text") or "")
        canon = str(col.get("canonical") or "")
        if hn in {"dump", "dump qty", "dump stock", "dump stk", "dumpstk"}:
            val = _footer_cell_number(cells, idx)
            if val is not None and extra.get("dump_qty") in (None, ""):
                extra["dump_qty"] = val
                if isinstance(fs, dict):
                    fs["dump_qty"] = fs.get("dump_qty") or "printed"
        elif canon == "expiry_damage_qty" and "near" in hn and "exp" in hn:
            val = _footer_cell_number(cells, idx)
            if val is not None and extra.get("near_expiry_qty") in (None, ""):
                extra["near_expiry_qty"] = val
                if isinstance(fs, dict):
                    fs["near_expiry_qty"] = fs.get("near_expiry_qty") or "printed"


def _reconcile_near_expiry_non_deduction(
    items: Sequence[Dict[str, Any]],
    totals_rows: Sequence[Dict[str, Any]],
    columns: Sequence[Any],
) -> bool:
    """Clear expiry_damage_qty when Near Expiry is aging metadata, not deducted.

    On SwilERP Sales & Stock Statements, ``Op.Bal + Receipt - Issue == Closing``
    holds WITHOUT subtracting ``Near Expiry``. Keep ``extra['near_expiry_qty']``
    and clear ``expiry_damage_qty`` whenever plain identity outscores deduction.
    """
    has_near_col = any(
        isinstance(c, dict)
        and str(c.get("canonical") or "") == "expiry_damage_qty"
        and "near" in normalize_header(c.get("header_text") or "")
        and "exp" in normalize_header(c.get("header_text") or "")
        for c in (columns or [])
    )
    if not has_near_col or not items:
        return False
    plain_ok = 0
    deduct_ok = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        ex = it.get("extra") if isinstance(it.get("extra"), dict) else {}
        near = ex.get("near_expiry_qty")
        if near in (None, ""):
            near = it.get("expiry_damage_qty")
        if near in (None, ""):
            near = ex.get("expiry_damage_qty")
        if near in (None, ""):
            near = ex.get("exp_damage")
        try:
            near_f = float(near) if near not in (None, "") else 0.0
        except (TypeError, ValueError):
            near_f = 0.0
        if near_f <= 0.0:
            continue
        try:
            op = (
                float(it["opening_qty"])
                if it.get("opening_qty") not in (None, "")
                else None
            )
            rec = float(
                it.get("receipts_qty")
                if it.get("receipts_qty") not in (None, "")
                else (it.get("purchase_qty") or 0.0)
            )
            sl = (
                float(it["sales_qty"])
                if it.get("sales_qty") not in (None, "")
                else None
            )
            cl = (
                float(it["closing_qty"])
                if it.get("closing_qty") not in (None, "")
                else None
            )
        except (TypeError, ValueError):
            continue
        if op is None or sl is None or cl is None:
            continue
        if abs((op + rec - sl) - cl) <= 0.51:
            plain_ok += 1
        elif abs((op + rec - sl - near_f) - cl) <= 0.51:
            deduct_ok += 1
    if plain_ok <= deduct_ok:
        return False

    for seq in (items, totals_rows):
        for row in seq or []:
            if not isinstance(row, dict):
                continue
            ex = row.setdefault("extra", {})
            raw_exp = row.pop("expiry_damage_qty", None)
            if raw_exp in (None, "") and isinstance(ex, dict):
                raw_exp = ex.get("expiry_damage_qty")
            if raw_exp in (None, "") and isinstance(ex, dict):
                raw_exp = ex.get("exp_damage")
            if isinstance(ex, dict):
                ex.pop("expiry_damage_qty", None)
                ex.pop("exp_damage", None)
                if raw_exp not in (None, "") and ex.get("near_expiry_qty") in (None, ""):
                    ex["near_expiry_qty"] = raw_exp
                fs = ex.get("field_source")
                if isinstance(fs, dict):
                    src = fs.pop("expiry_damage_qty", None) or fs.pop("exp_damage", None)
                    if ex.get("near_expiry_qty") not in (None, ""):
                        fs["near_expiry_qty"] = fs.get("near_expiry_qty") or src or "printed"
                ex["near_expiry_non_deduct"] = True
    return True


def _sum_vision_product_fields(
    products: Sequence[Dict[str, Any]], keys: Tuple[str, ...]
) -> Optional[float]:
    total = 0.0
    hit = False
    for it in products:
        if not isinstance(it, dict):
            continue
        ex = it.get("extra") if isinstance(it.get("extra"), dict) else {}
        for k in keys:
            raw = it.get(k) if k != "purchase_value" else ex.get(k)
            if raw in (None, ""):
                raw = ex.get(k)
            if raw not in (None, ""):
                try:
                    total += float(raw)
                    hit = True
                    break
                except (TypeError, ValueError):
                    pass
    return round(total, 2) if hit else None


def _remap_total_values_money_parked_in_qty(printed: Dict[str, Any]) -> None:
    """Qty-only Opening|Inward|Sales|Other|Closing footers park money in qty slots.

    When a TOTAL / Total Values row has money-shaped opening/sales/closing qty
    and empty paired value fields, move those printed amounts into *_value.
    Never invents digits — only re-slots already-mapped cells.
    Never remaps TOTAL QTY / TOTAL QUANTITY (those stay quantities).
    """
    if not isinstance(printed, dict):
        return
    name = str(printed.get("product_name") or "")
    # SSA PURCHASES|TOTAL STOCK|SALES footers: prefer physical L→R slots so
    # opening money is not stolen into sales_value after header word-splits.
    if _repair_ssa_purchase_grid_footer_from_physical(printed):
        return
    if _is_printed_qty_total_row_name(name):
        logger.info(
            "VISION_TABLE TOTAL_QTY_KEEP name=%s sales_qty=%s",
            name[:60],
            printed.get("sales_qty"),
        )
        return
    # Items: N — only peel TOTAL VALUE under RATE / paisa closing. Never treat
    # large SALES QTY / LMS footer digits as money (Vision often drops the
    # TOTAL VALUE cell and leaves 227800 under sales_qty).
    if _is_items_count_footer_name(name):
        _remap_items_or_total_value_rate_slot_money(printed)
        return
    # TOTAL VALUE under RATE before generic qty→value pairs
    # (otherwise 628000 becomes opening_value instead of sales_value).
    _remap_items_or_total_value_rate_slot_money(printed)
    looks_values_footer = bool(
        re.search(r"(?i)total\s+values?\b|based\s+on\s+prate|\bvalues?\b", name)
    )
    if _bare_total_is_qty_identity(printed):
        logger.info(
            "VISION_TABLE TOTAL_QTY_IDENTITY_KEEP name=%s",
            name[:60],
        )
        return
    pairs = (
        ("opening_qty", "opening_value"),
        ("receipts_qty", "receipts_value"),
        ("sales_qty", "sales_value"),
        ("closing_qty", "closing_value"),
    )
    # Group Wise / OpValue TOTAL rows already carry distinct money columns
    # (OpValue, Purchase Value, …). Large whole qtys like Pur=2176 must stay
    # in qty slots — never promote them into receipts_value.
    ex0 = printed.get("extra") if isinstance(printed.get("extra"), dict) else {}
    def _nonzero_money(v: Any) -> bool:
        # A 0.0 placeholder is an empty paired-money cell, not printed money.
        if v in (None, ""):
            return False
        try:
            return abs(float(v)) >= 0.005
        except (TypeError, ValueError):
            return True

    if looks_values_footer:
        has_paired_money = any(
            _nonzero_money(printed.get(k))
            for k in ("opening_value", "sales_value", "closing_value", "receipts_value")
        ) or any(
            _nonzero_money(ex0.get(k))
            for k in ("opening_value", "purchase_value", "receipts_value")
        )
    else:
        has_paired_money = any(
            printed.get(k) not in (None, "")
            for k in ("opening_value", "sales_value", "closing_value", "receipts_value")
        ) or any(
            ex0.get(k) not in (None, "")
            for k in ("opening_value", "purchase_value", "receipts_value")
        )
    moved = False
    for qty_k, val_k in pairs:
        try:
            q = float(printed[qty_k]) if printed.get(qty_k) not in (None, "") else None
        except (TypeError, ValueError):
            q = None
        try:
            v = float(printed[val_k]) if printed.get(val_k) not in (None, "") else None
        except (TypeError, ValueError):
            v = None
        if q is None:
            continue
        # Money: paisa always; large whole rupees only when no paired money cols.
        has_paisa = abs(q - round(q)) > 0.001
        money_like = has_paisa or (abs(q) >= 100.0 and not has_paired_money)
        if not money_like and not looks_values_footer:
            continue
        if not money_like:
            continue
        if v is not None and abs(v) >= 0.005:
            continue
        # Prefer existing purchase_value over stealing purchase qty.
        if val_k == "receipts_value":
            try:
                pv = float(ex0.get("purchase_value")) if ex0.get("purchase_value") not in (None, "") else None
            except (TypeError, ValueError):
                pv = None
            if pv is not None and abs(pv) >= 0.005:
                continue
        printed[val_k] = float(q)
        printed[qty_k] = None
        moved = True
        if val_k == "receipts_value":
            ex = printed.setdefault("extra", {})
            if isinstance(ex, dict) and ex.get("purchase_value") in (None, ""):
                ex["purchase_value"] = float(q)
            if isinstance(ex, dict) and ex.get("receipts_value") in (None, ""):
                ex["receipts_value"] = float(q)
        if val_k == "opening_value":
            ex = printed.setdefault("extra", {})
            if isinstance(ex, dict) and ex.get("opening_value") in (None, ""):
                ex["opening_value"] = float(q)
    if moved:
        printed.setdefault("extra", {})["remapped_qty_to_value_footer"] = True
        logger.info(
            "VISION_TABLE TOTAL_VALUES_QTY_TO_VALUE name=%s sales_value=%s closing_value=%s",
            name[:60],
            printed.get("sales_value"),
            printed.get("closing_value"),
        )


_WRAPPED_SCI_FLOAT_RE = re.compile(r"^-?\d+[.,]\d{5,}(?:[eE][+-]?\d+)?$")


def _repair_wrapped_sci_notation_zero(
    item: Dict[str, Any],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """Zero a wrapped scientific-notation float (e.g. '2.78532752\\n417959E-12').

    Billing software occasionally exports SQL subtraction noise under
    Amount when the paired qty is 0, and Vision reads only the first wrapped
    line ("2.78532752"). When qty == 0 (printed) and the raw cell has 5+
    fractional digits with 0 < value < 10, normalize the residue to 0.0.
    """
    if not isinstance(item, dict) or not columns:
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    phys = extra.get("physical_cells") if isinstance(extra.get("physical_cells"), dict) else {}
    raw_cells = extra.get("vision_raw_cells") if isinstance(extra.get("vision_raw_cells"), list) else []
    canon_raw: Dict[str, str] = {}
    for col in columns:
        if not isinstance(col, dict):
            continue
        canon = str(col.get("canonical") or "")
        if not canon or canon == "ignore":
            continue
        idx = col.get("col_index")
        if idx is None:
            continue
        raw = phys.get(str(idx))
        if raw in (None, "") and isinstance(idx, int) and 0 <= idx < len(raw_cells):
            raw = raw_cells[idx]
        if raw not in (None, ""):
            canon_raw[canon] = str(raw).strip()

    changed = False
    for qty_key, item_val_key, extra_val_key, canon_val in (
        ("opening_qty", "opening_value", "opening_value", "opening_value"),
        ("receipts_qty", None, "purchase_value", "purchase_value"),
        ("sales_qty", "sales_value", "sales_value", "sales_value"),
        ("closing_qty", "closing_value", "closing_value", "closing_value"),
    ):
        qty_fs_key = "purchase_qty" if qty_key == "receipts_qty" else qty_key
        if fs.get(qty_fs_key) != "printed" and fs.get(qty_key) != "printed":
            continue
        try:
            qv = float(item.get(qty_key)) if item.get(qty_key) not in (None, "") else None
        except (TypeError, ValueError):
            qv = None
        if qv is None or abs(qv) >= 1e-9:
            continue
        cur_raw = item.get(item_val_key) if item_val_key else extra.get(extra_val_key)
        if cur_raw in (None, "") and extra_val_key:
            cur_raw = extra.get(extra_val_key)
        try:
            vv = float(cur_raw) if cur_raw not in (None, "") else None
        except (TypeError, ValueError):
            vv = None
        if vv is None or vv <= 0.0 or vv >= 10.0:
            continue
        cell_text = canon_raw.get(canon_val, "")
        if not _WRAPPED_SCI_FLOAT_RE.fullmatch(cell_text):
            continue
        if item_val_key:
            item[item_val_key] = 0.0
        if extra_val_key and extra:
            extra[extra_val_key] = 0.0
        if canon_val == "purchase_value" and isinstance(extra, dict) and "receipts_value" in extra:
            extra["receipts_value"] = 0.0
        flags = list(extra.get("flags") or [])
        if "WRAPPED_SCI_ZERO_REPAIRED" not in flags:
            flags.append("WRAPPED_SCI_ZERO_REPAIRED")
        extra["flags"] = flags
        changed = True
        logger.info(
            "VISION_TABLE WRAPPED_SCI_ZERO_REPAIR product=%s field=%s raw=%r -> 0.0",
            str(item.get("product_name") or "")[:40],
            canon_val,
            cell_text,
        )
    return changed


def _row_total_metric(row: Dict[str, Any], key: str) -> Optional[float]:
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    raw = row.get(key)
    if raw in (None, ""):
        if key in {"opening_value", "purchase_value", "receipts_value", "sales_value", "closing_value"}:
            raw = extra.get(key)
        if raw in (None, "") and key == "receipts_value":
            raw = row.get("purchase_value")
            if raw in (None, ""):
                raw = extra.get("purchase_value")
        elif raw in (None, "") and key == "purchase_value":
            raw = row.get("receipts_value")
            if raw in (None, ""):
                raw = extra.get("receipts_value")
        elif raw in (None, "") and key == "receipts_qty":
            raw = row.get("purchase_qty")
            if raw in (None, ""):
                raw = extra.get("purchase_qty") or extra.get("receipts_qty")
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _reconcile_grand_total_from_printed_subtotals(
    totals_rows: List[Dict[str, Any]],
    line_items: Sequence[Dict[str, Any]],
) -> List[str]:
    """Repair a single misread Grand Total money cell when printed subtotals + lines agree.

    Applies ONLY when >=3 Total rows exist (at least 2 section subtotals + final
    Grand Total), all available qty totals on Grand equal the sum of the section
    subtotals, >=2 other value columns already agree with the subtotal sum, and
    the visible line items sum to that subtotal sum (within <=1.5 rupees) while
    the printed Grand Total cell drifted.
    """
    named = [
        t
        for t in (totals_rows or [])
        if isinstance(t, dict)
        and (
            re.search(r"TOTAL", str(t.get("product_name") or ""), re.I)
            or bool(t.get("is_total_row"))
            or _looks_like_blank_name_group_wise_total(t)
        )
    ]
    if len(named) < 3 or not line_items:
        return []
    subtotals = named[:-1]
    grand = named[-1]
    if re.search(r"(?i)subtotal|sub\s*total", str(grand.get("product_name") or "")):
        return []
    qty_compared = 0
    for qk in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
        gq = _row_total_metric(grand, qk)
        sub_qs = [_row_total_metric(s, qk) for s in subtotals]
        if gq is None or any(v is None for v in sub_qs):
            continue
        sub_q_sum = sum(v for v in sub_qs if v is not None)
        if abs(sub_q_sum - gq) > 0.51:
            return []
        qty_compared += 1
    if qty_compared < 3:
        return []

    val_specs = (
        ("opening_value", ("opening_value",)),
        ("receipts_value", ("receipts_value", "purchase_value")),
        ("sales_value", ("sales_value",)),
        ("closing_value", ("closing_value",)),
    )
    agree_count = 0
    candidates: List[Tuple[str, Tuple[str, ...], float, float, float]] = []
    for canonical_k, target_keys in val_specs:
        gv = _row_total_metric(grand, canonical_k)
        sub_vs = [_row_total_metric(s, canonical_k) for s in subtotals]
        if gv is None or any(v is None for v in sub_vs):
            continue
        sub_v_sum = round(sum(v for v in sub_vs if v is not None), 2)
        if abs(sub_v_sum - gv) <= 1.5:
            agree_count += 1
            continue
        line_vs = [_row_total_metric(it, canonical_k) for it in line_items if isinstance(it, dict)]
        if not any(v is not None for v in line_vs):
            continue
        line_sum = round(sum(v or 0.0 for v in line_vs), 2)
        if abs(line_sum - sub_v_sum) <= 1.5 and abs(line_sum - gv) > 1.5:
            candidates.append((canonical_k, target_keys, gv, sub_v_sum, line_sum))

    if agree_count < 2 or not candidates:
        return []
    repaired: List[str] = []
    grand_extra = grand.setdefault("extra", {})
    for canonical_k, target_keys, old_v, sub_sum, line_sum in candidates:
        for tk in target_keys:
            if tk in grand or tk in {"opening_value", "sales_value", "closing_value"}:
                grand[tk] = sub_sum
            if isinstance(grand_extra, dict):
                grand_extra[tk] = sub_sum
        repaired.append(canonical_k)
        logger.info(
            "VISION_TABLE GRAND_TOTAL_SUBTOTAL_REPAIR field=%s grand=%s -> subtotal_sum=%s line_sum=%s",
            canonical_k,
            old_v,
            sub_sum,
            line_sum,
        )
    if repaired and isinstance(grand_extra, dict):
        grand_extra["grand_total_subtotal_repaired"] = list(repaired)
    return repaired


def _promote_printed_total_row_money(
    totals: Dict[str, Any],
    totals_rows: Sequence[Dict[str, Any]],
) -> List[str]:
    """Copy printed TOTAL-row sales/closing money into top-level totals.

    Only fills null top-level fields from an already-mapped TOTAL row
    (or from TOTAL raw cells when Rate omission shifted mapped slots).
    Prefers the last TOTAL / GRAND TOTAL when multipage sheets reprint footers.

    When both TOTAL QTY and TOTAL VALUE print, promote them independently:
    qty totals → sales_qty / closing_qty; value totals → sales_value / …
    Never assign a quantity total to sales_value.

    FREE/P.RETURN qty-only sheets print plain ``Total Value`` once per division
    (no grand). Those independent money rows are summed when the last row is
    not a cumulative reprint; ``Total Value (…)`` division banners stay ignored.
    """
    if not isinstance(totals, dict):
        return []
    usable = [
        t
        for t in (totals_rows or [])
        if isinstance(t, dict)
        and not _is_lstsl_footer_label_name(str(t.get("product_name") or ""))
    ]
    # Prefer the last TOTAL / GRAND TOTAL when multipage sheets print a running footer
    # (page-1 subtotal then page-2 cumulative). Also keep blank-name / is_total_row
    # Group Wise footers that never carried the word TOTAL in product_name.
    named = [
        t
        for t in usable
        if re.search(r"TOTAL", str(t.get("product_name") or ""), re.I)
        or bool(t.get("is_total_row"))
        or _looks_like_blank_name_group_wise_total(t)
    ]
    grand = [
        t
        for t in named
        if re.search(r"(?i)grand\s+total", str(t.get("product_name") or ""))
    ]
    # Explicit TOTAL QTY vs TOTAL VALUE (Marg STOCK & SALES STATEMENT).
    qty_total_rows = [
        t
        for t in named
        if _is_printed_qty_total_row_name(str(t.get("product_name") or ""))
    ]
    value_named = [
        t
        for t in named
        if _is_printed_value_total_row_name(str(t.get("product_name") or ""))
    ]
    # Items: N count footer (TOTAL VALUE IN Rs. parked under RATE/opening).
    items_count_rows = [
        t
        for t in usable
        if _is_items_count_footer_name(str(t.get("product_name") or ""))
    ]
    # Plain Total Value / TOTAL: rows (no parenthetical division) on
    # FREE/P.RETURN ANALYSIS grids (phone photos print TOTAL: money footers).
    # Bare TOTAL is not included: a later dashed cumulative total must still win.
    plain_total_value = [
        t
        for t in named
        if re.fullmatch(
            r"(?is)\s*(?:total\s+values?\s*:?|total\s*:)\s*",
            str(t.get("product_name") or "").strip(),
        )
    ]
    # Promote TOTAL QTY first so later money promotion cannot steal qty slots.
    promoted_qty: List[str] = []
    if qty_total_rows:
        qty_printed = qty_total_rows[-1]
        extra_q = totals.setdefault("extra", {})
        if not isinstance(extra_q, dict):
            extra_q = {}
            totals["extra"] = extra_q
        q_extra = (
            qty_printed.get("extra")
            if isinstance(qty_printed.get("extra"), dict)
            else {}
        )
        force_qty = bool(q_extra.get("marg_footer_qty_remap"))
        # Sale Return must never become sales_qty; Total Received ≠ closing.
        sale_ret_block = None
        try:
            if q_extra.get("sale_return") not in (None, ""):
                sale_ret_block = float(q_extra.get("sale_return"))
        except (TypeError, ValueError):
            sale_ret_block = None
        recv_block = None
        for cand in (
            q_extra.get("total_receive_qty"),
            q_extra.get("total_stock"),
        ):
            try:
                if cand not in (None, ""):
                    recv_block = float(cand)
                    break
            except (TypeError, ValueError):
                continue

        for key in ("opening_qty", "sales_qty", "closing_qty", "purchase_qty"):
            raw = qty_printed.get(key)
            try:
                val = float(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                val = None
            if val is None:
                continue
            if (
                key == "sales_qty"
                and sale_ret_block is not None
                and abs(val - sale_ret_block) < 0.01
            ):
                logger.info(
                    "VISION_TABLE TOTAL_QTY_SKIP sales_qty=sale_return=%s",
                    val,
                )
                continue
            if (
                key == "closing_qty"
                and recv_block is not None
                and abs(val - recv_block) < 0.01
            ):
                logger.info(
                    "VISION_TABLE TOTAL_QTY_SKIP closing_qty=total_receive=%s",
                    val,
                )
                continue
            if force_qty or totals.get(key) is None:
                totals[key] = val
                if key not in promoted_qty:
                    promoted_qty.append(key)
            if key == "sales_qty":
                extra_q["sales_qty"] = val
            if key == "closing_qty":
                extra_q["closing_qty"] = val
        # Total Received is its own band — never alias it as purchase_qty.
        recv = None
        for cand in (
            q_extra.get("total_receive_qty"),
            qty_printed.get("total_qty"),
            qty_printed.get("subtotal_qty"),
            q_extra.get("total_stock"),
        ):
            if cand not in (None, ""):
                recv = cand
                break
        try:
            recv_f = float(recv) if recv not in (None, "") else None
        except (TypeError, ValueError):
            recv_f = None
        if recv_f is not None and (
            force_qty or extra_q.get("total_receive_qty") in (None, "")
        ):
            # Never copy Total Received into closing_qty.
            try:
                close_cur = (
                    float(totals["closing_qty"])
                    if totals.get("closing_qty") not in (None, "")
                    else None
                )
            except (TypeError, ValueError):
                close_cur = None
            if close_cur is not None and abs(close_cur - recv_f) < 0.01:
                totals["closing_qty"] = None
            extra_q["total_receive_qty"] = recv_f
            if "total_receive_qty" not in promoted_qty:
                promoted_qty.append("total_receive_qty")
        order_raw = q_extra.get("order_qty")
        try:
            order_f = float(order_raw) if order_raw not in (None, "") else None
        except (TypeError, ValueError):
            order_f = None
        if order_f is not None and (
            force_qty or extra_q.get("order_qty") in (None, "")
        ):
            extra_q["order_qty"] = order_f
            if "order_qty" not in promoted_qty:
                promoted_qty.append("order_qty")
        if promoted_qty:
            extra_q["total_qty_row_source"] = "vision_table_total_qty"
            logger.info(
                "VISION_TABLE TOTAL_QTY_PROMOTE keys=%s sales_qty=%s closing_qty=%s "
                "total_receive=%s order=%s",
                sorted(promoted_qty),
                totals.get("sales_qty"),
                totals.get("closing_qty"),
                extra_q.get("total_receive_qty"),
                extra_q.get("order_qty"),
            )

    if not grand and len(plain_total_value) >= 2:
        for row in plain_total_value:
            _remap_total_values_money_parked_in_qty(row)
        sales_vals: List[float] = []
        for row in plain_total_value:
            try:
                sv = (
                    float(row["sales_value"])
                    if row.get("sales_value") not in (None, "")
                    else (
                        float(row["sales_qty"])
                        if row.get("sales_qty") not in (None, "")
                        else None
                    )
                )
            except (TypeError, ValueError):
                sv = None
            if sv is not None:
                sales_vals.append(sv)
        use_sum = True
        if len(sales_vals) >= 2:
            prior = sum(sales_vals[:-1])
            last = sales_vals[-1]
            if prior > 0 and (
                abs(last - prior) <= 1.0
                or (last + 1.0 >= prior and last >= max(sales_vals[:-1]))
            ):
                use_sum = False
        if use_sum:
            summed = {
                "product_name": "Total Value",
                "sales_value": None,
                "closing_value": None,
                "opening_value": None,
                "receipts_value": None,
            }
            for key in ("sales_value", "closing_value", "opening_value", "receipts_value"):
                total = 0.0
                hit = False
                for row in plain_total_value:
                    raw = row.get(key)
                    if raw in (None, "") and key == "sales_value":
                        raw = row.get("sales_qty")
                    if raw in (None, "") and key == "closing_value":
                        raw = row.get("closing_qty")
                    if raw in (None, "") and key == "opening_value":
                        raw = row.get("opening_qty")
                    if raw in (None, "") and key == "receipts_value":
                        raw = row.get("receipts_qty") or row.get("purchase_qty")
                    try:
                        num = float(raw) if raw not in (None, "") else None
                    except (TypeError, ValueError):
                        num = None
                    if num is None:
                        continue
                    total = round(total + num, 2)
                    hit = True
                if hit:
                    summed[key] = total
            printed = summed
            logger.info(
                "VISION_TABLE FREE_RETURN_TOTAL_VALUE_SUM rows=%s sales_value=%s",
                len(plain_total_value),
                summed.get("sales_value"),
            )
        else:
            printed = plain_total_value[-1]
    elif grand:
        printed = grand[-1]
    elif value_named:
        printed = value_named[-1]
    elif plain_total_value:
        # Prefer exact Total Value / TOTAL VALUE over ``Total Value (div)``.
        printed = plain_total_value[-1]
    elif items_count_rows:
        printed = items_count_rows[-1]
    else:
        # Never fall back to TOTAL QTY for money promotion.
        non_qty = [
            t
            for t in named
            if not _is_printed_qty_total_row_name(str(t.get("product_name") or ""))
        ]
        printed = non_qty[-1] if non_qty else None
    if not isinstance(printed, dict):
        return promoted_qty
    _remap_total_values_money_parked_in_qty(printed)
    candidates: Dict[str, float] = {}
    for key in (
        "sales_value",
        "closing_value",
        "opening_value",
        "receipts_value",
        "purchase_value",
    ):
        raw = printed.get(key)
        if raw is None and isinstance(printed.get("extra"), dict):
            raw = printed["extra"].get(key)
            if raw is None and key == "receipts_value":
                raw = printed["extra"].get("purchase_value")
            if raw is None and key == "purchase_value":
                raw = printed["extra"].get("receipts_value")
        try:
            val = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            val = None
        if val is not None:
            candidates[key] = val
    # Group Wise TOTAL maps Pur.Value onto purchase_value; mirror to receipts.
    if (
        "purchase_value" in candidates
        and "receipts_value" not in candidates
    ):
        candidates["receipts_value"] = candidates["purchase_value"]
    # Prefer raw-cell Sale Value / Cl Value when present (handles Rate-less TOTAL),
    # but never let a Sale-Value-mirrored raw closing overwrite an absorbed Cl Value.
    raw_money = _money_from_total_raw_cells(printed)
    try:
        sales_cand = (
            float(candidates["sales_value"])
            if candidates.get("sales_value") is not None
            else (
                float(printed["sales_value"])
                if printed.get("sales_value") is not None
                else None
            )
        )
    except (TypeError, ValueError):
        sales_cand = None
    repaired_fields = set(
        (printed.get("extra") or {}).get("grand_total_subtotal_repaired") or []
        if isinstance(printed.get("extra"), dict)
        else []
    )
    for key, val in raw_money.items():
        if key in repaired_fields or (
            key == "purchase_value" and "receipts_value" in repaired_fields
        ):
            continue
        if key == "closing_value" and key in candidates:
            try:
                mapped = float(candidates[key])
                raw_f = float(val)
            except (TypeError, ValueError):
                candidates[key] = val
                continue
            if (
                sales_cand is not None
                and abs(mapped - sales_cand) > 0.01
                and abs(raw_f - sales_cand) <= 0.01
            ):
                continue
            if abs(mapped) >= 0.005 and abs(mapped - raw_f) > 0.01 and abs(mapped) > abs(raw_f):
                continue
        candidates[key] = val
    promoted: List[str] = []
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        totals["extra"] = extra
    printed_extra = (
        printed.get("extra") if isinstance(printed.get("extra"), dict) else {}
    )
    force_value = bool(printed_extra.get("marg_footer_value_remap"))
    # Group Wise / OpValue TOTAL rows print Op+Pur+Sales+Cl together. Those
    # printed footer figures are authoritative — overwrite earlier line-sum
    # fills on totals so reconciliation can compare against the source footer.
    force_printed_footer = bool(
        (
            printed.get("opening_qty") not in (None, "")
            or printed_extra.get("opening_value") not in (None, "")
            or printed.get("opening_value") not in (None, "")
        )
        and (
            printed.get("sales_qty") not in (None, "")
            or printed.get("sales_value") not in (None, "")
        )
        and (
            printed.get("closing_qty") not in (None, "")
            or printed.get("closing_value") not in (None, "")
        )
        and (
            printed_extra.get("purchase_value") not in (None, "")
            or printed.get("purchase_value") not in (None, "")
            or printed.get("receipts_qty") not in (None, "")
            or printed_extra.get("free_in_qty") not in (None, "")
        )
    )
    sale_ret_val = None
    try:
        if printed_extra.get("sale_return_value") not in (None, ""):
            sale_ret_val = float(printed_extra.get("sale_return_value"))
    except (TypeError, ValueError):
        sale_ret_val = None
    for key, val in candidates.items():
        # Sale Return Value (e.g. 442) must never become sales_value / sales_qty.
        if (
            key == "sales_value"
            and sale_ret_val is not None
            and abs(float(val) - sale_ret_val) < 0.01
        ):
            logger.info(
                "VISION_TABLE TOTAL_VALUE_SKIP sales_value=sale_return_value=%s",
                val,
            )
            continue
        cur = totals.get(key)
        if cur is not None and not force_value and not force_printed_footer:
            # Pack|Rate: Closing sometimes mirrored from Sale Value; replace
            # when TOTAL raw/absorbed cells offer a distinct printed closing.
            try:
                cur_f = float(cur)
                val_f = float(val)
                sales_f = (
                    float(totals["sales_value"])
                    if totals.get("sales_value") is not None
                    else sales_cand
                )
            except (TypeError, ValueError):
                continue
            if not (
                key == "closing_value"
                and sales_f is not None
                and abs(cur_f - sales_f) <= 0.01
                and abs(val_f - cur_f) > 0.01
            ):
                continue
            totals[key] = val_f
            promoted.append(key)
            continue
        totals[key] = val
        promoted.append(key)
        # Mirror opening/receipts/sales/closing into extras for UI / Laravel.
        # Qty-only Sale*|Approx Sale Free grids print money only on TOTAL;
        # consumers often read totals.extra.sales_value (same as opening_value).
        _force_extra = force_value or force_printed_footer
        if key == "opening_value" and (
            _force_extra or extra.get("opening_value") in (None, "")
        ):
            extra["opening_value"] = float(val)
        if key == "sales_value" and (
            _force_extra or extra.get("sales_value") in (None, "")
        ):
            extra["sales_value"] = float(val)
            extra["has_printed_sales_value"] = True
        if key == "closing_value" and (
            _force_extra or extra.get("closing_value") in (None, "")
        ):
            extra["closing_value"] = float(val)
        if key == "purchase_value":
            totals["purchase_value"] = float(val)
            extra["purchase_value"] = float(val)
            extra["receipts_value"] = float(val)
            extra["inward_value"] = float(val)
        if key == "receipts_value":
            extra["receipts_value"] = float(val)
            if _force_extra or extra.get("purchase_value") in (None, ""):
                extra["purchase_value"] = float(val)
            if _force_extra or totals.get("purchase_value") in (None, ""):
                totals["purchase_value"] = float(val)
            extra["inward_value"] = float(val)
    # Group Wise / OpValue TOTAL rows carry Op/Pur/Sales/Cl qty on the same
    # printed footer as money — prefer printed footer over line-sum fills.
    for qty_key, aliases in (
        ("opening_qty", ("opening_qty",)),
        ("receipts_qty", ("receipts_qty", "purchase_qty")),
        ("sales_qty", ("sales_qty",)),
        ("closing_qty", ("closing_qty",)),
    ):
        raw_q = None
        for alias in aliases:
            raw_q = printed.get(alias)
            if raw_q in (None, "") and isinstance(printed_extra, dict):
                raw_q = printed_extra.get(alias)
            if raw_q not in (None, ""):
                break
        try:
            qty_f = float(raw_q) if raw_q not in (None, "") else None
        except (TypeError, ValueError):
            qty_f = None
        if qty_f is None:
            continue
        if (
            totals.get(qty_key) not in (None, "")
            and not force_printed_footer
        ):
            continue
        totals[qty_key] = qty_f
        if qty_key == "receipts_qty":
            totals["purchase_qty"] = qty_f
            extra["receipts_qty"] = qty_f
        else:
            extra[qty_key] = qty_f
        if qty_key not in promoted:
            promoted.append(qty_key)
    # Free In / Free Out footer qty when printed on the TOTAL row.
    for free_key in ("free_in_qty", "free_out_qty"):
        raw_f = printed_extra.get(free_key) if isinstance(printed_extra, dict) else None
        if raw_f in (None, ""):
            raw_f = printed.get(free_key)
        try:
            free_f = float(raw_f) if raw_f not in (None, "") else None
        except (TypeError, ValueError):
            free_f = None
        if free_f is None:
            continue
        if extra.get(free_key) not in (None, "") and not force_printed_footer:
            continue
        extra[free_key] = free_f
        if free_key not in promoted:
            promoted.append(free_key)
    if force_printed_footer:
        extra["printed_values_authoritative"] = True
        extra["footer_financial_complete"] = True
        extra["footer_financial_source"] = "vision_table_total_row"
        printed_row = {
            k: totals.get(k)
            for k in (
                "opening_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
                "opening_value",
                "purchase_value",
                "receipts_value",
                "sales_value",
                "closing_value",
            )
            if totals.get(k) not in (None, "")
            or extra.get(k) not in (None, "")
        }
        for k in ("opening_value", "purchase_value", "receipts_value"):
            if printed_row.get(k) in (None, "") and extra.get(k) not in (None, ""):
                printed_row[k] = extra.get(k)
        if printed_row:
            extra["printed_total_row"] = printed_row
    if sale_ret_val is not None and extra.get("sale_return_value") in (None, ""):
        extra["sale_return_value"] = sale_ret_val
    # Items: N keeps RATE-column TOTAL VALUE off sales_value.
    try:
        rate_total = (
            float(printed_extra["total_value"])
            if printed_extra.get("total_value") not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        rate_total = None
    if rate_total is not None and extra.get("total_value") in (None, ""):
        extra["total_value"] = rate_total
        src = printed_extra.get("total_value_source")
        if src and extra.get("total_value_source") in (None, ""):
            extra["total_value_source"] = src
        if "total_value" not in promoted:
            promoted.append("total_value")
    # Combined TOTAL row (qty|value in one bar): promote qty when no separate
    # TOTAL QTY row existed. Never overwrite an already-printed qty total.
    if not qty_total_rows and isinstance(printed, dict):
        combo_qty: List[str] = []
        for key in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
            raw = printed.get(key)
            if raw in (None, "") and isinstance(printed.get("extra"), dict):
                raw = printed["extra"].get(key)
            try:
                val = float(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                val = None
            if val is None:
                continue
            # Reject money parked in qty (paisa / huge vs identity already kept).
            if abs(val - int(val)) > 0.001 and abs(val) >= 1.0:
                continue
            if totals.get(key) in (None, ""):
                totals[key] = val
                combo_qty.append(key)
            if key == "receipts_qty" and extra.get("receipts_qty") in (None, ""):
                extra["receipts_qty"] = val
            if key in ("opening_qty", "sales_qty", "closing_qty"):
                if extra.get(key) in (None, ""):
                    extra[key] = val
        if combo_qty:
            extra["total_qty_row_source"] = (
                extra.get("total_qty_row_source") or "vision_table_combined_total"
            )
            logger.info(
                "VISION_TABLE COMBINED_TOTAL_QTY_PROMOTE keys=%s "
                "opening=%s receipts=%s sales=%s closing=%s",
                sorted(combo_qty),
                totals.get("opening_qty"),
                totals.get("receipts_qty"),
                totals.get("sales_qty"),
                totals.get("closing_qty"),
            )
            for key in combo_qty:
                if key not in promoted:
                    promoted.append(key)
    if promoted_qty:
        for key in promoted_qty:
            if key not in promoted:
                promoted.append(key)
    return promoted


def _compare_line_sums_to_printed_total(
    line_items: Sequence[Dict[str, Any]],
    totals_rows: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Report sum-vs-printed-TOTAL discrepancies without rewriting rows."""
    fields = (
        ("opening_qty", "opening_qty"),
        ("opening_value", "opening_value"),
        ("receipts_qty", "receipts_qty"),
        ("receipts_value", "receipts_value"),
        ("sales_qty", "sales_qty"),
        ("sales_value", "sales_value"),
        ("closing_qty", "closing_qty"),
        ("closing_value", "closing_value"),
    )

    def _num(item: Dict[str, Any], key: str) -> float:
        if key == "opening_value":
            extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            raw = item.get("opening_value")
            if raw is None:
                raw = extra.get("opening_value")
        elif key == "receipts_value":
            extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            raw = item.get("receipts_value")
            if raw is None:
                raw = extra.get("purchase_value") or extra.get("receipts_value")
        else:
            raw = item.get(key)
        try:
            return float(raw or 0.0)
        except (TypeError, ValueError):
            return 0.0

    # Prefer a real TOTAL row — never treat LstSL footer money labels as TOTAL.
    # Prefer last GRAND TOTAL when several TOTAL rows exist.
    # When TOTAL QTY + TOTAL VALUE both print, merge qty from QTY and money
    # from VALUE — never compare line qty sums against the value footer.
    usable = [
        t
        for t in (totals_rows or [])
        if isinstance(t, dict)
        and not _is_lstsl_footer_label_name(str(t.get("product_name") or ""))
    ]
    named = [
        t
        for t in usable
        if re.search(r"TOTAL", str(t.get("product_name") or ""), re.I)
        or bool(t.get("is_total_row"))
        or _looks_like_blank_name_group_wise_total(t)
    ]
    grand = [
        t
        for t in named
        if re.search(r"(?i)grand\s+total", str(t.get("product_name") or ""))
    ]
    qty_named = [
        t
        for t in named
        if _is_printed_qty_total_row_name(str(t.get("product_name") or ""))
    ]
    value_named = [
        t
        for t in named
        if _is_printed_value_total_row_name(str(t.get("product_name") or ""))
    ]
    printed = (
        grand[-1]
        if grand
        else (
            value_named[-1]
            if value_named
            else (named[-1] if named else (usable[-1] if usable else None))
        )
    )
    if not isinstance(printed, dict):
        return {"compared": False, "reason": "no_printed_total"}
    # Snapshot qty footer before any money remap of the value row.
    qty_printed = qty_named[-1] if qty_named else None
    _remap_total_values_money_parked_in_qty(printed)

    line_sums = {
        k: round(sum(_num(i, k) for i in line_items if isinstance(i, dict)), 2)
        for k, _ in fields
    }
    printed_vals = {k: round(_num(printed, k), 2) for k, _ in fields}
    if isinstance(qty_printed, dict):
        for qty_k in (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
        ):
            qv = _num(qty_printed, qty_k)
            if abs(qv) >= 0.001:
                printed_vals[qty_k] = round(qv, 2)
    # Footer-only remap: money parked in a TOTAL qty cell (e.g. OP.STK total
    # holding opening stock value) — move into the paired value for compare.
    # Skip when Cl Value already has paisa money: Pack|Rate|…|Cl Value totals
    # print large aggregate Opening/Receipt/Sales qtys that must stay qty.
    closing_val_has_paisa = False
    try:
        raw_cv = printed.get("closing_value")
        if raw_cv is None and isinstance(printed.get("extra"), dict):
            raw_cv = printed["extra"].get("closing_value")
        if raw_cv is not None and abs(float(raw_cv) - int(float(raw_cv))) > 0.001:
            closing_val_has_paisa = abs(float(raw_cv)) >= 1.0
    except (TypeError, ValueError):
        closing_val_has_paisa = False
    remapped_value_fields = set()
    if not closing_val_has_paisa:
        for qty_k, val_k in (
            ("opening_qty", "opening_value"),
            ("receipts_qty", "receipts_value"),
            ("sales_qty", "sales_value"),
            ("closing_qty", "closing_value"),
        ):
            q = printed_vals.get(qty_k, 0.0)
            v = printed_vals.get(val_k, 0.0)
            if _looks_money(q) and abs(v) < 0.001:
                printed_vals[val_k] = q
                printed_vals[qty_k] = 0.0
                remapped_value_fields.add(val_k)
    diffs: Dict[str, float] = {}
    for k, _ in fields:
        if abs(line_sums[k] - printed_vals[k]) <= 0.51:
            continue
        # Unread footer qty (blank/0) is not a line-sum error.
        if k.endswith("_qty") and abs(printed_vals[k]) < 0.001:
            continue
        # Money was only in the qty footer cell — no printed value total to
        # score against (LMS1 has no OP value column on rows).
        if k in remapped_value_fields:
            continue
        diffs[k] = round(line_sums[k] - printed_vals[k], 2)

    # Sale|Closing|Cl Value sheets sometimes print the Cl Value aggregate under
    # Closing (and an unrelated Sales footer). Annotate — never rewrite digits.
    source_footer_notes: List[str] = []
    try:
        printed_cq = float(printed_vals.get("closing_qty") or 0.0)
        line_cq = float(line_sums.get("closing_qty") or 0.0)
        line_cv = float(line_sums.get("closing_value") or 0.0)
        printed_sq = float(printed_vals.get("sales_qty") or 0.0)
        line_sq = float(line_sums.get("sales_qty") or 0.0)
    except (TypeError, ValueError):
        printed_cq = line_cq = line_cv = printed_sq = line_sq = 0.0
    if (
        "closing_qty" in diffs
        and abs(printed_cq - line_cv) <= 1.0
        and abs(printed_cq - line_cq) > 0.51
        and abs(line_cv) >= 1.0
    ):
        source_footer_notes.append(
            "printed_closing_qty_matches_line_closing_value"
        )
    if (
        "sales_qty" in diffs
        and abs(printed_sq) >= 1.0
        and abs(line_sq) >= 1.0
        and abs(printed_sq) > max(abs(line_sq) * 5.0, abs(line_sq) + 50.0)
    ):
        source_footer_notes.append("printed_sales_qty_total_inconsistent_with_rows")

    # Monetary discrepancies always make ok=false. Annotate when line money is
    # missing on a qty-only grid vs actually mismatched product values.
    def _has_printed_value_col(val_key: str) -> bool:
        fs_keys = (
            ("receipts_value", "purchase_value")
            if val_key == "receipts_value"
            else (val_key,)
        )
        for li in line_items:
            if not isinstance(li, dict):
                continue
            lex = li.get("extra") if isinstance(li.get("extra"), dict) else {}
            lfs = lex.get("field_source") if isinstance(lex.get("field_source"), dict) else {}
            if any(lfs.get(fk) == "printed" for fk in fs_keys):
                return True
        return False

    printed_ex = printed.get("extra") if isinstance(printed.get("extra"), dict) else {}
    value_only_diffs = {
        k: v for k, v in diffs.items() if k.endswith("_value")
    }
    qty_diffs = {k: v for k, v in diffs.items() if k.endswith("_qty")}
    qty_only_value_footer = bool(
        remapped_value_fields
        or printed_ex.get("remapped_qty_to_value_footer")
        or printed_ex.get("labeled_kv_footer")
        or printed_ex.get("ssa_purchase_value_footer_physical")
        or re.search(
            r"(?i)total\s+values?\b|based\s+on\s+prate|\bvalues?\s+in\s+rs\b",
            str(printed.get("product_name") or ""),
        )
    )
    if value_only_diffs and qty_only_value_footer:
        for vk in list(value_only_diffs):
            if abs(float(line_sums.get(vk) or 0.0)) < 0.005 and not _has_printed_value_col(vk):
                diffs.pop(vk, None)
        value_only_diffs = {k: v for k, v in diffs.items() if k.endswith("_value")}
    ok = not diffs
    line_value_status = "matched"
    if value_only_diffs:
        line_nonzero = any(
            abs(float(line_sums.get(k) or 0.0)) >= 0.005 for k in value_only_diffs
        )
        if qty_only_value_footer and not line_nonzero:
            line_value_status = "missing_on_qty_only_lines"
            source_footer_notes.append("line_values_missing_qty_only_grid")
        else:
            line_value_status = "mismatch"
            source_footer_notes.append("line_value_sum_mismatch")
    elif qty_only_value_footer and any(
        abs(float(printed_vals.get(vk) or 0.0)) >= 0.005
        and abs(float(line_sums.get(vk) or 0.0)) < 0.005
        and not _has_printed_value_col(vk)
        for vk in ("opening_value", "receipts_value", "sales_value", "closing_value")
    ):
        line_value_status = "missing_on_qty_only_lines"
        source_footer_notes.append("line_values_missing_qty_only_grid")
    # Unread value columns are not numeric discrepancies. A qty-only grid
    # whose rows carry no printed value column still fails against a money
    # footer. A printed value column that matches is left as a pass.
    physical_value_footer = bool(
        printed_ex.get("ssa_purchase_value_footer_physical")
    )
    if (
        line_value_status == "missing_on_qty_only_lines"
        and not physical_value_footer
        and not any(
            _has_printed_value_col(vk)
            for vk in (
                "opening_value",
                "receipts_value",
                "sales_value",
                "closing_value",
            )
        )
    ):
        ok = False
    if qty_diffs:
        source_footer_notes.append("qty_sum_discrepancy")

    out: Dict[str, Any] = {
        "compared": True,
        "line_sums": line_sums,
        "printed_total": printed_vals,
        "discrepancies": diffs,
        "ok": ok,
        "line_value_status": line_value_status,
    }
    if source_footer_notes:
        out["source_footer_notes"] = source_footer_notes
        if not ok or any(
            note != "line_values_missing_qty_only_grid"
            for note in source_footer_notes
        ):
            out["source_footer_inconsistent"] = True
    return out


def _validate_final_totals_against_printed(
    result: Dict[str, Any],
    totals_rows: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Ensure printed TOTAL money landed on final totals.* (not qty / missing).

    Never invents amounts. Sets ok=false when final sales/closing value is
    missing or still equals the line qty sum while printed money exists.
    """
    validation = (
        ((result.get("totals") or {}).get("extra") or {}).get("printed_total_validation")
        if isinstance(result.get("totals"), dict)
        else None
    )
    if not isinstance(validation, dict):
        validation = {"compared": False}
    compare = _compare_line_sums_to_printed_total(
        result.get("line_items") or [], totals_rows
    )
    validation.update(compare)
    printed = compare.get("printed_total") or {}
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    reasons: List[str] = list(validation.get("source_footer_notes") or [])

    def _f(val: Any) -> Optional[float]:
        try:
            return float(val) if val not in (None, "") else None
        except (TypeError, ValueError):
            return None

    printed_sv = _f(printed.get("sales_value"))
    printed_cv = _f(printed.get("closing_value"))
    final_sv = _f(totals.get("sales_value"))
    final_cv = _f(totals.get("closing_value"))
    qty_sum = 0.0
    for it in result.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        try:
            qty_sum += float(it.get("sales_qty") or 0)
        except (TypeError, ValueError):
            pass

    # Monetary discrepancies from compare already force ok=false. Also fail when
    # printed money never landed on final totals.
    ok = bool(validation.get("ok"))
    printed_totals_transferred = True
    if printed_sv is not None and abs(printed_sv) >= 1.0:
        if final_sv is None:
            ok = False
            printed_totals_transferred = False
            reasons.append("final_sales_value_missing")
        elif abs(final_sv - printed_sv) > 0.51:
            ok = False
            printed_totals_transferred = False
            if abs(final_sv - qty_sum) < 0.51:
                reasons.append("final_sales_value_is_qty_sum")
            else:
                reasons.append("final_sales_value_mismatch")
    if printed_cv is not None and abs(printed_cv) >= 1.0:
        if final_cv is None:
            ok = False
            printed_totals_transferred = False
            reasons.append("final_closing_value_missing")
        elif abs(final_cv - printed_cv) > 0.51:
            ok = False
            printed_totals_transferred = False
            reasons.append("final_closing_value_mismatch")

    # Opening / inward money must also land when printed on Total Values.
    printed_ov = _f(printed.get("opening_value"))
    printed_rv = _f(printed.get("receipts_value"))
    final_ov = _f(totals.get("opening_value"))
    if final_ov is None:
        final_ov = _f((totals.get("extra") or {}).get("opening_value"))
    final_rv = _f(totals.get("receipts_value"))
    if final_rv is None:
        tex = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
        final_rv = _f(tex.get("receipts_value") or tex.get("inward_value"))
    if printed_ov is not None and abs(printed_ov) >= 1.0 and (
        final_ov is None or abs(final_ov - printed_ov) > 0.51
    ):
        ok = False
        printed_totals_transferred = False
        reasons.append("final_opening_value_missing_or_mismatch")
    if printed_rv is not None and abs(printed_rv) >= 1.0 and (
        final_rv is None or abs(final_rv - printed_rv) > 0.51
    ):
        ok = False
        printed_totals_transferred = False
        reasons.append("final_receipts_value_missing_or_mismatch")

    if printed_totals_transferred and (
        printed_sv is not None or printed_cv is not None
    ):
        reasons.append("printed_totals_extracted")

    validation["ok"] = ok
    validation["printed_totals_transferred"] = printed_totals_transferred
    if reasons:
        # Dedupe while preserving order.
        seen = set()
        ordered = []
        for note in reasons:
            if note in seen:
                continue
            seen.add(note)
            ordered.append(note)
        validation["source_footer_notes"] = ordered
        if not ok:
            validation["source_footer_inconsistent"] = True
    validation["final_totals"] = {
        "opening_value": final_ov,
        "receipts_value": final_rv,
        "sales_value": final_sv,
        "closing_value": final_cv,
    }
    return validation


def _maybe_repair_shifted_qty_row(
    item: Dict[str, Any],
    *,
    printed_fields: Optional[Sequence[str]] = None,
) -> bool:
    """Repair a common Vision left-shift on dense Monthly SS rows.

    Symptom: Purchase/Goods Ret unread, Goods Ret cell holds Total In, Total
    cell holds Sale, Sale/Balance empty or garbage. Never invents Balance —
    only reassigns already-read numbers to the correct canonical fields.
    """
    printed = set(printed_fields or [])
    if "total_qty" not in printed or "sales_qty" not in printed:
        return False
    extra = item.setdefault("extra", {})
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False

    # Only when Sale is missing and Total In appears parked in sales_return.
    if fs.get("sales_qty") == "printed" and item.get("sales_qty") not in (None, ""):
        return False
    if fs.get("closing_qty") == "printed" and item.get("closing_qty") not in (None, ""):
        # Closing was read — do not reshuffle; risk corrupting a good row.
        return False
    if fs.get("sales_return_qty") != "printed":
        return False
    if fs.get("total_qty") != "printed":
        return False

    try:
        sret = float(extra.get("sale_return"))
        total = float(extra.get("total_stock"))
    except (TypeError, ValueError):
        return False
    if sret <= total:
        return False

    # Reassign: Total In <- old sales_return; Sale <- old total; Goods Ret unknown.
    logger.info(
        "STOCK_VISION_SHIFT_REPAIR product=%s sale_return=%s total=%s "
        "-> total=%s sales=%s",
        str(item.get("product_name") or "")[:60],
        sret,
        total,
        sret,
        total,
    )
    extra["total_stock"] = sret
    item["sales_qty"] = total
    fs["total_qty"] = "printed"
    fs["sales_qty"] = "printed"
    extra["sale_return"] = None
    fs["sales_return_qty"] = "missing"
    extra["shift_repair"] = {
        "from_sale_return": sret,
        "from_total": total,
        "to_total": sret,
        "to_sales": total,
    }
    return True


def _is_garbage_qty_token(raw: Any) -> bool:
    """True for Vision placeholders like p2/p3/p19 mistaken for Balance qty."""
    if raw is None:
        return False
    text = str(raw).strip()
    if not text:
        return False
    return bool(_GARBAGE_QTY_TOKEN.match(text))


def _empty_item() -> Dict[str, Any]:
    return {
        "product_code": None,
        "product_name": None,
        "packing": None,
        "opening_qty": 0.0,
        "receipts_qty": 0.0,
        "sales_qty": 0.0,
        "sales_value": 0.0,
        "closing_qty": None,
        "closing_value": 0.0,
        "extra": {},
    }


def _realign_cells_skipping_absent_pack(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
) -> List[Any]:
    """TOTAL rows often omit packing; shift numeric cells left into qty/value cols.

    Only runs when the pack column holds a number (not a pack token). Does not
    invent values — only moves printed cells to the columns they belong in.
    """
    pack_idx = next(
        (
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict) and c.get("canonical") == "pack"
        ),
        None,
    )
    if pack_idx is None:
        # No PACK column: Vision sometimes emits a stray blank cell right after
        # the label ("Quantity", null, 1966, ...) which pushes every figure one
        # column right. Shift left only when the identity proves it:
        # the Total column then equals the sum of the columns before it.
        def _canon_idx(name: str) -> Optional[int]:
            for c in columns:
                if isinstance(c, dict) and c.get("canonical") == name:
                    try:
                        return int(c["col_index"])
                    except (TypeError, ValueError, KeyError):
                        return None
            return None

        open_i = _canon_idx("opening_qty")
        total_i = _canon_idx("total_qty")
        if (
            open_i is not None
            and total_i is not None
            and open_i < total_i < len(cells)
            and cells[open_i] in (None, "")
        ):
            def _n(v: Any) -> Optional[float]:
                try:
                    return float(str(v).replace(",", ""))
                except (TypeError, ValueError):
                    return None

            shifted = list(cells[:open_i]) + list(cells[open_i + 1 :]) + [None]
            parts = [_n(shifted[i]) for i in range(open_i, total_i)]
            total_v = _n(shifted[total_i])
            if (
                total_v is not None
                and all(p is not None for p in parts)
                and abs(sum(parts) - total_v) < 0.5
            ):
                return shifted
        return cells
    if pack_idx >= len(cells):
        return cells
    kind = _classify_layout_cell(cells[pack_idx])
    if kind not in {"number", "serial_or_small_int"}:
        return cells
    # Insert a blank pack slot and drop the trailing overflow cell.
    out = list(cells)
    out.insert(pack_idx, None)
    return out[: len(cells)]


def _extract_unlabeled_pack_token(
    cells: List[Any],
    columns: Sequence[Dict[str, Any]],
    column_count: int,
    *,
    inplace: bool = False,
) -> Tuple[List[Any], Optional[str]]:
    """Pull a pack token that Vision put between product and SALE when PACK is not a header.

    SALE/CLOSING-only sheets often print packing inside ITEM DESCRIPTION without a
    PACK column. Extra pack cells shift qty/value into the wrong headers.

    Handles both pre-truncate overflow (len > column_count) and post-truncate
    cases where the pack token sits in the first qty column.

    Also pulls OCR-garbled solid packs (60S→608 / 30S→308) on SSA-style grids
    when STOCK_VISION_SSA_GARBLED_PACK is on and the product name is TAB/CAP.
    """
    has_pack_col = any(
        isinstance(c, dict) and c.get("canonical") == "pack" for c in columns
    )
    if has_pack_col:
        return cells, None
    product_idx = next(
        (
            int(c["col_index"])
            for c in columns
            if isinstance(c, dict) and c.get("canonical") == "product_name"
        ),
        0,
    )
    pack_idx = product_idx + 1
    if pack_idx >= len(cells):
        return cells, None
    raw_pack = str(cells[pack_idx] or "").strip()
    product_name = (
        str(cells[product_idx] or "").strip() if product_idx < len(cells) else ""
    )
    pack_token: Optional[str] = None
    pack_kind = _classify_layout_cell(cells[pack_idx])
    if pack_kind == "pack":
        pack_token = raw_pack or None
    elif (
        pack_kind == "serial_or_small_int"
        and column_count > 0
        and len(cells) > column_count
        and raw_pack
    ):
        # 60 / 30 left in the unlabeled pack slot after 60' lost its apostrophe.
        pack_token = raw_pack
        logger.info(
            "VISION_TABLE NUMERIC_PACK_PEEL product=%r pack=%r",
            product_name[:60],
            raw_pack,
        )
    elif (
        _ssa_garbled_pack_repair_enabled()
        and raw_pack
        and _SOLID_FORM_NAME.search(product_name)
    ):
        normalized = _normalize_garbled_pack_token(raw_pack, product_name)
        if (
            normalized != raw_pack
            and _classify_layout_cell(normalized) == "pack"
        ):
            pack_token = normalized
            logger.info(
                "STOCK_VISION_SSA_GARBLED_PACK product=%r raw=%r -> %r",
                product_name[:60],
                raw_pack,
                normalized,
            )
    # RATE|OPENING sheets: Vision parks "HIMALAY 1*60" / free-text pack in RATE
    # while the real unit rate sits in the next cell — peel even when classify
    # calls the token "product".
    if not pack_token and _rate_pack_peel_enabled() and raw_pack:
        rate_col = next(
            (
                int(c["col_index"])
                for c in columns
                if isinstance(c, dict) and c.get("canonical") == "rate"
            ),
            None,
        )
        kind = _classify_layout_cell(cells[pack_idx])
        nxt = cells[pack_idx + 1] if pack_idx + 1 < len(cells) else None
        nxt_kind = (
            _classify_layout_cell(nxt) if nxt not in (None, "") else "empty"
        )
        if (
            rate_col is not None
            and pack_idx == rate_col
            and nxt_kind in {"number", "serial_or_small_int"}
            and (
                _looks_money(nxt, raw_text=str(nxt))
                or ("." in str(nxt) and nxt_kind == "number")
            )
            and (
                # Free-text / labeled pack in RATE, or bare tablet/cap count
                # (60 / 30) with the real unit rate in the next cell.
                kind not in {"number", "serial_or_small_int", "empty", "total"}
                or (
                    kind == "serial_or_small_int"
                    and _looks_money(nxt, raw_text=str(nxt))
                    and bool(_SOLID_FORM_NAME.search(product_name))
                    # Next must be unit PTR (not opening/closing money).
                    and 1.0
                    <= abs(float(str(nxt).replace(",", "")))
                    < 1000.0
                )
            )
        ):
            pack_token = raw_pack
            logger.info(
                "VISION_TABLE RATE_PACK_PEEL product=%r pack=%r next=%r",
                product_name[:60],
                raw_pack[:40],
                str(nxt)[:20],
            )
    if (
        not pack_token
        and inplace
        and _loose_pack_token(raw_pack)
    ):
        pack_token = raw_pack
    if not pack_token:
        return cells, None
    # Continuation carry: the pack token occupies the OPENING slot of a
    # header-aligned row. Clearing it keeps RECEIPT/ISSUE/CLOSING in place.
    # Shifting would move the printed closing into ISSUE.
    if inplace and column_count > 0 and len(cells) <= column_count:
        out = list(cells)
        out[pack_idx] = None
        logger.info(
            "VISION_TABLE PACK_IN_OPENING_KEPT_COLUMNS product=%r pack=%r",
            product_name[:60],
            str(pack_token)[:40],
        )
        return out, pack_token
    out = list(cells[:pack_idx]) + list(cells[pack_idx + 1 :])
    # After removing pack, pad/truncate to the header column_count.
    if column_count > 0:
        if len(out) < column_count:
            out = out + [None] * (column_count - len(out))
        elif len(out) > column_count:
            out = out[:column_count]
    return out, pack_token

def _apply_fields_to_item(
    fields: Dict[str, Optional[str]],
    *,
    unreadable_cols: set,
    col_to_canon: Dict[int, str],
    row_index: int,
    printed_fields: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    item = _empty_item()
    field_source: Dict[str, str] = {}
    unreadable_fields: List[str] = []
    printed = set(printed_fields or [])

    for canon, raw in fields.items():
        if canon == "ignore":
            continue
        is_name = canon in {"product_name", "pack", "batch", "product_code"}
        missing = raw is None or str(raw).strip() == ""

        if is_name:
            text = None if missing else str(raw).strip()
            if canon == "product_code":
                if text:
                    item["product_code"] = text
                field_source["product_code"] = "missing" if missing else "printed"
                continue
            if canon == "product_name" and text:
                # Division banner glued into first Item cell:
                # "HIMALAYA ZANDRA\nARJUNA TAB" → keep SKU only.
                parts = [p.strip() for p in re.split(r"[\n\r]+", text) if p.strip()]
                if len(parts) >= 2:
                    productish = [
                        p
                        for p in parts
                        if re.search(
                            r"(?i)TAB|CAP|SYP|SYR|DROP|ML|GM|GEL|LIQ|WASH|GRAN|CREAM",
                            p,
                        )
                    ]
                    banners = [
                        p
                        for p in parts
                        if re.search(
                            r"(?i)HIMALAYA|ZANDRA|WELLNESS|DIVISION|DRUG\s*CO",
                            p,
                        )
                        and p not in productish
                    ]
                    if productish:
                        text = " ".join(productish)
                    elif banners:
                        text = " ".join(p for p in parts if p not in banners) or text
                item["product_name"] = text
            elif canon == "product_name":
                item["product_name"] = text
            elif canon == "pack":
                if text and _pack_cell_is_company_banner(text):
                    logger.info(
                        "STOCK_VISION_PACK_CELL_COMPANY_BANNER cleared text=%r",
                        text,
                    )
                    text = None
                    missing = True
                item["packing"] = text
            else:
                item.setdefault("extra", {})["batch"] = text
            field_source[canon] = "missing" if missing else "printed"
            continue

        # Numeric canonicals — reject Vision placeholders like Balance="p3".
        if (not isinstance(raw, (int, float))) and _is_garbage_qty_token(raw):
            field_source[canon] = "missing"
            if canon not in unreadable_fields:
                unreadable_fields.append(canon)
            if canon in _TOP_LEVEL_QTY:
                if canon == "closing_qty":
                    item["closing_qty"] = None
                else:
                    item[_TOP_LEVEL_QTY[canon]] = 0.0
            elif canon in _EXTRA_FIELDS:
                item.setdefault("extra", {})[_EXTRA_FIELDS[canon]] = None
            continue

        marker: Optional[str] = None
        if canon.endswith("_qty") or canon in {
            "opening_qty",
            "purchase_qty",
            "sales_qty",
            "closing_qty",
            "other_outward_qty",
        }:
            parsed, marker = parse_qty_with_stock_marker(
                raw, allow_internal_spaces=True
            )
        else:
            parsed = parse_number(raw, allow_internal_spaces=True)

        if missing or parsed is None:
            src = "missing"
            if canon == "closing_qty":
                item["closing_qty"] = None
            elif canon in _TOP_LEVEL_QTY:
                item[_TOP_LEVEL_QTY[canon]] = 0.0
            elif canon in _EXTRA_FIELDS:
                item.setdefault("extra", {})[_EXTRA_FIELDS[canon]] = None
            field_source[canon] = src
            continue

        value = float(parsed)
        src = "printed"
        field_source[canon] = src

        if canon in _TOP_LEVEL_QTY:
            item[_TOP_LEVEL_QTY[canon]] = value
            if canon == "opening_value":
                item.setdefault("extra", {})["opening_value"] = value
        elif canon in _EXTRA_FIELDS:
            item.setdefault("extra", {})[_EXTRA_FIELDS[canon]] = value
        # Preserve printed N/E stock-status markers (never discard as missing).
        if marker:
            ex = item.setdefault("extra", {})
            if isinstance(ex, dict):
                ex["stock_status_marker"] = marker
                ex.setdefault("stock_status_markers", {})
                if isinstance(ex["stock_status_markers"], dict):
                    ex["stock_status_markers"][canon] = marker
                if marker == "N":
                    ex["non_moving_stock"] = True
                elif marker == "E":
                    ex["short_expiry_stock"] = True

    # Columns not printed on the document stay missing — never invent them.
    # purchase_qty maps onto top-level receipts_qty. Do not stamp receipts_* as
    # missing (or clear the value) when purchase_* was printed — read_row_fields
    # treats any alias marked missing as None for the whole canonical.
    for absent in (
        "opening_qty",
        "opening_value",
        "purchase_qty",
        "purchase_value",
        "receipts_qty",
        "receipts_value",
        "closing_qty",
        "sales_return_qty",
        "purchase_return_qty",
        "expiry_damage_qty",
        "total_qty",
        "free_in_qty",
        "free_out_qty",
    ):
        if not printed or absent in printed or absent in field_source:
            continue
        if absent == "receipts_qty" and "purchase_qty" in printed:
            continue
        if absent == "purchase_qty" and "receipts_qty" in printed:
            continue
        if absent == "receipts_value" and "purchase_value" in printed:
            continue
        if absent == "purchase_value" and "receipts_value" in printed:
            continue
        field_source[absent] = "missing"
        if absent == "closing_qty":
            item["closing_qty"] = None
        elif absent == "opening_qty":
            item["opening_qty"] = None
        elif absent in {"purchase_qty", "receipts_qty"}:
            item["receipts_qty"] = None
        elif absent in _EXTRA_FIELDS:
            # field_source already says missing — do not invent null sale_return /
            # exp_damage keys (identity would treat those columns as present).
            continue
        elif absent in {"opening_value", "purchase_value", "receipts_value"}:
            item.setdefault("extra", {})[absent] = None

    for col_idx, canon in col_to_canon.items():
        if col_idx in unreadable_cols and canon and canon != "ignore":
            if canon not in unreadable_fields:
                unreadable_fields.append(canon)

    extra = item.setdefault("extra", {})
    extra["field_source"] = field_source
    extra["unreadable_fields"] = unreadable_fields
    extra["vision_row_index"] = int(row_index)
    return item


_PRODUCT_HEADER_HINTS = frozenset(
    {
        "product",
        "product name",
        "item",
        "item name",
        "item description",
        "particulars",
        "description",
        "medicine name",
        "drug name",
    }
)

# Letterhead / banner lines Vision sometimes emits as fake product rows.
_NON_PRODUCT_ROW_NAME = re.compile(
    r"(?ix)^\s*(?:"
    r"from\s+\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    r"|to\s+\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    # Period fragments: "01-08-2026 to 31-08-2026" or OCR "6 to 31-08-2026"
    r"|(?:from\s+)?\d{1,2}(?:[-/]\d{1,2}(?:[-/]\d{2,4})?)?\s+to\s+\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    r"|last\s*6\s*months"
    r"|non\s*moving\s*product"
    r"|stock[_\s-]*statement"
    r"|undo|redo|sheet\s*\d+"
    r"|edit\s*selection"
    r")\b"
    r"|(?:apt\.|nagar|wadi|road|street|surat|mumbai|pincode|pin\s*code)"
    r"|(?:^\s*(?:nt|to)\s*$)"
)

# Never a product name, even if Vision filled zeros as "printed".
# Bare division banners only — keep SKUs like "AY HIMALAYA ZANDRA".
_ALWAYS_NON_PRODUCT_NAME = re.compile(
    r"(?ix)"
    r"(?:=>)|"  # OCR arrow junk from logo/header lines
    r"^(?:the\s+)?(?:himalaya\s+)?(?:zandra|zeal|zenith|otx|pure\s*hands)"
    r"(?:\s+div(?:ision|\.)?)?\s*$|"
    r"\bdivision\b|"
    r"\bdivi\b|"
    r"\([^)]*\bdiv(?:i|ision)?\b[^)]*\)|"
    r"\bhimalaya\b\s*\(|"
    r"\bERP\b.{0,80}(?:Rs\.?\s*\d{3,}|\bfor\s+Chemist\b)|"
    # Header band leaked as a product row on stacked Pack|Rate|… scans.
    r"^\s*product\s*name\s*$|"
    # Qty-only FREE/P.RETURN header row leaked into body (PACK|OPENING|…).
    r"^\s*(?:item|pack(?:ing)?|opening|purchase|sale|closing|free|others|"
    r"p\.?\s*return|s\.?\s*return)\s*$|"
    # Packing / unit fragments mis-read as their own product row.
    r"^\s*(?:GM|GMS|G|ML|MG|WA|TAB|CAP|PCS?|\d+\s*G(?:M)?)\s*$"
)

# LstSL / Open / Recd footer money labels — never SKUs.
_LSTSL_FOOTER_LABEL_NAME = re.compile(
    r"(?ix)^\s*(?:"
        r"last\s*month\s*sales?|"
    r"receipt\s*value|"
    r"sales\s*(?:stock\s*)?value|"
    r"closing\s*(?:stock\s*)?value|"
    r"open\.?\s*value|"
    r"opening\s*(?:stock\s*)?value|"
    r"order\s*value|"
    # Op.Stk / SL/Iss Total Value band + Goods Received chrome.
    r"avg\.?\s*sal\.?\s*val|"
    r"act\.?\s*sal\.?\s*val|"
    r"(?:op|pur|sal|cl)\.?\s*val|"
    r"goods\s+received\s+inv\.?\s*no"
    r")\b"
)

# Printed TOTAL / GRAND TOTAL footer, including "TOTAL (Value IN Rs.)",
# "Total:", dashed OCR wrappers ("----Total---->>"), and category
# "Total Value (GEL)" rows.
# Does not match product names that merely start with Total (e.g. TOTAL CARE).
_VISION_TOTAL_ROW_NAME = re.compile(
    r"(?ix)^\s*(?:[-–—_=.*]{2,}\s*)?"
    r"(?:[-–—=~>*\s]*)?"
    r"(?:firm\s+|company\s+|division\s+)?"
    r"(?:grand\s+|group\s+|page\s+|sub\s+|net\s+)?"
    r"(?:[-–—=~>*\s]*)?(?:grand\s+|group\s+|page\s+|sub\s+|net\s+)?"
    r"totals?\s*"
    r"(?:[:.\-–—_=>*]*)\s*"
    r"(?:"
    r"\(.*\)"
    # "Total Values is based on PRate" / TOTAL VALUE / TOTAL QTY
    r"|(?:qty\.?|values?|amount|amt|in\s+rs\.?|rs\.?)\b.*"
    r"|is\s+based\s+on\b.*"
    r")?"
    r"\s*(?:[-–—_=.*]{2,})?\s*$"
)

# Datewise / PROMPT footer labels printed as their own row: "Amount:" / "Bills:".
_VISION_FOOTER_LABEL_NAME = re.compile(
    r"(?ix)^\s*(?:amounts?|amts?|bills?|bill\s*nos?|"
    r"quantity|qty|values?|"
    r"avg\.?\s*sal\.?\s*val|"
    r"act\.?\s*sal\.?\s*val|"
    r"(?:op|pur|sal|cl)\.?\s*val|"
    r"goods\s+received\s+inv\.?\s*no(?:\.?\s*&\s*date)?)"
    r"\s*[:.\-–—]*\s*$"
)

# "Items : 50" / "Items:50" — count footer above TOTAL VALUE IN Rs.
_ITEMS_COUNT_FOOTER_NAME = re.compile(
    r"(?ix)^\s*items?\s*[:.\-–—]\s*\d+\s*$"
)

# Company / stockist letterhead when the row has no real movement quantities.
_COMPANY_LETTERHEAD = re.compile(
    r"(?ix)\b(?:medicals?|pharma(?:ceuticals?)?|distributors?|agency|"
    r"pvt\.?\s*ltd|private\s+limited)\b"
)

_SOLID_FORM_NAME = re.compile(
    r"(?i)\b(?:TAB|TABS|TABLETS?|CAP|CAPS|CAPSULES?)\b"
)
_LIQUID_FORM_NAME = re.compile(
    r"(?i)\b(?:DROP|DROPS|SYP|SYRUP|GEL|CREAM|OINT|OINTMENT|LIQ|WASH|OIL)\b"
)


def _is_lstsl_footer_label_name(name: str) -> bool:
    return bool(_LSTSL_FOOTER_LABEL_NAME.search(str(name or "").strip()))


def _is_items_count_footer_name(name: Any) -> bool:
    """True for Items: N count footers (often paired with TOTAL VALUE IN Rs.)."""
    return bool(_ITEMS_COUNT_FOOTER_NAME.match(str(name or "").strip()))


def _value_total_one_digit_deletion(short_text: str, long_text: str) -> bool:
    """True when short_text is long_text with one integer digit removed."""

    def _parts(raw: str):
        text = str(raw or "").strip().replace(",", "")
        if not re.fullmatch(r"\d+\.\d{2}", text):
            return None
        whole, frac = text.split(".", 1)
        return whole, frac

    short = _parts(short_text)
    long = _parts(long_text)
    if not short or not long or short[1] != long[1]:
        return False
    if len(long[0]) != len(short[0]) + 1:
        return False
    return any(
        long[0][:idx] + long[0][idx + 1 :] == short[0] for idx in range(len(long[0]))
    )


def _adopt_longer_printed_value_total(items: Sequence[Dict[str, Any]], raw: Any) -> bool:
    """Keep a fuller TOTAL (Value IN Rs.) opening when a split read dropped one digit.

    Receipt and sales amounts must already match, so this only replaces a
    shorter read of the same printed footer. It does not calculate a total.
    """
    if not isinstance(raw, dict):
        return False
    longer: Optional[List[str]] = None
    for table in raw.get("tables") or []:
        if not isinstance(table, dict):
            continue
        for row in table.get("rows") or []:
            if not isinstance(row, dict):
                continue
            cells = row.get("cells") or []
            texts = ["" if cell is None else str(cell) for cell in cells]
            if not any(re.search(r"TOTAL\s*\(\s*Value", text, re.I) for text in texts):
                continue
            money = [
                text.replace(",", "")
                for text in texts
                if re.fullmatch(r"\d+\.\d{2}", text.replace(",", "").strip())
            ]
            if len(money) >= 3:
                longer = money
    if not longer:
        return False
    long_open, long_rec, long_sale = longer[0], longer[1], longer[2]

    def _money(value: Any) -> str:
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return ""

    changed = False
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if not re.search(r"TOTAL\s*\(\s*Value", str(item.get("product_name") or ""), re.I):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        cur_open = item.get("opening_value")
        cur_rec = item.get("receipts_value", item.get("purchase_value"))
        cur_sale = item.get("sales_value")
        if isinstance(extra, dict):
            if cur_open in (None, ""):
                cur_open = extra.get("opening_value")
            if cur_rec in (None, ""):
                cur_rec = extra.get("receipts_value", extra.get("purchase_value"))
            if cur_sale in (None, ""):
                cur_sale = extra.get("sales_value")
        if _money(cur_rec) != long_rec or _money(cur_sale) != long_sale:
            continue
        if not _value_total_one_digit_deletion(_money(cur_open), long_open):
            continue
        restored = float(long_open)
        item["opening_value"] = restored
        if isinstance(extra, dict):
            extra["opening_value"] = restored
            extra["value_total_digit_restored"] = long_open
        logger.info(
            "VISION_TABLE VALUE_TOTAL_DIGIT_RESTORED opening %s -> %s",
            _money(cur_open),
            long_open,
        )
        changed = True
    return changed


def _is_vision_total_row_name(name: Any) -> bool:
    """True for TOTAL / GRAND TOTAL / Amount: / Items: N footer labels, not SKUs."""
    text = str(name or "").strip()
    return bool(
        _VISION_TOTAL_ROW_NAME.match(text)
        or _VISION_FOOTER_LABEL_NAME.match(text)
        or _ITEMS_COUNT_FOOTER_NAME.match(text)
    )


def _looks_like_blank_name_group_wise_total(
    item: Dict[str, Any],
    columns: Optional[Sequence[Dict[str, Any]]] = None,
) -> bool:
    """Detect OpValue footer rows Vision emits with an empty product name.

    Group Wise TOTAL often has blank name/pack cells while Op/Pur/Sales/Cl
    (and money) are footer-scale. Without this gate `_is_non_product_vision_row`
    drops the blank-name row and the printed footer is lost.
    """
    if not isinstance(item, dict):
        return False
    if str(item.get("product_name") or "").strip():
        return False
    if columns is not None and not _columns_look_like_group_wise_opvalue_layout(
        columns
    ):
        # Still allow when the item itself carries the OpValue money extras.
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        headers = extra.get("vision_column_headers") or []
        header_blob = " ".join(str(h or "") for h in headers).lower()
        if "opvalue" not in header_blob.replace(" ", "") and "op value" not in header_blob:
            if extra.get("opening_value") in (None, "") and item.get(
                "opening_value"
            ) in (None, ""):
                return False
    try:
        op = float(item["opening_qty"]) if item.get("opening_qty") not in (None, "") else None
        rc = (
            float(item["receipts_qty"])
            if item.get("receipts_qty") not in (None, "")
            else None
        )
        sl = float(item["sales_qty"]) if item.get("sales_qty") not in (None, "") else None
        cl = float(item["closing_qty"]) if item.get("closing_qty") not in (None, "") else None
    except (TypeError, ValueError):
        return False
    if None in (op, rc, sl, cl):
        return False
    # Footer-scale movement — ordinary blank SKUs are zeros / tiny counts.
    if max(abs(op), abs(rc), abs(sl), abs(cl)) < 100.0:
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    money_hits = 0
    for raw in (
        item.get("opening_value"),
        item.get("sales_value"),
        item.get("closing_value"),
        extra.get("opening_value") if isinstance(extra, dict) else None,
        extra.get("purchase_value") if isinstance(extra, dict) else None,
    ):
        if raw not in (None, "") and _looks_money(raw):
            money_hits += 1
    return money_hits >= 2


def _recover_product_name_from_serial_cell(
    fields: Dict[str, Any],
    cells: Sequence[Any],
    columns: Sequence[Dict[str, Any]],
) -> bool:
    """When Vision glues '38 SPEMAN TABS 60' into the SNO cell and leaves ITEM blank.

    Also recovers when Pack text sits in product_name and PCode holds
    '5006587 ASHWAGANDHA 120TAB'. Does not invent a name — only peels a
    leading code/serial off an ignore/PCode/SNO cell.
    """
    existing = str(fields.get("product_name") or "").strip()
    pack_parked = bool(existing) and _classify_layout_cell(existing) == "pack"
    serial_idxs = [
        int(c.get("col_index") or 0)
        for c in columns
        if isinstance(c, dict)
        and (
            c.get("canonical") == "ignore"
            or c.get("reason") == "serial_number_header"
            or re.match(
                r"(?i)^\s*(?:#|s\.?\s*no\.?|sno\.?|sl\.?\s*no\.?|p.?code|product\s*code|item\s*code)\s*$",
                str(c.get("header_text") or ""),
            )
        )
    ]
    if not serial_idxs and cells:
        serial_idxs = [0]
    changed = False
    for idx in serial_idxs:
        if idx < 0 or idx >= len(cells):
            continue
        raw = str(cells[idx] or "").strip()
        # Short SNO (1-4) or longer PCode (5-12) before the product name.
        m = re.match(r"^(\d{1,12})\s+(.+\S)\s*$", raw)
        if not m:
            continue
        name = m.group(2).strip()
        if len(name) < 3 or not re.search(r"[A-Za-z]", name):
            continue
        if _is_vision_total_row_name(name) or _is_division_banner_name(name):
            continue
        code = m.group(1)
        if pack_parked and not fields.get("pack"):
            fields["pack"] = existing
        if (not existing) or pack_parked:
            fields["product_name"] = name
            changed = True
        if len(code) >= 4 and not fields.get("product_code"):
            fields["product_code"] = code
            changed = True
        if changed:
            logger.info(
                "VISION_TABLE SERIAL_PRODUCT_NAME_RECOVERED sno=%s name=%r pack_parked=%s",
                code,
                (fields.get("product_name") or name)[:60],
                pack_parked,
            )
            return True
    return False


def _strip_unprinted_total_row_zero_defaults(row: Dict[str, Any]) -> None:
    """Clear _empty_item() 0.0 defaults on unprinted/absent cells of TOTAL rows.

    Explicitly printed zeros (field_source == 'printed') are preserved.
    """
    if not isinstance(row, dict):
        return
    extra = row.get("extra")
    fs = extra.get("field_source") if isinstance(extra, dict) else None
    if not isinstance(fs, dict) or not fs:
        return
    for top_key, fs_keys in (
        ("opening_qty", ("opening_qty",)),
        ("receipts_qty", ("purchase_qty", "receipts_qty")),
        ("sales_qty", ("sales_qty",)),
        ("closing_qty", ("closing_qty",)),
        ("sales_value", ("sales_value",)),
        ("closing_value", ("closing_value",)),
    ):
        if any(fs.get(fk) == "printed" for fk in fs_keys):
            continue
        val = row.get(top_key)
        if val in (None, ""):
            continue
        try:
            val_f = float(val)
        except (TypeError, ValueError):
            continue
        if abs(val_f) < 0.0005:
            row[top_key] = None
            if top_key == "receipts_qty" and "purchase_qty" in row:
                row["purchase_qty"] = None


def _extract_kv_summary_footer_from_vision_table(
    table: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Extract a detached 2-col labeled stock-value summary box into a TOTAL row.

    Vision often places boxes like Op Stock Value / Purchase Value / Sales Value /
    Cl Stock Value into header_rows (with rows=[]) or small key-value tables.
    """
    if not isinstance(table, dict):
        return None
    header_rows = list(table.get("header_rows") or [])
    body_rows = list(table.get("rows") or [])
    if len(header_rows) + len(body_rows) > 12:
        return None
    try:
        col_count = int(table.get("column_count") or 0)
    except (TypeError, ValueError):
        col_count = 0
    lines: List[str] = []
    max_non_empty = 0

    def _collect(seq: Sequence[Any]) -> None:
        nonlocal max_non_empty
        for r in seq:
            cells = r.get("cells") if isinstance(r, dict) else r
            if not isinstance(cells, (list, tuple)):
                continue
            parts: List[str] = []
            for c in cells:
                txt = c.get("text") if isinstance(c, dict) else c
                s = str(txt or "").strip()
                if s:
                    parts.append(s)
            if parts:
                max_non_empty = max(max_non_empty, len(parts))
                lines.append(" ".join(parts))

    _collect(header_rows)
    _collect(body_rows)
    if not lines:
        return None
    if col_count > 3 and body_rows and max_non_empty > 3:
        return None
    footer_text = "\n".join(lines)
    try:
        from services.sales_statement_extractor import _parse_labeled_stock_value_footer

        found = _parse_labeled_stock_value_footer(footer_text) or {}
    except Exception:
        return None
    if not found or (
        len(found) < 2
        and not (found.get("sales_value") is not None and found.get("closing_value") is not None)
    ):
        return None
    ex_row: Dict[str, Any] = {
        "labeled_kv_footer": True,
        "footer_text": footer_text,
        "field_source": {k: "printed" for k in found},
    }
    if found.get("opening_value") is not None:
        ex_row["opening_value"] = float(found["opening_value"])
    if found.get("purchase_value") is not None:
        pv = float(found["purchase_value"])
        ex_row["purchase_value"] = pv
        ex_row["receipts_value"] = pv
    if found.get("sales_value") is not None:
        ex_row["sales_value"] = float(found["sales_value"])
    if found.get("closing_value") is not None:
        ex_row["closing_value"] = float(found["closing_value"])
    logger.info(
        "VISION_TABLE KV_SUMMARY_FOOTER opening=%s purchase=%s sales=%s closing=%s",
        ex_row.get("opening_value"),
        ex_row.get("purchase_value"),
        ex_row.get("sales_value"),
        ex_row.get("closing_value"),
    )
    return {
        "product_code": None,
        "product_name": "Total Value",
        "packing": None,
        "opening_qty": None,
        "receipts_qty": None,
        "purchase_qty": None,
        "sales_qty": None,
        "closing_qty": None,
        "opening_value": ex_row.get("opening_value"),
        "receipts_value": ex_row.get("receipts_value"),
        "sales_value": ex_row.get("sales_value"),
        "closing_value": ex_row.get("closing_value"),
        "is_total_row": True,
        "extra": ex_row,
    }


def _peel_vision_total_named_items(
    items: Optional[Sequence[Dict[str, Any]]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split TOTAL footer rows out of a product list."""
    products: List[Dict[str, Any]] = []
    totals: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if _is_vision_total_row_name(item.get("product_name")):
            _strip_unprinted_total_row_zero_defaults(item)
            totals.append(item)
        else:
            products.append(item)
    products, absorbed = _peel_pack_rate_total_absorbed_into_last_sku(products)
    if absorbed:
        if totals:
            _merge_pack_rate_absorbed_total_into(totals[0], absorbed)
        else:
            totals.append(absorbed)
    return products, totals


def _extend_or_merge_vision_totals(
    totals: List[Dict[str, Any]],
    peeled: Sequence[Dict[str, Any]],
) -> None:
    """Append peeled TOTAL rows, merging Pack|Rate absorbed bleed into the first."""
    for row in peeled or []:
        if not isinstance(row, dict):
            continue
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        flags = list(extra.get("flags") or []) if isinstance(extra, dict) else []
        absorbed = "PACK_RATE_TOTAL_ABSORBED_PEEL" in flags
        has_named_total = any(
            isinstance(t, dict) and _is_vision_total_row_name(t.get("product_name"))
            for t in totals
        )
        if totals and (absorbed or (has_named_total and _is_vision_total_row_name(row.get("product_name")))):
            _merge_pack_rate_absorbed_total_into(totals[0], row)
            continue
        totals.append(row)


def _merge_pack_rate_absorbed_total_into(
    existing: Dict[str, Any], absorbed: Dict[str, Any]
) -> None:
    """Merge absorbed footer money into an already-peeled --Total-->> row.

    When the named TOTAL already carries Sale Value, only fill blank money
    (sales_value / closing_value) from the absorbed SKU bleed — do not copy
    footer-scale Opening/Receipt/Sales qty onto TOTAL (those inflate
    printed_total_validation). Never invents digits.
    """
    if not isinstance(existing, dict) or not isinstance(absorbed, dict):
        return
    try:
        existing_sv = (
            float(existing["sales_value"])
            if existing.get("sales_value") is not None
            else None
        )
    except (TypeError, ValueError):
        existing_sv = None
    # Named TOTAL with Sale Value already mapped: money-only merge.
    money_only = existing_sv is not None and abs(existing_sv) >= 0.005
    keys = (
        ("sales_value", "closing_value")
        if money_only
        else (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "sales_value",
            "closing_qty",
            "closing_value",
            "opening_value",
            "receipts_value",
        )
    )
    for key in keys:
        try:
            cur = existing.get(key)
            cur_f = float(cur) if cur is not None and cur != "" else None
        except (TypeError, ValueError):
            cur_f = None
        try:
            new = absorbed.get(key)
            new_f = float(new) if new is not None and new != "" else None
        except (TypeError, ValueError):
            new_f = None
        if new_f is None:
            continue
        if cur_f is None or (abs(cur_f) < 0.005 and abs(new_f) >= 0.005):
            existing[key] = new_f
    ex_extra = existing.setdefault("extra", {})
    ab_extra = absorbed.get("extra") if isinstance(absorbed.get("extra"), dict) else {}
    if isinstance(ex_extra, dict) and isinstance(ab_extra, dict):
        for ek in ("opening_value", "purchase_value", "receipts_value", "sales_value", "closing_value"):
            if ex_extra.get(ek) in (None, "") and ab_extra.get(ek) not in (None, ""):
                ex_extra[ek] = ab_extra[ek]
        if ab_extra.get("labeled_kv_footer") and not ex_extra.get("labeled_kv_footer"):
            ex_extra["labeled_kv_footer"] = True
        if ab_extra.get("footer_text") and not ex_extra.get("footer_text"):
            ex_extra["footer_text"] = ab_extra["footer_text"]
        raw = ab_extra.get("vision_raw_cells")
        if raw and not ex_extra.get("vision_raw_cells"):
            ex_extra["vision_raw_cells"] = list(raw)
        if "PACK_RATE_TOTAL_ABSORBED_PEEL" in list(ab_extra.get("flags") or []):
            flags = list(ex_extra.get("flags") or [])
            if "PACK_RATE_TOTAL_ABSORBED_MERGE" not in flags:
                flags.append("PACK_RATE_TOTAL_ABSORBED_MERGE")
            ex_extra["flags"] = flags
        if (
            ab_extra.get("total_value") not in (None, "")
            and ex_extra.get("total_value") in (None, "")
        ):
            ex_extra["total_value"] = ab_extra.get("total_value")
            src = ab_extra.get("total_value_source")
            if src and ex_extra.get("total_value_source") in (None, ""):
                ex_extra["total_value_source"] = src
    existing["is_total_row"] = True
    logger.info(
        "VISION_TABLE PACK_RATE_TOTAL_ABSORBED_MERGE into=%s "
        "from_name=%s money_only=%s",
        str(existing.get("product_name") or "")[:40],
        str(absorbed.get("product_name") or "")[:40],
        money_only,
    )


def _last_row_is_bare_letter_pair_grid_product(item: Dict[str, Any]) -> bool:
    """True for a headerless (blank / A..K letters) row of 8 numbers that balance
    as opening + receipt - sale = closing on the qty positions 1, 3, 5, 7."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    hdrs = (extra or {}).get("vision_column_headers") or []
    if not hdrs or not all(
        str(h or "").strip() == "" or re.fullmatch(r"[A-Z]", str(h).strip())
        for h in hdrs
    ):
        return False
    nums: List[float] = []
    for cell in ((extra or {}).get("vision_raw_cells") or [])[1:]:
        t = str(cell).replace(",", "").strip() if cell is not None else ""
        if re.fullmatch(r"-?\d+(?:\.\d+)?", t):
            nums.append(float(t))
    while len(nums) > 8 and nums[-1] == 0.0:
        nums.pop()
    if len(nums) != 8:
        return False
    qty = (nums[0], nums[2], nums[4], nums[6])
    return (
        all(abs(q - round(q)) < 1e-6 and q >= 0 for q in qty)
        and abs(qty[0] + qty[1] - qty[2] - qty[3]) <= 0.51
        and any(q > 0 for q in qty)
    )


def _peel_pack_rate_total_absorbed_into_last_sku(
    items: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """When ----Total---->> digits land on the last zero-SKU (Pack|Rate grids).

    Symptom: last product keeps its name but carries footer-scale Opening /
    Receipt / Sales (e.g. 59400 / 59351 / 111866) while earlier rows are small.
    Move those printed numbers onto a synthetic TOTAL row and clear the SKU
    back to blank movement (the printed product line was zeros).

    Gate on mapped *_qty only — never on raw money cells. ORIC qty|value sheets
    print large Sale/Closing VALUE on a real last SKU (e.g. 52784.80); treating
    those as absorbed TOTAL wiped the product and promoted mid-list money into
    statement sales_value.
    """
    if len(items) < 8:
        return items, None

    def _f(item: Dict[str, Any], key: str) -> Optional[float]:
        try:
            v = item.get(key)
            if v is None or v == "":
                return None
            return float(v)
        except (TypeError, ValueError):
            return None

    def _raw_scale(item: Dict[str, Any]) -> float:
        """Qty-scale only — money cells (11201.30) must not peel the last SKU."""
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        cells = extra.get("vision_raw_cells") if isinstance(extra, dict) else None
        best = 0.0
        for cell in cells or []:
            raw = str(cell).strip() if cell is not None else ""
            if not raw:
                continue
            cleaned = raw.replace(",", "")
            # Any decimal / thousands-comma token is VALUE money, not qty scale.
            # One-decimal amounts (13665.6 / 11957.4) previously baited peel.
            if re.search(r",\d{3}", raw) or re.search(r"\.\d", cleaned):
                continue
            try:
                best = max(best, abs(float(cleaned)))
            except (TypeError, ValueError):
                continue
        return best

    def _headers_look_like_oric_qv(item: Dict[str, Any]) -> bool:
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        hdrs = (extra or {}).get("vision_column_headers") or []
        if not isinstance(hdrs, (list, tuple)) or not hdrs:
            return False
        blob = " ".join(str(h or "") for h in hdrs).upper()
        open_n = len(re.findall(r"\bOPENING\b", blob))
        recv_n = len(re.findall(r"\bRECEIVE\b|\bRECEIPT\b", blob))
        issue_n = len(re.findall(r"\bISSUE\b", blob))
        close_n = len(re.findall(r"\bCLOSING\b", blob))
        if open_n >= 2 and recv_n >= 2 and issue_n >= 2 and close_n >= 2:
            return True
        return bool(
            re.search(r"\bVALUE\b", blob)
            and re.search(r"OPEN(?:ING)?|RECEI(?:VE|PT)|ISSUE|CLOSING", blob)
        )

    last = items[-1]
    # MR Report OPENING STK|PUR FREE grids: last SKU opening_value must stay a
    # product row — never promote TRIPHALA-class money into --Total-->>.
    if _headers_look_like_opening_stk_pur_free_grid(last):
        return items, None
    # ORIC qty|value STATEMENT: last SKU money (13665.6) is product VALUE, not
    # absorbed ----Total---->> digits on a Pack|Rate sheet.
    if _headers_look_like_oric_qv(last):
        logger.info(
            "VISION_TABLE PACK_RATE_TOTAL_ABSORBED_PEEL skipped "
            "reason=oric_qty_value_headers name=%s",
            str(last.get("product_name") or "")[:40],
        )
        return items, None
    # Headerless qty|value pair grid (#1ac6e814, only column letters A..K):
    # the last SKU's raw cells are a balanced Opening|Receipt|Sale|Closing
    # qty/value row, so its money is product value, not an absorbed TOTAL.
    if _last_row_is_bare_letter_pair_grid_product(last):
        logger.info(
            "VISION_TABLE PACK_RATE_TOTAL_ABSORBED_PEEL skipped "
            "reason=bare_letter_pair_grid_row name=%s",
            str(last.get("product_name") or "")[:40],
        )
        return items, None
    last_op = _f(last, "opening_qty")
    last_rc = _f(last, "receipts_qty")
    last_sl = _f(last, "sales_qty")
    last_cl = _f(last, "closing_qty")
    # Vertical-split bottom halves often lose VALUE headers; if qty identity
    # already balances with modest quantities, large raw cells are money.
    try:
        qty_max = max(
            abs(last_op or 0.0),
            abs(last_rc or 0.0),
            abs(last_sl or 0.0),
            abs(last_cl or 0.0),
        )
        if (
            last_op is not None
            and last_cl is not None
            and qty_max < 5000.0
            and abs(
                (float(last_op or 0) + float(last_rc or 0) - float(last_sl or 0))
                - float(last_cl or 0)
            )
            <= 0.51
        ):
            logger.info(
                "VISION_TABLE PACK_RATE_TOTAL_ABSORBED_PEEL skipped "
                "reason=balanced_product_qty name=%s",
                str(last.get("product_name") or "")[:40],
            )
            return items, None
    except (TypeError, ValueError):
        pass
    # Footer qty bleed only: large Opening/Receipt/Sales/Closing quantities.
    # Paisa money is not a qty. Whole-number raw cells may raise the scale.
    # Group Wise OpValue money must not peel a real product row.
    qty_scale = max(
        abs(last_op or 0.0),
        abs(last_rc or 0.0),
        abs(last_sl or 0.0),
        abs(last_cl or 0.0),
    )
    # Optional raw boost: prerana money-safe _raw_scale plus integer qty tokens.
    raw_qty_scale = 0.0
    extra_last = last.get("extra") if isinstance(last.get("extra"), dict) else {}
    for cell in extra_last.get("vision_raw_cells") or []:
        try:
            tok = str(cell).replace(",", "").strip()
            if not re.fullmatch(r"\d{4,}", tok):
                continue
            raw_qty_scale = max(raw_qty_scale, abs(float(tok)))
        except (TypeError, ValueError):
            continue
    scale = max(qty_scale, raw_qty_scale, _raw_scale(last))
    if scale < 5000.0:
        return items, None
    # OpValue money grids already print a real TOTAL row — never absorb last SKU.
    headers = [
        str(h or "").lower()
        for h in (extra_last.get("vision_column_headers") or [])
    ]
    header_blob = " ".join(headers)
    if "opvalue" in header_blob.replace(" ", "") or (
        "free" in header_blob
        and "purchase" in header_blob
        and "op" in header_blob
        and "cl" in header_blob
    ):
        return items, None
    prior = items[:-1]
    prior_scales: List[float] = []
    for it in prior:
        prior_scales.append(
            max(
                abs(_f(it, "opening_qty") or 0.0),
                abs(_f(it, "receipts_qty") or 0.0),
                abs(_f(it, "sales_qty") or 0.0),
                abs(_f(it, "closing_qty") or 0.0),
            )
        )
    if not prior_scales:
        return items, None
    small = sum(1 for s in prior_scales if s < 1000.0)
    if small < max(5, int(0.7 * len(prior_scales))):
        return items, None
    # Emit one synthetic TOTAL from the absorbed digits (caller merges when a
    # --Total-->> was already peeled from the same page).
    total_item = dict(last)
    total_item["product_name"] = "--Total-->>"
    total_item["is_total_row"] = True
    tot_extra = (
        dict(total_item["extra"])
        if isinstance(total_item.get("extra"), dict)
        else {}
    )
    tot_flags = list(tot_extra.get("flags") or [])
    if "PACK_RATE_TOTAL_ABSORBED_PEEL" not in tot_flags:
        tot_flags.append("PACK_RATE_TOTAL_ABSORBED_PEEL")
    tot_extra["flags"] = tot_flags
    total_item["extra"] = tot_extra
    cleared = dict(last)
    for key in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
        "sales_return_qty",
        "opening_value",
        "receipts_value",
    ):
        cleared[key] = None
    extra = cleared.get("extra") if isinstance(cleared.get("extra"), dict) else {}
    if not isinstance(extra, dict):
        extra = {}
    for key in (
        "free_out_qty",
        "purchase_return_qty",
        "other_outward_qty",
        "expiry_damage_qty",
        "unit_rate",
        "lms",
    ):
        if key in extra:
            extra[key] = None
    def _is_footer_scale_cell(cell: Any) -> bool:
        if isinstance(cell, (int, float)):
            return abs(float(cell)) >= 1000.0
        if not isinstance(cell, str):
            return False
        tok = cell.replace(",", "").strip()
        if not re.fullmatch(r"\d{4,}(?:\.\d+)?", tok):
            return False
        try:
            return abs(float(tok)) >= 1000.0
        except (TypeError, ValueError):
            return False

    # Drop absorbed footer-scale raw/physical cells from the SKU so validation
    # sums do not re-ingest them via line_items.
    if "vision_raw_cells" in extra:
        extra["vision_raw_cells"] = [
            c
            for c in (extra.get("vision_raw_cells") or [])
            if not _is_footer_scale_cell(c)
        ]
    physical = extra.get("physical_cells")
    if isinstance(physical, dict) and physical:
        scrubbed = {}
        for k, v in physical.items():
            if _is_footer_scale_cell(v):
                scrubbed[k] = None
            else:
                scrubbed[k] = v
        extra["physical_cells"] = scrubbed
    _invalidate_physical_header_provenance(cleared, "pack_rate_total_peel")
    fs = extra.setdefault("field_source", {})
    if isinstance(fs, dict):
        for key in (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "sales_value",
            "closing_qty",
            "closing_value",
        ):
            fs[key] = "missing"
    flags = list(extra.get("flags") or [])
    if "PACK_RATE_TOTAL_ABSORBED_PEEL" not in flags:
        flags.append("PACK_RATE_TOTAL_ABSORBED_PEEL")
    extra["flags"] = flags
    cleared["extra"] = extra
    out = list(prior) + [cleared]
    logger.info(
        "VISION_TABLE PACK_RATE_TOTAL_ABSORBED_PEEL name=%s "
        "opening=%s receipts=%s sales=%s closing=%s",
        str(last.get("product_name") or "")[:40],
        last_op,
        last_rc,
        last_sl,
        last_cl,
    )
    return out, total_item


def _is_stock_and_sales_category_section_banner(item: Dict[str, Any]) -> bool:
    """Therapeutic/form section headers on Barcode|…|Sale Value grids.

    Stock And Sales prints grey banners such as ANTIOXIDANTS, BONES & JOINTS,
    CAPSULES, EYE DROPS with no barcode/pack/qty — never product rows. Does not
    claim SKUs that carry a barcode, pack, or non-zero movement.
    """
    if not isinstance(item, dict):
        return False
    name = str(item.get("product_name") or "").strip()
    if not name or len(name) > 48:
        return False
    if _is_vision_total_row_name(name):
        return False
    # SKUs that merely start with TOTAL (TOTAL CARE) are products, not footers.
    if re.match(r"(?i)^\s*total\b", name):
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    # A row read from printed qty/amount cells (native grid/text parsers) is a
    # product even when every printed number is zero — never a grey banner.
    hdrs = extra.get("vision_column_headers") if isinstance(extra, dict) else None
    hdr_blob = " ".join(str(h or "") for h in (hdrs or [])).lower()
    # Grey category banners exist only on the vision Barcode|…|Sale Value grid.
    # Rows from a native text/grid parser (no vision headers, but a parser
    # layout or printed qty cells) are products even when every qty is zero.
    if not hdr_blob and isinstance(extra, dict):
        _fs_banner = extra.get("field_source")
        if (
            str(extra.get("values_source") or "") == "printed"
            or str(extra.get("layout") or "")
            or (
                isinstance(_fs_banner, dict)
                and any(
                    str(v) == "printed"
                    for k, v in _fs_banner.items()
                    if k
                    in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
                )
            )
        ):
            return False
    # Prefer barcode Sale Value chrome; also allow when headers absent but the
    # row itself has no barcode/pack (caller still gates on zero movement).
    if hdr_blob and not (
        ("barcode" in hdr_blob or "bar code" in hdr_blob)
        and ("sale value" in hdr_blob or "sales value" in hdr_blob)
    ):
        return False
    pack = str(item.get("packing") or "").strip()
    if pack:
        return False
    code = str(
        item.get("product_code") or item.get("barcode") or ""
    ).strip()
    if code and re.search(r"\d", code):
        return False
    phys = extra.get("physical_cells") if isinstance(extra, dict) else None
    if isinstance(phys, dict):
        c0 = str(phys.get("0") or phys.get(0) or "").strip()
        if c0 and re.fullmatch(r"\d{3,}", c0.replace(" ", "")):
            return False
    for key in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
        val = item.get(key)
        if val not in (None, "", 0, 0.0):
            return False
    # Form / pack-class section titles (CAPSULES, TABLETS) — safe without chrome.
    if re.fullmatch(
        r"(?i)\s*(?:capsules?|tablets?|creams?|gels?|syrups?|oils?|"
        r"ointments?|eye\s*drops?|drops?)\s*",
        name,
    ):
        return True
    hdrs = extra.get("vision_column_headers") if isinstance(extra, dict) else None
    hdr_blob = " ".join(str(h or "") for h in (hdrs or [])).lower()
    # Therapeutic all-caps banners only on Barcode|…|Sale Value grids.
    # When headers are absent/unknown, do not drop SKUs like HIORA K SENSI KIT.
    if not (
        ("barcode" in hdr_blob or "bar code" in hdr_blob)
        and ("sale value" in hdr_blob or "sales value" in hdr_blob)
    ):
        return False
    # Therapeutic category banners: ANTIOXIDANTS, BONES & JOINTS, DIABETES CARE.
    if re.search(r"\d", name):
        return False
    if _SOLID_FORM_NAME.search(name) or _LIQUID_FORM_NAME.search(name):
        return False
    if re.search(r"(?i)\b(?:hima|confido|septilin|rumalaya|diabecon)\b", name):
        return False
    letters = re.sub(r"[^A-Za-z]", "", name)
    if len(letters) < 4:
        return False
    # All-caps (or nearly) section labels — not mixed-case product titles.
    if letters != letters.upper():
        return False
    return bool(re.fullmatch(r"[A-Z][A-Z &/\-]{2,46}", name.upper()))


def _is_non_product_vision_row(item: Dict[str, Any]) -> bool:
    """True for letterhead/address/period/section-banner rows, not products."""
    if not isinstance(item, dict):
        return True
    name = str(item.get("product_name") or "").strip()
    if not name:
        return True
    if _NON_PRODUCT_ROW_NAME.search(name):
        return True
    if _is_lstsl_footer_label_name(name):
        return True
    if _is_vision_total_row_name(name):
        return True
    if _is_stock_and_sales_category_section_banner(item):
        logger.info(
            "VISION_TABLE CATEGORY_BANNER_DROP name=%s",
            name[:60],
        )
        return True

    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    qty_keys = (
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "closing_qty",
        "total_qty",
    )
    any_printed_qty = any(fs.get(k) == "printed" for k in qty_keys)
    has_nonzero = any(
        v not in (None, "", 0, 0.0)
        for v in (
            item.get("opening_qty"),
            item.get("receipts_qty"),
            item.get("sales_qty"),
            item.get("closing_qty"),
        )
    )
    pack = str(item.get("packing") or "").strip()
    # Phone Excel FREE/P.RETURN grids: first SKU often mislabeled "HIMALAYA ZEAL"
    # while pack+SALE/CLOSING digits are real — keep the row (never drop qty).
    if (
        has_nonzero
        and pack
        and _loose_pack_token(pack)
        and _ALWAYS_NON_PRODUCT_NAME.search(name)
    ):
        logger.info(
            "VISION_TABLE KEEP_DIVISION_LABEL_WITH_PACK_QTY product=%r pack=%r",
            name[:60],
            pack[:40],
        )
        return False
    if _ALWAYS_NON_PRODUCT_NAME.search(name):
        return True
    if has_nonzero:
        return False
    if not any_printed_qty and name.count(",") >= 2:
        return True
    if not any_printed_qty and _COMPANY_LETTERHEAD.search(name):
        return True
    # MR Report continuation: "COMPANY NAME - HIMALAYA WELNESS COM 11" section
    # banner with no movement qty — not a product row.
    if not any_printed_qty and _is_division_banner_name(name):
        return True
    return False


def _is_division_banner_name(name: str) -> bool:
    """True for company/division banners Vision sometimes emits with qty cells."""
    text = str(name or "").strip()
    if not text:
        return False
    if _ALWAYS_NON_PRODUCT_NAME.search(text):
        return True
    return bool(
        re.search(
            r"(?i)\b(?:himalaya|zandra|zenith|zeal|wellness)\b",
            text,
        )
        and not _SOLID_FORM_NAME.search(text)
        and not _LIQUID_FORM_NAME.search(text)
    )


def _item_carries_qty_payload(item: Dict[str, Any]) -> bool:
    """True when a (possibly non-product) row still holds a printed qty grid."""
    if not isinstance(item, dict):
        return False
    if any(
        v not in (None, "", 0, 0.0)
        for v in (
            item.get("opening_qty"),
            item.get("receipts_qty"),
            item.get("sales_qty"),
            item.get("closing_qty"),
        )
    ):
        return True
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    physical = extra.get("physical_cells") if isinstance(extra, dict) else None
    if not isinstance(physical, dict):
        return False
    numeric = 0
    for v in physical.values():
        s = str(v or "").strip().replace(",", "")
        if re.fullmatch(r"-?\d+(?:\.\d+)?", s or ""):
            numeric += 1
    return numeric >= 5


# Pack sizes commonly OCR'd with a trailing 8 instead of S (60S→608, 30S→308).
_GARBLED_SOLID_PACK_PREFIXES = frozenset(
    {"10", "15", "20", "30", "40", "50", "60", "90", "100", "120", "200"}
)


def _normalize_garbled_pack_token(token: str, product_name: str = "") -> str:
    """Repair common OCR pack slips (60S→608) when the product form is solid.

    Only rewrites known pack-size prefixes so real qty cells like 88/118 are
    not turned into 8S/11S. Also normalizes degree/quote glyphs in 60°S / 60""S.
    """
    t = str(token or "").strip()
    if not t:
        return t
    # Printed / OCR apostrophe variants on tablet packs (60°S / 60""S / 60`S).
    t = (
        t.replace("°", "'")
        .replace("º", "'")
        .replace("\"\"", "'")
        .replace("''", "'")
        .replace("`", "'")
        .replace("´", "'")
    )
    t = re.sub(r"(\d+)\s*'+S\b", r"\1'S", t, flags=re.I)
    if _classify_layout_cell(t) == "pack":
        return t
    m = re.fullmatch(r"(\d{2,3})8", t)
    if (
        m
        and m.group(1) in _GARBLED_SOLID_PACK_PREFIXES
        and _SOLID_FORM_NAME.search(product_name or "")
    ):
        return f"{m.group(1)}S"
    return t


def _item_pack_token(item: Dict[str, Any]) -> str:
    """Best-effort pack token from item.packing or physical_cells."""
    if not isinstance(item, dict):
        return ""
    pack = str(item.get("packing") or "").strip()
    if pack and _classify_layout_cell(pack) == "pack":
        return pack
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    physical = extra.get("physical_cells") if isinstance(extra, dict) else None
    if not isinstance(physical, dict) or not physical:
        return pack
    try:
        ordered = sorted(
            ((int(k), v) for k, v in physical.items()),
            key=lambda kv: kv[0],
        )
    except (TypeError, ValueError):
        return pack
    values = [str(v).strip() if v is not None else "" for _k, v in ordered]
    start = 1 if values and re.search(r"[A-Za-z]{2,}", values[0] or "") else 0
    body = values[start:]
    if body and _classify_layout_cell(body[0]) == "pack":
        return body[0]
    if body:
        return str(body[0] or "")
    return pack


def _pack_form_affinity(product_name: str, pack: str) -> float:
    """How well a pack token matches the product form (0..1)."""
    name = str(product_name or "")
    pu = re.sub(r"\s+", "", str(pack or "").upper())
    if not name or not pu:
        return 0.0
    solid = bool(_SOLID_FORM_NAME.search(name))
    liquid = bool(_LIQUID_FORM_NAME.search(name))
    pack_solid = bool(re.search(r"\d+'?S\b|\d+S\b|\d+TAB|\d+CAP", pu, re.I))
    pack_liquid = bool(re.search(r"\d+(?:ML|G(?:M)?)\b", pu, re.I))
    if solid and not liquid:
        return 1.0 if pack_solid else 0.0
    if liquid and not solid:
        return 1.0 if pack_liquid else 0.0
    if pack_solid or pack_liquid:
        return 0.5
    return 0.0


def _extract_qty_payload(item: Dict[str, Any]) -> Dict[str, Any]:
    """Snapshot pack + qty + physical cells for banner-induced row reattach."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    physical = extra.get("physical_cells") if isinstance(extra, dict) else None
    return {
        "packing": item.get("packing"),
        "opening_qty": item.get("opening_qty"),
        "receipts_qty": item.get("receipts_qty"),
        "sales_qty": item.get("sales_qty"),
        "closing_qty": item.get("closing_qty"),
        "sales_value": item.get("sales_value"),
        "closing_value": item.get("closing_value"),
        "sale_return": extra.get("sale_return") if isinstance(extra, dict) else None,
        "purchase_return": (
            extra.get("purchase_return") if isinstance(extra, dict) else None
        ),
        "total_stock": extra.get("total_stock") if isinstance(extra, dict) else None,
        "field_source": dict(fs) if isinstance(fs, dict) else {},
        "physical_cells": dict(physical) if isinstance(physical, dict) else {},
        "vision_raw_cells": list(extra.get("vision_raw_cells") or [])
        if isinstance(extra, dict)
        else [],
    }


def _apply_qty_payload_to_item(item: Dict[str, Any], payload: Dict[str, Any]) -> bool:
    """Attach a qty payload to a product row; keep the product name unchanged."""
    if not isinstance(item, dict) or not isinstance(payload, dict):
        return False
    name = str(item.get("product_name") or "").strip()
    if not name:
        return False

    from services.sales_statement_extractor import (
        _PACK_TOKEN_RE,
        _ssa_insert_missing_repl_in,
        _ssa_parse_qty_body,
    )

    physical = dict(payload.get("physical_cells") or {})
    try:
        ordered = sorted(
            ((int(k), v) for k, v in physical.items()),
            key=lambda kv: kv[0],
        )
    except (TypeError, ValueError):
        ordered = []
    values = [v for _k, v in ordered]
    if values:
        values[0] = name
    elif payload.get("vision_raw_cells"):
        values = list(payload.get("vision_raw_cells") or [])
        if values:
            values[0] = name

    body: List[str] = []
    if values:
        body = [str(v or "").strip() for v in values[1:]]
    pack_hint = str(payload.get("packing") or "").strip() or None
    if body:
        body[0] = _normalize_garbled_pack_token(body[0], name)
    if pack_hint:
        pack_hint = _normalize_garbled_pack_token(pack_hint, name)
    if (
        pack_hint
        and _PACK_TOKEN_RE.match(pack_hint)
        and (not body or not _PACK_TOKEN_RE.match(body[0] or ""))
    ):
        body = [pack_hint] + body

    body, repl_inserted = _ssa_insert_missing_repl_in(body) if body else (body, False)
    fields = _ssa_parse_qty_body(body) if body else None

    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False

    if fields:
        item["packing"] = fields.get("packing") or pack_hint or item.get("packing")
        item["opening_qty"] = fields["opening_qty"]
        item["receipts_qty"] = fields["receipts_qty"]
        item["sales_qty"] = fields["sales_qty"]
        item["closing_qty"] = fields["closing_qty"]
        if fields.get("sale_return") is not None:
            extra["sale_return"] = fields["sale_return"]
        if fields.get("purchase_return") is not None:
            extra["purchase_return"] = fields["purchase_return"]
        if fields.get("total_stock") is not None:
            extra["total_stock"] = fields["total_stock"]
        new_phys = {"0": name}
        for i, tok in enumerate(body):
            new_phys[str(i + 1)] = tok
        extra["physical_cells"] = new_phys
        fs = extra.setdefault("field_source", {})
        if isinstance(fs, dict):
            for key in (
                "opening_qty",
                "purchase_qty",
                "sales_qty",
                "closing_qty",
                "pack",
            ):
                fs[key] = "printed"
    else:
        # Fallback: copy mapped qty fields; still rewrite physical name/pack.
        item["packing"] = pack_hint or item.get("packing")
        for key in (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
            "sales_value",
            "closing_value",
        ):
            if key in payload:
                item[key] = payload.get(key)
        for key in ("sale_return", "purchase_return", "total_stock"):
            if payload.get(key) is not None:
                extra[key] = payload.get(key)
        if values:
            values[0] = name
            if len(values) > 1:
                values[1] = _normalize_garbled_pack_token(str(values[1] or ""), name)
            extra["physical_cells"] = {
                str(i): values[i] for i in range(len(values))
            }
        src_fs = payload.get("field_source")
        if isinstance(src_fs, dict):
            fs = extra.setdefault("field_source", {})
            if isinstance(fs, dict):
                fs.update(src_fs)

    _invalidate_physical_header_provenance(item, "banner_qty_reattach")
    extra["banner_qty_reattach"] = True
    if repl_inserted:
        extra["banner_qty_reattach_repl_inserted"] = True
    logger.info(
        "STOCK_VISION_BANNER_QTY_REATTACH product=%r packing=%s opening=%s "
        "sales=%s closing=%s",
        name[:60],
        item.get("packing"),
        item.get("opening_qty"),
        item.get("sales_qty"),
        item.get("closing_qty"),
    )
    return True


def _repair_leading_banner_qty_shift(
    leading_banners: Sequence[Dict[str, Any]],
    line_items: List[Dict[str, Any]],
) -> int:
    """Reattach qty cells from skipped division banners onto following products.

    Vision sometimes emits: [DIVISION_BANNER + first_product_qty, PRODUCT1 +
    product2_qty, ...]. Skipping the banner then leaves every product with the
    next row's pack/qty. Rotate pack+qty payloads forward by the banner count
    so each product name keeps the cells that belong to its printed row.
    """
    if not _banner_qty_reattach_enabled():
        return 0
    if not leading_banners or not line_items:
        return 0

    banners = [
        b
        for b in leading_banners
        if isinstance(b, dict)
        and _is_division_banner_name(str(b.get("product_name") or ""))
        and _item_carries_qty_payload(b)
    ]
    if not banners:
        return 0

    first = line_items[0]
    first_name = str(first.get("product_name") or "")
    first_pack = _item_pack_token(first)
    banner_pack_raw = _item_pack_token(banners[0])
    banner_pack = _normalize_garbled_pack_token(banner_pack_raw, first_name)
    if _pack_form_affinity(first_name, banner_pack) <= _pack_form_affinity(
        first_name, first_pack
    ):
        logger.info(
            "STOCK_VISION_BANNER_QTY_REATTACH skipped reason=no_affinity_gain "
            "product=%r banner_pack=%r item_pack=%r",
            first_name[:60],
            banner_pack,
            first_pack,
        )
        return 0

    # Reattach only onto the product row(s) immediately after the banner.
    # A full-sheet rotation destroys later rows when Vision only parked the
    # first SKU's digits on the division banner (later rows may already be
    # correctly associated).
    payloads = [_extract_qty_payload(b) for b in banners]
    applied = 0
    for i, banner_payload in enumerate(payloads):
        if i >= len(line_items):
            break
        if _apply_qty_payload_to_item(line_items[i], banner_payload):
            applied += 1

    logger.info(
        "STOCK_VISION_BANNER_QTY_REATTACH banners=%s products=%s applied=%s "
        "first_product=%r",
        len(banners),
        len(line_items),
        applied,
        first_name[:60],
    )
    return applied


def _is_product_header_text(text: Any) -> bool:
    norm = normalize_header(text)
    if not norm:
        return False
    if norm in _PRODUCT_HEADER_HINTS:
        return True
    # "Product Nand" etc.
    return any(norm.startswith(h + " ") or norm.endswith(" " + h) for h in ("product", "item"))


def _dual_column_split_col(
    header_cells: List[Dict[str, Any]],
    resolve_errors: Sequence[Any],
) -> Optional[int]:
    """Return col_index where the second product column starts, or None."""
    product_cols: List[int] = []
    for cell in sorted(header_cells, key=lambda c: int(c.get("col_index") or 0)):
        if _is_product_header_text(cell.get("text")):
            try:
                product_cols.append(int(cell.get("col_index")))
            except (TypeError, ValueError):
                continue
    if len(product_cols) >= 2:
        return product_cols[1]

    # Resolver duplicate signal.
    for err in resolve_errors or []:
        if isinstance(err, dict):
            if (
                err.get("code") == "DUPLICATE_CANONICAL"
                and err.get("canonical") == "product_name"
                and err.get("col_index") is not None
            ):
                try:
                    return int(err["col_index"])
                except (TypeError, ValueError):
                    pass
        else:
            text = str(err)
            if "DUPLICATE_CANONICAL" in text and "product_name" in text:
                m = re.search(r"col[_\s=]*(\d+)", text)
                if m:
                    return int(m.group(1))
    return None


def _slice_table_columns(table: Dict[str, Any], start: int, end: Optional[int]) -> Dict[str, Any]:
    """Keep columns [start, end) and reindex col_index to 0..n-1."""
    try:
        column_count = int(table.get("column_count") or 0)
    except (TypeError, ValueError):
        column_count = 0
    if end is None:
        end = column_count
    start = max(0, int(start))
    end = max(start, int(end))
    width = end - start

    def _remap_header_rows(header_rows: Any) -> List[List[Dict[str, Any]]]:
        out_rows: List[List[Dict[str, Any]]] = []
        for row in header_rows or []:
            if not isinstance(row, list):
                continue
            new_row = []
            for cell in row:
                if not isinstance(cell, dict):
                    continue
                try:
                    idx = int(cell.get("col_index"))
                except (TypeError, ValueError):
                    continue
                if start <= idx < end:
                    nc = dict(cell)
                    nc["col_index"] = idx - start
                    new_row.append(nc)
            if new_row:
                out_rows.append(new_row)
        return out_rows

    rows_out = []
    for row in table.get("rows") or []:
        if not isinstance(row, dict):
            continue
        cells = list(row.get("cells") or [])
        sliced = cells[start:end]
        if len(sliced) < width:
            sliced = sliced + [None] * (width - len(sliced))
        nr = dict(row)
        nr["cells"] = sliced
        rows_out.append(nr)

    proposed = []
    for entry in table.get("proposed_mapping") or []:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("col_index"))
        except (TypeError, ValueError):
            continue
        if start <= idx < end:
            ne = dict(entry)
            ne["col_index"] = idx - start
            proposed.append(ne)

    return {
        "table_index": table.get("table_index"),
        "x_range": table.get("x_range"),
        "header_rows": _remap_header_rows(table.get("header_rows")),
        "column_count": width,
        "rows": rows_out,
        "proposed_mapping": proposed,
        "unreadable_cells": [
            c
            for c in (table.get("unreadable_cells") or [])
            if isinstance(c, dict)
            and start <= int(c.get("col_index") or -1) < end
        ],
    }


def _maybe_split_wide_table(
    table: Dict[str, Any],
    *,
    request_id: str = "-",
) -> List[Dict[str, Any]]:
    """If one wide table has a second product column, split into two halves."""
    try:
        column_count = int(table.get("column_count") or 0)
    except (TypeError, ValueError):
        column_count = 0
    header_cells = _flatten_header_cells(table.get("header_rows") or [], column_count)
    if not header_cells:
        return [table]
    resolved = resolve_columns(header_cells)
    split_at = _dual_column_split_col(header_cells, resolved.get("errors") or [])
    if split_at is None or split_at <= 0 or split_at >= column_count:
        return [table]

    left = _slice_table_columns(table, 0, split_at)
    right = _slice_table_columns(table, split_at, column_count)
    left["table_index"] = int(table.get("table_index") or 0)
    right["table_index"] = int(table.get("table_index") or 0) + 1
    logger.info(
        "VISION_TABLE_SPLIT request_id=%s halves=2 split_col=%s",
        request_id,
        split_at,
    )
    return [left, right]


def _map_single_table(
    table: Dict[str, Any],
    carry_header: Optional[Dict[str, Any]] = None,
    *,
    request_id: str = "-",
) -> Dict[str, Any]:
    """Map one normalized table object onto line_items."""
    errors: List[str] = []
    try:
        column_count = int(table.get("column_count") or 0)
    except (TypeError, ValueError):
        column_count = 0

    header_rows = table.get("header_rows") or []
    header_used: Optional[Dict[str, Any]] = None
    columns: List[Dict[str, Any]] = []
    data_as_headers = False
    use_carry = False

    if header_rows:
        header_cells = _flatten_header_cells(header_rows, column_count)
        data_as_headers = _vision_header_cells_look_like_data(header_cells)
        # Continuation page: Vision copied a data row into headers — prefer
        # prior-page carry when column counts match (never invent columns).
        # Medica OPSTK|…|STK VAL: page-2 often drops SEP/AUG/STK120/EXP3M so
        # counts differ (13→10); still reuse the Medica map — cell_layout
        # qty|value pairs would park SALE under purchase_qty.
        if (
            data_as_headers
            and _prefer_carry_on_data_headers_enabled()
            and isinstance(carry_header, dict)
        ):
            carried_count = int(carry_header.get("column_count") or 0)
            carry_cols = list(carry_header.get("columns") or [])
            if carried_count == column_count and carry_cols:
                use_carry = True
                columns = carry_cols
                header_used = carry_header
                errors.append("PREFER_CARRY_ON_DATA_HEADERS")
                logger.info(
                    "VISION_TABLE PREFER_CARRY_ON_DATA_HEADERS "
                    "column_count=%s request_id=%s",
                    column_count,
                    request_id,
                )
            elif (
                carry_cols
                and _headers_look_like_medica_opstk_grid(carry_cols)
                and column_count >= 8
            ):
                use_carry = True
                columns = _fit_carry_columns_to_count(carry_cols, column_count)
                header_used = {
                    "column_count": column_count,
                    "columns": columns,
                    "header_cells": header_cells,
                    "carried_from_column_count": carried_count,
                    "medica_opstk_carry_fit": True,
                }
                errors.append("PREFER_CARRY_ON_DATA_HEADERS")
                logger.info(
                    "VISION_TABLE PREFER_CARRY_ON_DATA_HEADERS "
                    "reason=medica_opstk_fit carried=%s page=%s request_id=%s",
                    carried_count,
                    column_count,
                    request_id,
                )
        if use_carry:
            pass
        elif data_as_headers and _vision_header_cells_look_like_zl_opening_bal_year_month(
            header_cells
        ):
            # Portal Opening_bal Year|Month|Div: first product row was used as
            # headers. Restore the ZL map and put that row back into the body.
            columns = _zl_opening_bal_year_month_column_map(column_count)
            header_used = {
                "column_count": column_count,
                "columns": columns,
                "header_cells": header_cells,
                "data_as_headers": True,
                # Trusted ZL map — must propagate into run_vision_table_path
                # column_map (untrusted_carry would drop it and keep SSA reread).
                "untrusted_carry": False,
                "zl_opening_bal_year_month_repair": True,
            }
            stolen = _header_texts_list(header_cells)
            if stolen and any(str(t or "").strip() for t in stolen):
                body_rows: List[Dict[str, Any]] = []
                for i, raw in enumerate(table.get("rows") or []):
                    if not isinstance(raw, dict):
                        continue
                    row = dict(raw)
                    try:
                        row["row_index"] = int(row.get("row_index") or i) + 1
                    except (TypeError, ValueError):
                        row["row_index"] = i + 1
                    body_rows.append(row)
                # Vision often keeps the stolen header row in body too — avoid dup.
                already = False
                if body_rows:
                    first_cells = [
                        str(c or "").strip()
                        for c in (body_rows[0].get("cells") or [])
                    ]
                    stolen_norm = [str(c or "").strip() for c in stolen]
                    if first_cells[:4] == stolen_norm[:4]:
                        already = True
                table = dict(table)
                if already:
                    table["rows"] = body_rows
                else:
                    table["rows"] = [
                        {
                            "row_index": 0,
                            "cells": list(stolen),
                            "is_total_row": False,
                        }
                    ] + body_rows
            errors.append("ZL_OPENING_BAL_YEAR_MONTH_DATA_HEADER")
            logger.info(
                "VISION_TABLE ZL_OPENING_BAL_YEAR_MONTH_DATA_HEADER "
                "column_count=%s request_id=%s",
                column_count,
                request_id,
            )
        elif (
            not _headers_look_like_pharmassist_op_pur_bal(
                [
                    {"header_text": text}
                    for text in _header_texts_list(header_cells)
                ]
            )
            and (
                _vision_header_cells_look_like_name_pack_four_qty(header_cells)
                or (
                    sum(
                        1
                        for t in _header_texts_list(header_cells)
                        if _STOCK_HEADER_HINT_RE.search(t)
                    )
                    < 2
                    and _rows_look_like_name_pack_four_qty(
                        table.get("rows") or []
                    )
                )
            )
        ):
            # Name|Pack|Opening|Receipt|Sales|Closing continuation page.
            # The first product row was used as headers. Hyphens are printed zeros.
            columns = _name_pack_four_qty_column_map(column_count)
            header_used = {
                "column_count": max(column_count, 6),
                "columns": columns,
                "header_cells": header_cells,
                "data_as_headers": True,
                "untrusted_carry": False,
                "name_pack_four_qty_repair": True,
            }
            stolen = _header_texts_list(header_cells)
            if stolen and any(str(t or "").strip() for t in stolen):
                body_rows = []
                for i, raw in enumerate(table.get("rows") or []):
                    if not isinstance(raw, dict):
                        continue
                    row = dict(raw)
                    try:
                        row["row_index"] = int(row.get("row_index") or i) + 1
                    except (TypeError, ValueError):
                        row["row_index"] = i + 1
                    body_rows.append(row)
                already = False
                if body_rows:
                    first_cells = [
                        str(c or "").strip()
                        for c in (body_rows[0].get("cells") or [])
                    ]
                    stolen_norm = [str(c or "").strip() for c in stolen]
                    if first_cells[:4] == stolen_norm[:4]:
                        already = True
                table = dict(table)
                if already:
                    table["rows"] = body_rows
                else:
                    table["rows"] = [
                        {
                            "row_index": 0,
                            "cells": list(stolen),
                            "is_total_row": False,
                        }
                    ] + body_rows
            errors.append("NAME_PACK_FOUR_QTY_DATA_HEADER")
            qty_indexes = _name_pack_four_qty_source_indexes(table.get("rows") or [])
            header_used["name_pack_qty_indexes"] = qty_indexes
            logger.info(
                "VISION_TABLE NAME_PACK_FOUR_QTY_DATA_HEADER "
                "column_count=%s indexes=%s request_id=%s",
                column_count,
                qty_indexes,
                request_id,
            )
        else:
            if _x_order_violation(header_cells):
                # Vision cell arrays are col_index-ordered; unsorted x_center must
                # not discard an otherwise readable table (Qoh/Value/Age grids).
                logger.info(
                    "VISION_TABLE_X_ORDER_RELAXED request_id=%s cols=%s",
                    request_id,
                    len(header_cells),
                )
                for cell in header_cells:
                    if isinstance(cell, dict):
                        cell["x_center"] = None
            resolved = resolve_columns(header_cells)
            columns = list(resolved.get("columns") or [])
            for err in resolved.get("errors") or []:
                code = err.get("code") if isinstance(err, dict) else str(err)
                if code:
                    errors.append(str(code))
            # Do not let the model invent free_in from numeric "headers".
            proposed = table.get("proposed_mapping") or []
            if data_as_headers:
                proposed = [
                    e
                    for e in proposed
                    if not (
                        isinstance(e, dict)
                        and str(e.get("canonical") or e.get("field") or "")
                        in {"free_in_qty", "free_out_qty"}
                    )
                ]
            columns = _merge_proposed_mapping(columns, proposed, errors)
            # Prefer a surgical pack-column shift when headers are otherwise good.
            columns = _shift_pack_out_of_qty_headers(
                columns, table.get("rows") or [], errors
            )
            # FREE/P.RETURN qty-only: ITEM chrome missing → PACK header over names.
            # Must run after pack_shift (which skips when a pack col exists).
            columns = _repair_missing_item_before_pack(
                columns, table.get("rows") or [], errors
            )
            # Compact OPSTK/OPV grids: Vision often drops BOX and left-shifts qtys.
            columns = _repair_missing_box_before_opstk(
                columns, table.get("rows") or [], errors
            )
            # Product-wise Opening/Receipt/Issues: same BOX miss left-shifts Opening.
            columns = _repair_missing_box_before_opening(
                columns, table.get("rows") or [], errors
            )
            force_layout = bool(
                data_as_headers and _data_header_layout_repair_enabled()
            )
            columns = _apply_cell_layout_qty_value_repair(
                columns,
                table.get("rows") or [],
                column_count,
                errors,
                force=force_layout,
            )
            if force_layout:
                errors.append("DATA_HEADER_LAYOUT_REPAIR")
            columns = _repair_ssa_sale_return_before_repl(columns, errors)
            columns = _repair_ssa_missing_sales_after_total(columns, errors)
            # Vision dropped Sales Value from headers but kept it in row cells
            # (…|Sales Free|Sales Value|Cl.Stock|Cl.Value). Insert the missing
            # sales_value slot before truncating overflow cells.
            columns, column_count = _insert_missing_sales_value_column(
                columns, table.get("rows") or [], column_count, errors
            )
            # Fanout ORIC qty+value uses cols 0..8; Vision often reports
            # column_count=8 (pack ate a slot). Widen so CLOSING VALUE maps.
            # Also widen after synthetic Group Wise Purchase Rtn inserts so
            # Closing Value keeps its own col_index instead of being truncated.
            max_idx = max(
                (
                    int(c.get("col_index") or 0)
                    for c in columns
                    if isinstance(c, dict)
                ),
                default=-1,
            )
            need = max_idx + 1
            if need > column_count and (
                _columns_are_oric_qty_value_grid(columns)
                or _synthetic_group_wise_rtn_col_index(columns) is not None
                or _columns_look_like_group_wise_opvalue_layout(columns)
            ):
                logger.info(
                    "VISION_TABLE COLUMN_COUNT_WIDEN from=%s to=%s "
                    "reason=oric_or_group_wise_rtn",
                    column_count,
                    need,
                )
                column_count = need
            header_used = {
                "column_count": column_count,
                "columns": columns,
                "header_cells": header_cells,
            }
            # Never poison later pages / final stamp with data-as-header maps
            # (including forced cell_layout qty|value guesses from product rows).
            if data_as_headers:
                header_used = {
                    **header_used,
                    "data_as_headers": True,
                    "untrusted_carry": True,
                }
    elif carry_header and isinstance(carry_header, dict):
        carried_count = int(carry_header.get("column_count") or 0)
        carry_cols = list(carry_header.get("columns") or [])
        if carried_count != column_count:
            # Eager top/bottom halves often disagree on trailing EXPIRY / empty
            # slots. ORIC qty|value carry must still map the bottom half — a
            # hard STRUCTURAL_ERROR here discards KOFLET-style ISSUE rows.
            if _columns_are_oric_qty_value_grid(carry_cols) and abs(
                carried_count - int(column_count or 0)
            ) <= 4:
                logger.info(
                    "VISION_TABLE ORIC_QV_CARRY_COUNT_RELAX carried=%s batch=%s "
                    "request_id=%s",
                    carried_count,
                    column_count,
                    request_id,
                )
                column_count = carried_count
                columns = carry_cols
                header_used = carry_header
            else:
                errors.append("STRUCTURAL_ERROR")
                return {
                    "line_items": [],
                    "column_map": [],
                    "errors": errors,
                    "header_used": carry_header,
                    "totals_rows": [],
                }
        else:
            columns = carry_cols
            header_used = carry_header
    else:
        table_rows = list(table.get("rows") or [])
        repaired_columns: Optional[List[Dict[str, Any]]] = None
        if column_count >= 4 and len(table_rows) >= 2:
            stub_columns = [
                {
                    "col_index": i,
                    "header_text": "",
                    "canonical": "ignore",
                    "source": "empty_header",
                }
                for i in range(column_count)
            ]
            cand_cols = _apply_cell_layout_qty_value_repair(
                stub_columns,
                table_rows,
                column_count,
                errors,
                force=True,
            )
            mapped_canons = {
                str(c.get("canonical") or "ignore")
                for c in cand_cols
                if isinstance(c, dict)
            } - {"ignore"}
            if (
                any(
                    isinstance(c, dict) and c.get("source") == "cell_layout"
                    for c in cand_cols
                )
                and len(mapped_canons) >= 6
                and (
                    "closing_qty" in mapped_canons
                    or "sales_qty" in mapped_canons
                    or "opening_qty" in mapped_canons
                )
            ):
                repaired_columns = cand_cols
        if repaired_columns is not None:
            columns = repaired_columns
            errors.append("DATA_HEADER_LAYOUT_REPAIR")
            header_used = {
                "column_count": column_count,
                "columns": columns,
                "header_cells": [],
                "data_as_headers": True,
                "untrusted_carry": True,
            }
        else:
            errors.append("STRUCTURAL_ERROR")
            return {
                "line_items": [],
                "column_map": [],
                "errors": errors,
                "header_used": None,
                "totals_rows": [],
            }

    col_to_canon = {
        int(c["col_index"]): str(c.get("canonical") or "ignore")
        for c in columns
        if isinstance(c, dict)
    }
    printed_fields = sorted(
        {
            str(c.get("canonical"))
            for c in columns
            if isinstance(c, dict)
            and c.get("canonical")
            and c.get("canonical") != "ignore"
        }
    )

    _log_vision_boundary(
        "resolved_headers",
        {
            "column_count": column_count,
            "columns": [
                {
                    "col_index": int(c.get("col_index") or 0),
                    "header_text": c.get("header_text"),
                    "canonical": c.get("canonical"),
                    "source": c.get("source"),
                }
                for c in columns
                if isinstance(c, dict)
            ],
        },
        request_id=request_id,
    )

    unreadable = set()
    for cell in table.get("unreadable_cells") or []:
        if not isinstance(cell, dict):
            continue
        try:
            unreadable.add((int(cell["row_index"]), int(cell["col_index"])))
        except (KeyError, TypeError, ValueError):
            continue

    line_items: List[Dict[str, Any]] = []
    totals_rows: List[Dict[str, Any]] = []
    leading_banner_items: List[Dict[str, Any]] = []
    seen_product_row = False

    for row in table.get("rows") or []:
        if not isinstance(row, dict):
            continue
        try:
            row_index = int(row.get("row_index"))
        except (TypeError, ValueError):
            continue
        cells = list(row.get("cells") or [])
        if any(
            isinstance(c, dict) and c.get("source") == _NAME_PACK_FOUR_QTY_SOURCE
            for c in columns
        ):
            indexes = []
            if isinstance(header_used, dict):
                indexes = list(header_used.get("name_pack_qty_indexes") or [])
            if indexes:
                cells = _collapse_name_pack_four_qty_cells(cells, indexes)
            # Printed hyphen is zero on Name|Pack|Opening|Receipt|Sales|Closing.
            for c in columns:
                if not isinstance(c, dict):
                    continue
                if c.get("canonical") not in {
                    "opening_qty",
                    "purchase_qty",
                    "sales_qty",
                    "closing_qty",
                }:
                    continue
                try:
                    idx = int(c.get("col_index"))
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(cells) and _DASH_QTY_CELL_RE.fullmatch(
                    str(cells[idx] or "").strip()
                ):
                    cells[idx] = "0"
        unlabeled_pack: Optional[str] = None
        cells, unlabeled_pack = _extract_unlabeled_pack_token(
            cells, columns, column_count, inplace=use_carry
        )
        cells, column_count = _align_oric_qv_cells_after_pack_peel(
            cells,
            columns,
            column_count,
            peeled_pack=bool(unlabeled_pack) and not use_carry,
        )
        cells, column_count = _repair_cells_rate_opening_glue(
            cells, columns, column_count
        )
        cells, column_count = _repair_cells_primary_closing_decimal_swap(
            cells, columns, column_count
        )
        cells, column_count = _align_oric_qv_blank_opening_qty(
            cells, columns, column_count
        )
        cells, column_count = _align_oric_qv_blank_receipt_qty(
            cells, columns, column_count
        )
        cells, code_item_aligned = _align_cells_blank_code_holds_item(cells, columns)
        if code_item_aligned:
            errors.append("ALIGN_BLANK_CODE_ITEM")
        # Restore omitted Purchase Rtn cell BEFORE end-padding so Closing Value
        # is not left null while Sales digits sit under the wrong headers.
        cells, column_count, rtn_inserted = _align_cells_insert_missing_group_wise_rtn(
            cells, columns, column_count
        )
        if rtn_inserted:
            errors.append("GROUP_WISE_RTN_CELL_INSERTED")
        if len(cells) < column_count:
            # Still short after mid-column restore — trailing empties only.
            cells = cells + [None] * (column_count - len(cells))
            if _columns_look_like_group_wise_opvalue_layout(columns):
                errors.append("GROUP_WISE_CELL_COUNT_SHORT")
        elif len(cells) > column_count:
            cells = cells[:column_count]
        if not row.get("is_total_row") and not (
            cells and _is_vision_total_row_name(cells[0])
        ):
            _normalize_all_zero_decimal_qty_value_pairs(cells, columns)
        cells, _dropped_pair = _repair_cells_dropped_pair_value_shift(
            cells, columns, column_count
        )
        if _dropped_pair:
            errors.append("DROPPED_PAIR_VALUE_SHIFT")
        cells, column_count = _align_item_pack_free_sale_left_shift_cells(
            cells, columns, column_count
        )

        # TOTAL lines often skip packing; realign before column assignment.
        product_hint = None
        for c in columns:
            if isinstance(c, dict) and c.get("canonical") == "product_name":
                try:
                    pi = int(c["col_index"])
                    if 0 <= pi < len(cells):
                        product_hint = cells[pi]
                except (TypeError, ValueError, KeyError):
                    pass
                break
        if row.get("is_total_row") or (
            isinstance(product_hint, str)
            and re.match(r"^\s*TOTAL\b", product_hint, re.I)
        ):
            cells = _realign_cells_skipping_absent_pack(cells, columns)
            cells, column_count = _align_oric_qv_total_dup_opening_value(
                cells, columns, column_count
            )

        physical_pairs = {
            str(i): cells[i] for i in range(column_count) if i < len(cells)
        }
        _log_vision_boundary(
            "physical_cells",
            {
                "row_index": row_index,
                "product_text": cells[0] if cells else None,
                "physical_column_index_value_pairs": physical_pairs,
            },
            request_id=request_id,
        )

        tokens = [{"col_index": i, "text": cells[i]} for i in range(column_count)]
        assigned = assign_cells(tokens, columns)
        fields = dict(assigned.get("fields") or {})
        for c in columns:
            canon = str(c.get("canonical") or "ignore")
            if canon != "ignore" and canon not in fields:
                fields[canon] = None
        if _recover_product_name_from_serial_cell(fields, cells, columns):
            errors.append("SERIAL_PRODUCT_NAME_RECOVERED")
        if _repair_group_wise_purchase_value_rtn_shift(fields, columns):
            errors.append("GROUP_WISE_PURCHASE_VALUE_RTN_SHIFT")
        if _flag_group_wise_collapsed_closing_slots(fields, columns):
            errors.append("GROUP_WISE_COLLAPSED_CLOSING_FLAGGED")
        if _realign_group_wise_row_fields(fields, columns, cells):
            errors.append("GROUP_WISE_ROW_CLOSING_SHIFT")

        _log_vision_boundary(
            "mapped_semantic_fields",
            {
                "row_index": row_index,
                "product_text": cells[0] if cells else None,
                "fields": {
                    "lms": fields.get("lms"),
                    "opening_qty": fields.get("opening_qty"),
                    "purchase_qty": fields.get("purchase_qty"),
                    "sales_qty": fields.get("sales_qty"),
                    "closing_qty": fields.get("closing_qty"),
                    "closing_value": fields.get("closing_value"),
                },
            },
            request_id=request_id,
        )

        unread_cols = {col for (r, col) in unreadable if r == row_index}
        _log_vision_boundary(
            "fields_to_line_item_input",
            {
                "row_index": row_index,
                "note": "vision path uses _apply_fields_to_item (not fields_to_line_item)",
                "fields": fields,
            },
            request_id=request_id,
        )
        item = _apply_fields_to_item(
            fields,
            unreadable_cols=unread_cols,
            col_to_canon=col_to_canon,
            row_index=row_index,
            printed_fields=printed_fields,
        )
        if unlabeled_pack and not item.get("packing"):
            item["packing"] = unlabeled_pack
            fs = (item.get("extra") or {}).setdefault("field_source", {})
            if isinstance(fs, dict):
                fs["pack"] = "printed"
        _log_vision_boundary(
            "fields_to_line_item_output",
            {
                "row_index": row_index,
                "product_name": item.get("product_name"),
                "lms": (item.get("extra") or {}).get("lms"),
                "opening_qty": item.get("opening_qty"),
                "receipts_qty": item.get("receipts_qty"),
                "sales_qty": item.get("sales_qty"),
                "closing_qty": item.get("closing_qty"),
                "closing_value": item.get("closing_value"),
                "field_source": (item.get("extra") or {}).get("field_source"),
            },
            request_id=request_id,
        )
        # Preserve source cells for diagnostics (never overwrite later).
        item.setdefault("extra", {})["vision_raw_cells"] = list(cells[:column_count])
        item["extra"]["vision_column_headers"] = [
            str(c.get("header_text") or "") for c in columns
        ]
        item["extra"]["physical_cells"] = physical_pairs
        _stamp_physical_header_provenance(item, columns)
        _extract_dump_and_near_expiry_cells(item, cells[:column_count], columns)
        if any(
            isinstance(c, dict)
            and c.get("source") == "zl_opening_bal_year_month_repair"
            for c in columns
        ):
            # Closing_bal_qty is a real qty even when it is >= 500. Do not let
            # the money-in-qty park move it into closing_value.
            item["extra"]["zl_year_month_qty_only"] = True
        if row.get("y_center") is not None:
            try:
                item.setdefault("extra", {})["y_center"] = float(row.get("y_center"))
            except (TypeError, ValueError):
                pass
        if fields.pop("_group_wise_collapse_sales_missing", None):
            extra_flags = list((item.get("extra") or {}).get("flags") or [])
            if "GROUP_WISE_SALES_QTY_MISSING" not in extra_flags:
                extra_flags.append("GROUP_WISE_SALES_QTY_MISSING")
            item.setdefault("extra", {})["flags"] = extra_flags
            item["extra"]["column_assignment_suspected"] = True
            item["extra"]["row_status"] = RowStatus.COLUMN_ASSIGNMENT_SUSPECTED.value
        if rtn_inserted:
            _row_flags = list((item.get("extra") or {}).get("flags") or [])
            if "GROUP_WISE_RTN_CELL_INSERTED" not in _row_flags:
                _row_flags.append("GROUP_WISE_RTN_CELL_INSERTED")
            item.setdefault("extra", {})["flags"] = _row_flags
            item["extra"]["missing_physical_column_recovered"] = "purchase_return_qty"
        if (
            row.get("is_total_row")
            or _is_lstsl_footer_label_name(str(item.get("product_name") or ""))
            or _is_vision_total_row_name(item.get("product_name"))
            or _looks_like_blank_name_group_wise_total(item, columns)
        ):
            if row.get("is_total_row") or _looks_like_blank_name_group_wise_total(
                item, columns
            ):
                item["is_total_row"] = True
                if not str(item.get("product_name") or "").strip():
                    item["product_name"] = "TOTAL"
            if _looks_like_blank_name_group_wise_total(item, columns):
                logger.info(
                    "VISION_TABLE BLANK_NAME_GROUP_WISE_TOTAL "
                    "opening=%s receipts=%s sales=%s closing=%s",
                    item.get("opening_qty"),
                    item.get("receipts_qty"),
                    item.get("sales_qty"),
                    item.get("closing_qty"),
                )
            _strip_unprinted_total_row_zero_defaults(item)
            totals_rows.append(item)
        else:
            if _is_non_product_vision_row(item):
                if (
                    not seen_product_row
                    and _is_division_banner_name(str(item.get("product_name") or ""))
                    and _item_carries_qty_payload(item)
                ):
                    leading_banner_items.append(item)
                continue
            seen_product_row = True
            _repair_wrapped_sci_notation_zero(item, columns)
            _maybe_repair_shifted_qty_row(item, printed_fields=printed_fields)
            _repair_rate_parked_in_opening_qty(item)
            _repair_rate_taken_as_opening_qty(item)
            # Re-bind MR Report fields to physical col_index before shift repairs.
            _repair_opening_stk_item_from_physical_cells(item)
            # Free-column left-shift BEFORE paisa: sale/closing money parked in
            # qty while free_in/free_out hold the real qtys. Paisa would clear
            # those qty slots and block PUR_FREE_SALE_CLOSING_SHIFT.
            _repair_free_in_issue_closing_shift(item)
            _repair_pur_free_sale_closing_left_shift(item)
            # LMS|Purc.|SALES QTY: blank Purc dropped → sale digits under pret.
            _repair_purc_return_holds_sales_qty(item)
            # RATE + SALES QTY, no Sale Value column → derive sales_value.
            _fill_sales_value_from_rate_times_qty(
                item, columns=columns, printed_fields=printed_fields
            )
            # FREE/P.RETURN qty grid: SALE digit parked under purchase FREE.
            _repair_sale_parked_in_free_in(item)
            # Sales Qty=0 with the real count under Sales Free (free_out).
            _repair_sales_qty_parked_in_free_out(item)
            # Pack|Rate|Free: Opening parked in Receipt, Sales parked in Free.
            _repair_pack_rate_opening_receipt_sales_in_free(item)
            # OpValue no-movement: Op blank, same digits under Sales/Cl.
            _repair_opvalue_opening_mirrored_in_sales(item)
            # MR Report OPENING STK|PUR FREE|SALE FREE: opening parked under Sale.
            _repair_opening_stk_no_movement_sales_mirror(item)
            # Drop free_out when it is a duplicate of sales_value money.
            _repair_clear_money_duplicate_free_out(item)
            # Group Wise OpValue: Sales Value slid into Cl.Stock, Cl qty in ClValue.
            _repair_sales_value_parked_in_closing(item)
            # Pair-shift before paisa: blank receipt VALUE must not be cleared
            # as money-in-qty (issue value parked in sales_qty).
            _repair_qty_value_pair_left_shift(item)
            # DUMP+SEP/AUG: re-window Opening..DUMP from raw cells (drop LMS).
            _repair_ssa_qty_value_dump_tail_from_raw(item)
            # OPSTK/OPV grids: dropped blank PURCV left-shifts SALE into PURCV.
            _repair_dropped_pair_value_left_shift(item)
            # SALE|SALEV zeroed; sale money parked under STOCKV (rate mismatch).
            _repair_collapsed_sale_into_closing(item)
            _repair_paisa_parked_in_qty_fields(item)
            # Lone SL.VALUE in SALES (paisa needs ≥2 money qty slots).
            _repair_sales_money_parked_in_qty(item)
            _repair_pack_shifted_open_issue_close(item)
            # UNIT/PCS + null-padded ORIC (word-split OPENING|STOCK|VALUE headers):
            # densify printed digits into oq|ov|rq|rv|iq|iv|cq|cv before ORIC
            # dash/pair repairs see hollow value slots.
            _repair_pcs_unit_oric_null_pad(item)
            _repair_oric_open_close_dash_pair(item)
            _repair_lstsl_close_parked_in_order(item)
            _repair_qty_copied_into_value_fields(item)
            _repair_missing_pair_null_shift(item)
            _repair_qty_value_pair_left_shift(item)
            _repair_ssa_qty_value_dump_tail_from_raw(item)
            _repair_issue_value_left_shift(item)
            _repair_purchase_sale_stock_left_shift(item, columns)
            _repair_sales_money_parked_in_qty(item)
            _repair_sales_value_parked_in_closing(item)
            _repair_clear_money_duplicate_free_out(item)
            _repair_opvalue_opening_mirrored_in_sales(item)
            _repair_opening_stk_no_movement_sales_mirror(item)
            _repair_closing_money_parked_in_qty(item)
            _repair_closing_qty_parked_in_value(item)
            _repair_closing_pair_interchanged(item)
            _repair_tot_qty_value_header_shift(item)
            _flag_qty_value_geometry_suspicion(item)
            _repair_negative_core_qty(item)
            _repair_unread_zero_opening(item)
            _repair_unread_zero_closing(item)
            apply_closing_derived(
                item, printed_fields=printed_fields, request_id=request_id
            )
            # Undo false close=0 when sales mirrored opening (must run after derive).
            _repair_opening_stk_no_movement_sales_mirror(item)
            _repair_opening_stk_item_from_physical_cells(item)
            _repair_pur_free_sale_closing_left_shift(item)
            # After derive: money still in qty (whole-rupee / missed earlier) → re-slot.
            _repair_purchase_sale_stock_left_shift(item, columns)
            _repair_closing_money_parked_in_qty(item)
            # Inverse: qty-only ORIC closing parked in value after money pass.
            _repair_closing_qty_parked_in_value(item)
            _repair_issue_value_left_shift(item)
            _repair_sales_money_parked_in_qty(item)
            _repair_sales_value_hundredx_scale(item)
            _repair_closing_value_hundredx_scale(item)
            _repair_closing_pair_interchanged(item)
            _repair_tot_qty_value_header_shift(item)
            # After derive: unread RATE-row zeros must not stay as printed 0
            # (identity 0=0 skips reread). Closing column is printed, so derive
            # would refill 0 if this ran earlier.
            _repair_rate_truncated_zero_row(item)
            _restore_closing_qty_from_header(item, columns)
            # ISSUE qty/value: undo CLOSING→ISSUE copies using printed header cells.
            # Defer value-gap synthesis until after focused recon recovery so
            # unread Sales+SVal pairs (0 / 0.00) still trigger pixel reread.
            _restore_issue_fields_from_header(
                item, columns, allow_value_gap_synth=False
            )
            # Re-try after qty repairs so rate×sales uses the final sales_qty.
            _fill_sales_value_from_rate_times_qty(
                item, columns=columns, printed_fields=printed_fields
            )
            line_items.append(item)

    line_items, peeled_totals = _peel_vision_total_named_items(line_items)
    if peeled_totals:
        _extend_or_merge_vision_totals(totals_rows, peeled_totals)
        logger.info(
            "VISION_TABLE TOTAL_ROW_NAME peeled=%s names=%s",
            len(peeled_totals),
            [str(i.get("product_name") or "")[:48] for i in peeled_totals],
        )

    if leading_banner_items:
        _repair_leading_banner_qty_shift(leading_banner_items, line_items)

    # After banner reattach / garbled-pack extract, re-slot OPENING…CLOSING from
    # physical_cells (incl. missing REPL IN zero) so Vision-first snapshots match
    # the printed qty grid rather than the pre-insert header assignment.
    # Only SSA purchase grids (OPENING/PURCHASES/TOTAL/SALES/CLOSING) — never
    # Group Wise Sales or bare QTY/VALUE Excel photos (serial→opening).
    if (
        line_items
        and (_banner_qty_reattach_enabled() or _ssa_garbled_pack_repair_enabled())
        and _headers_look_like_ssa_purchase_qty_grid(columns)
    ):
        try:
            from services.sales_statement_extractor import (
                _item_looks_like_group_wise_sales_headers,
                _repair_ssa_analysis_item_from_physical_cells,
            )

            for item in line_items:
                if not isinstance(item, dict):
                    continue
                if not isinstance((item.get("extra") or {}).get("physical_cells"), dict):
                    continue
                if _item_looks_like_group_wise_sales_headers(item):
                    continue
                if _headers_look_like_opening_stk_pur_free_grid(item):
                    continue
                _repair_ssa_analysis_item_from_physical_cells(item)
        except Exception:
            logger.exception("STOCK_VISION_PRE_SNAPSHOT_REMAP_FAILED")

    # Pack|Rate neighbor passes need adjacent rows (Cl Value in Sale Value,
    # Closing stolen from next product). Never invent replacement digits.
    for i, item in enumerate(line_items):
        if not isinstance(item, dict):
            continue
        nxt = line_items[i + 1] if i + 1 < len(line_items) else None
        _repair_closing_value_parked_in_sales_value(
            item, nxt if isinstance(nxt, dict) else None
        )
    _repair_pack_rate_closing_shifted_to_prev(line_items)
    for item in line_items:
        if isinstance(item, dict):
            _repair_pack_rate_sales_parked_in_receipt(item)
            _repair_pack_rate_spurious_sale_return(item)
    _clear_neighbor_stolen_closing_fields(line_items)
    for tot in totals_rows:
        if isinstance(tot, dict):
            _repair_clear_money_duplicate_free_out(tot)
            _repair_sales_qty_parked_in_free_out(tot)
            # Items: N / TOTAL VALUE under RATE → sales_value before promote.
            _remap_total_values_money_parked_in_qty(tot)

    _reconcile_near_expiry_non_deduction(line_items, totals_rows, columns)
    for item in line_items:
        _maybe_stamp_vision_first_snapshot(item)

    return {
        "line_items": line_items,
        "column_map": columns,
        "errors": errors,
        "header_used": header_used,
        "totals_rows": totals_rows,
        "stockist_name": table.get("stockist_name"),
        "stockist_address": table.get("stockist_address"),
        "company_name": table.get("company_name"),
        "statement_period": table.get("statement_period"),
    }


def map_vision_table(
    table: Dict[str, Any],
    carry_header: Optional[Dict[str, Any]] = None,
    *,
    request_id: str = "-",
) -> Dict[str, Any]:
    """Map a Vision table JSON onto line_items using the shared header resolver.

    Supports multi-table responses and a deterministic dual-column fallback split.
    """
    if not isinstance(table, dict) or table.get("error"):
        return {
            "line_items": [],
            "column_map": [],
            "errors": [str((table or {}).get("error") or "INVALID_VISION_JSON")],
            "header_used": None,
            "totals_rows": [],
            "tables_found": 0,
            "coercions": {},
        }

    req_id = request_id or str(
        (table.get("_request_id") if isinstance(table, dict) else None) or "-"
    )
    normalized, coercions = _normalize_vision_table(table, request_id=req_id)
    tables = list(normalized.get("tables") or [])

    # Dual-column fallback when the model returned one wide table.
    expanded: List[Dict[str, Any]] = []
    split_events = 0
    for t in tables:
        halves = _maybe_split_wide_table(t, request_id=req_id)
        if len(halves) > 1:
            split_events += 1
        expanded.extend(halves)

    all_items: List[Dict[str, Any]] = []
    all_totals: List[Dict[str, Any]] = []
    kv_totals: List[Dict[str, Any]] = []
    all_errors: List[str] = []
    column_map: List[Dict[str, Any]] = []
    header_used = None
    seen_keys: Dict[str, int] = {}
    rows_per_table: List[int] = []

    effective_carry = carry_header
    for t_idx, t in enumerate(expanded):
        kv_tot = _extract_kv_summary_footer_from_vision_table(t)
        if kv_tot is not None:
            rows_per_table.append(0)
            kv_totals.append(kv_tot)
            continue
        # Carry when this table lacks headers OR headers look like a data row
        # (continuation crop or detached bottom TOTAL row) — _map_single_table
        # decides whether to prefer carry.
        raw_headers = t.get("header_rows") or []
        looks_data = False
        if raw_headers:
            try:
                cc = int(t.get("column_count") or 0)
            except (TypeError, ValueError):
                cc = 0
            looks_data = _vision_header_cells_look_like_data(
                _flatten_header_cells(raw_headers, cc)
            )
        carry = (
            effective_carry
            if (not raw_headers or looks_data)
            else None
        )
        mapped = _map_single_table(t, carry_header=carry, request_id=req_id)
        all_errors.extend(str(e) for e in (mapped.get("errors") or []))
        used = mapped.get("header_used")
        if (
            isinstance(used, dict)
            and not used.get("untrusted_carry")
            and header_used is None
        ):
            header_used = used
            column_map = list(mapped.get("column_map") or [])
        elif mapped.get("column_map") and not column_map:
            column_map = list(mapped.get("column_map") or [])
        if effective_carry is None and mapped.get("column_map"):
            _mapped_cols = list(mapped.get("column_map") or [])
            try:
                _max_ci = max(
                    int(c.get("col_index") or 0)
                    for c in _mapped_cols
                    if isinstance(c, dict)
                )
            except ValueError:
                _max_ci = -1
            try:
                _t_cc = int(t.get("column_count") or 0)
            except (TypeError, ValueError):
                _t_cc = 0
            _carry_width = max(_t_cc, _max_ci + 1, len(_mapped_cols))
            if _carry_width > 0:
                effective_carry = {
                    "column_count": _carry_width,
                    "columns": _mapped_cols,
                }

        table_items = list(mapped.get("line_items") or [])
        rows_per_table.append(len(table_items))
        for item in table_items:
            extra = item.setdefault("extra", {})
            extra["table_index"] = int(t.get("table_index") if t.get("table_index") is not None else t_idx)
            # Include packing so LIV 52 SYP 200ML vs 100ML are not false duplicates.
            pack_key = _normalize_product_key(item.get("packing") or "")
            name_key = _normalize_product_key(item.get("product_name"))
            key = f"{name_key}|{pack_key}" if name_key else ""
            if key:
                if key in seen_keys:
                    prev = seen_keys[key]
                    prev_item = (
                        all_items[prev]
                        if 0 <= prev < len(all_items)
                        else None
                    )
                    # Exact same name+pack+numbers (common Vision double-emit of
                    # a zero-movement SKU) — keep the first, drop the twin.
                    if (
                        isinstance(prev_item, dict)
                        and _numeric_fingerprint(prev_item)
                        == _numeric_fingerprint(item)
                    ):
                        logger.info(
                            "VISION_TABLE DUPLICATE_PRODUCT_DROP name=%s "
                            "keep_index=%s",
                            str(item.get("product_name") or "")[:60],
                            prev,
                        )
                        continue
                    flags = list(extra.get("flags") or [])
                    if "DUPLICATE_PRODUCT_IN_PAGE" not in flags:
                        flags.append("DUPLICATE_PRODUCT_IN_PAGE")
                    extra["flags"] = flags
                    all_errors.append("DUPLICATE_PRODUCT_IN_PAGE")
                    # Also flag the earlier occurrence.
                    if isinstance(prev_item, dict):
                        pextra = prev_item.setdefault("extra", {})
                        pflags = list(pextra.get("flags") or [])
                        if "DUPLICATE_PRODUCT_IN_PAGE" not in pflags:
                            pflags.append("DUPLICATE_PRODUCT_IN_PAGE")
                        pextra["flags"] = pflags
                else:
                    seen_keys[key] = len(all_items)
            all_items.append(item)
        all_totals.extend(mapped.get("totals_rows") or [])

    if kv_totals:
        if all_totals:
            for _kv in kv_totals:
                _merge_pack_rate_absorbed_total_into(all_totals[-1], _kv)
        else:
            all_totals.extend(kv_totals)

    total_in_layout = False
    for col in column_map or []:
        if not isinstance(col, dict):
            continue
        if col.get("canonical") != "total_qty":
            continue
        ht = normalize_header(col.get("header_text") or "")
        if "in" in ht.split() or "total in" in ht:
            total_in_layout = True
            break
    if total_in_layout:
        for item in all_items:
            if isinstance(item, dict):
                item.setdefault("extra", {})["total_in_layout"] = True
                item["extra"]["column_map"] = column_map

    _apply_purchase_sale_stock_left_shift_pass(all_items, column_map or [])
    _apply_closing_money_parked_in_qty_pass(all_items)
    _apply_closing_qty_parked_in_value_pass(all_items)
    _apply_issue_value_left_shift_pass(all_items)
    _apply_sales_money_parked_in_qty_pass(all_items)
    _apply_sval_money_from_physical_cells_pass(
        all_items, columns=column_map or [], header_used=header_used
    )
    _apply_sales_value_hundredx_scale_pass(all_items)
    _apply_closing_pair_unswap_pass(all_items)
    _apply_tot_qty_value_header_shift_pass(all_items)
    _apply_negative_qty_unread_pass(all_items)
    _apply_unread_zero_opening_pass(all_items)
    _apply_item_pack_free_opening_in_purchase_pass(all_items, column_map or [])
    _apply_item_pack_free_sale_in_free_pass(all_items, column_map or [])
    _apply_unread_zero_closing_pass(all_items)
    _apply_closing_qty_from_header_pass(all_items, column_map or [])
    _apply_issue_from_header_pass(
        all_items, column_map or [], allow_value_gap_synth=False
    )
    _apply_zl_opening_primary_closing_rate_value_pass(all_items, column_map or [])

    return {
        "line_items": all_items,
        "column_map": column_map,
        "errors": all_errors,
        "header_used": header_used,
        "totals_rows": all_totals,
        "stockist_name": normalized.get("stockist_name"),
        "stockist_address": normalized.get("stockist_address"),
        "company_name": normalized.get("company_name"),
        "statement_period": normalized.get("statement_period"),
        "tables_found": len(expanded),
        "rows_per_table": rows_per_table,
        "coercions": coercions,
        "split_events": split_events,
        "total_in_layout": total_in_layout,
    }


def _numeric_fingerprint(item: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        item.get("opening_qty"),
        item.get("receipts_qty"),
        item.get("sales_qty"),
        item.get("closing_qty"),
        item.get("sales_value"),
        item.get("closing_value"),
    )


def _crop_overlap_prefer_identity_enabled() -> bool:
    """When crop duplicates disagree, keep the identity-balancing row."""
    return os.getenv(
        "STOCK_VISION_CROP_OVERLAP_PREFER_IDENTITY", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _item_stock_identity_ok(item: Dict[str, Any]) -> bool:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("stock_identity_ok") is True:
        return True
    recon = extra.get("reconciliation") if isinstance(extra.get("reconciliation"), dict) else {}
    if recon.get("valid") is True:
        return True
    try:
        opening = float(item.get("opening_qty") or 0)
        receipt = float(item.get("receipts_qty") or 0)
        sales = float(item.get("sales_qty") or 0)
        closing = item.get("closing_qty")
        if closing is None:
            return False
        return abs((opening + receipt - sales) - float(closing)) <= 0.51
    except (TypeError, ValueError):
        return False


def _item_has_nonzero_qty(item: Dict[str, Any]) -> bool:
    """True when any movement/closing qty is a non-zero printed-looking number."""
    for key in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
        try:
            if abs(float(item.get(key) or 0.0)) > 1e-9:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _item_has_printed_closing_pair(item: Dict[str, Any]) -> bool:
    """True when Closing qty and Cl Value both look printed/non-empty."""
    if not isinstance(item, dict):
        return False
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    try:
        cq = item.get("closing_qty")
        cv = item.get("closing_value")
        if cq is None or cv is None:
            return False
        if abs(float(cq)) <= 1e-9 and abs(float(cv)) <= 1e-9:
            return False
    except (TypeError, ValueError):
        return False
    if fs.get("closing_qty") == "missing" or fs.get("closing_value") == "missing":
        return False
    return True


def _extract_leading_serial_no(name: Any) -> Optional[str]:
    text = str(name or "").strip()
    m = re.match(r"^(\d{1,4})(?:\s+|\.|\)|-)+", text)
    return m.group(1) if m else None


def _strip_leading_serial_from_product_name(item: Dict[str, Any]) -> bool:
    """Move glued MR Report SNO out of product_name into extra.serial_no."""
    if not isinstance(item, dict):
        return False
    name = str(item.get("product_name") or "").strip()
    sno = _extract_leading_serial_no(name)
    if not sno:
        return False
    cleaned = re.sub(r"^\d{1,4}(?:\s+|\.|\)|-)+", "", name).strip()
    if not cleaned or cleaned == name:
        return False
    item["product_name"] = cleaned
    extra = item.setdefault("extra", {})
    if isinstance(extra, dict):
        extra["serial_no"] = sno
    return True


def _opening_stk_row_fill_score(item: Dict[str, Any]) -> int:
    """Prefer the twin that kept more printed qty/value slots."""
    score = 0
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    for key in (
        "opening_qty",
        "opening_value",
        "receipts_qty",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    ):
        raw = item.get(key)
        if raw is None and key in {"opening_value"} and isinstance(extra, dict):
            raw = extra.get(key)
        try:
            if raw is not None and abs(float(raw)) > 0.001:
                score += 1
        except (TypeError, ValueError):
            continue
    if isinstance(extra, dict):
        for key in ("purchase_value", "free_in_qty", "free_out_qty"):
            try:
                if extra.get(key) is not None and abs(float(extra.get(key))) > 0.001:
                    score += 1
            except (TypeError, ValueError):
                continue
    return score


def dedupe_crop_overlap_rows(
    items: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Dedupe tall-crop overlap: same name + same numbers → keep one.

    Same name but different numbers → keep both, flag CROP_OVERLAP_CONFLICT,
    unless prefer-identity is on and exactly one side balances — then keep that.
    Hollow all-zero rows from a bad bottom half lose to a non-zero twin (0=0=0
    would otherwise look identity-ok and keep both).
    """
    errors: List[str] = []
    out: List[Dict[str, Any]] = []
    by_key: Dict[str, List[int]] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        _strip_leading_serial_from_product_name(item)
        sno = None
        extra0 = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if isinstance(extra0, dict):
            sno = extra0.get("serial_no")
        name_key = _normalize_product_key(item.get("product_name"))
        key = f"sno:{sno}" if sno else name_key
        if not key:
            out.append(item)
            continue
        idxs = by_key.get(key) or []
        # Same SKU under different keys (sno vs name-only crop) — also match name.
        if sno and name_key:
            for alt_key, alt_idxs in list(by_key.items()):
                if alt_key == key:
                    continue
                if alt_key == name_key or alt_key.endswith(name_key):
                    idxs = list(dict.fromkeys(list(idxs) + list(alt_idxs)))
        matched_exact = False
        conflict = False
        replaced = False
        for idx in idxs:
            prev = out[idx]
            if _numeric_fingerprint(prev) == _numeric_fingerprint(item):
                matched_exact = True
                break
            conflict = True
            if _crop_overlap_prefer_identity_enabled():
                prev_nz = _item_has_nonzero_qty(prev)
                item_nz = _item_has_nonzero_qty(item)
                # Bottom-half hollow twins (all zeros) vs real top-half row.
                if item_nz and not prev_nz:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_NONEMPTY "
                        "keep_new product=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    out[idx] = item
                    replaced = True
                    break
                if prev_nz and not item_nz:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_NONEMPTY "
                        "keep_prev product=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    matched_exact = True  # drop hollow new
                    break
                prev_ok = _item_stock_identity_ok(prev)
                item_ok = _item_stock_identity_ok(item)
                if item_ok and not prev_ok:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_IDENTITY "
                        "keep_new product=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    out[idx] = item
                    replaced = True
                    break
                if prev_ok and not item_ok:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_IDENTITY "
                        "keep_prev product=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    matched_exact = True  # drop new
                    break
                # MR Report dual crops: neither balances — keep the fuller mapping.
                if (
                    _headers_look_like_opening_stk_pur_free_grid(prev)
                    or _headers_look_like_opening_stk_pur_free_grid(item)
                ):
                    prev_fill = _opening_stk_row_fill_score(prev)
                    item_fill = _opening_stk_row_fill_score(item)
                    if item_fill > prev_fill + 1:
                        logger.info(
                            "VISION_TABLE CROP_OVERLAP_PREFER_FULLER "
                            "keep_new product=%s fill=%s>%s",
                            str(item.get("product_name") or "")[:60],
                            item_fill,
                            prev_fill,
                        )
                        out[idx] = item
                        replaced = True
                        break
                    if prev_fill > item_fill + 1:
                        logger.info(
                            "VISION_TABLE CROP_OVERLAP_PREFER_FULLER "
                            "keep_prev product=%s fill=%s>%s",
                            str(item.get("product_name") or "")[:60],
                            prev_fill,
                            item_fill,
                        )
                        matched_exact = True
                        break
                # Prefer the twin that kept Closing + Cl Value digits.
                prev_cl = _item_has_printed_closing_pair(prev)
                item_cl = _item_has_printed_closing_pair(item)
                if item_cl and not prev_cl:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_CLOSING "
                        "keep_new product=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    out[idx] = item
                    replaced = True
                    break
                if prev_cl and not item_cl:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_CLOSING "
                        "keep_prev product=%s",
                        str(item.get("product_name") or "")[:60],
                    )
                    matched_exact = True
                    break
                # Both have closing but neither balances — keep closer identity.
                prev_err = _ssa_simple_identity_error(prev)
                item_err = _ssa_simple_identity_error(item)
                if (
                    prev_err is not None
                    and item_err is not None
                    and abs(item_err - prev_err) > 0.51
                ):
                    if item_err < prev_err:
                        logger.info(
                            "VISION_TABLE CROP_OVERLAP_PREFER_CLOSER_IDENTITY "
                            "keep_new product=%s err=%.2f<%.2f",
                            str(item.get("product_name") or "")[:60],
                            item_err,
                            prev_err,
                        )
                        out[idx] = item
                        replaced = True
                        break
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_PREFER_CLOSER_IDENTITY "
                        "keep_prev product=%s err=%.2f<%.2f",
                        str(item.get("product_name") or "")[:60],
                        prev_err,
                        item_err,
                    )
                    matched_exact = True
                    break
        if matched_exact or replaced:
            continue
        if conflict and sno and idxs:
            # Same MR Report serial from overlapping crops — keep exactly one.
            best_idx = idxs[0]
            best = out[best_idx]
            if (
                _headers_look_like_opening_stk_pur_free_grid(item)
                or _headers_look_like_opening_stk_pur_free_grid(best)
            ):
                item_fill = _opening_stk_row_fill_score(item)
                best_fill = _opening_stk_row_fill_score(best)
                item_err = _ssa_simple_identity_error(item)
                best_err = _ssa_simple_identity_error(best)
                take_new = item_fill > best_fill
                if (
                    not take_new
                    and item_err is not None
                    and best_err is not None
                    and item_err + 0.51 < best_err
                ):
                    take_new = True
                if take_new:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_SERIAL_KEEP_NEW "
                        "sno=%s product=%s fill=%s",
                        sno,
                        str(item.get("product_name") or "")[:60],
                        item_fill,
                    )
                    out[best_idx] = item
                else:
                    logger.info(
                        "VISION_TABLE CROP_OVERLAP_SERIAL_KEEP_PREV "
                        "sno=%s product=%s fill=%s",
                        sno,
                        str(best.get("product_name") or "")[:60],
                        best_fill,
                    )
                continue
        if conflict:
            extra = item.setdefault("extra", {})
            flags = list(extra.get("flags") or [])
            if "CROP_OVERLAP_CONFLICT" not in flags:
                flags.append("CROP_OVERLAP_CONFLICT")
            extra["flags"] = flags
            errors.append("CROP_OVERLAP_CONFLICT")
            for idx in idxs:
                pextra = out[idx].setdefault("extra", {})
                pflags = list(pextra.get("flags") or [])
                if "CROP_OVERLAP_CONFLICT" not in pflags:
                    pflags.append("CROP_OVERLAP_CONFLICT")
                pextra["flags"] = pflags
        by_key.setdefault(key, []).append(len(out))
        if name_key and key != name_key:
            by_key.setdefault(name_key, []).append(len(out))
        out.append(item)
    out = _drop_swil_truncated_crop_twins(out)
    return out, errors


def _item_has_swil_receipt_issue_headers(item: Dict[str, Any]) -> bool:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    hdrs = extra.get("vision_column_headers") if isinstance(extra, dict) else None
    if not isinstance(hdrs, (list, tuple)):
        return False
    blob = " ".join(str(h or "") for h in hdrs)
    return bool(
        re.search(r"Receipt\s*/\s*Pur", blob, re.I)
        and re.search(r"Issue\s*/\s*Sales", blob, re.I)
    )


def _drop_swil_truncated_crop_twins(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop a vertical-split twin whose name glued a pack digit and lost closing.

    Only when one side already has Receipt/Pur + Issue/Sales headers, the names
    share a long prefix, and opening and sales qty match. The row that still
    has a closing qty is kept.
    """
    kept: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        name = _normalize_product_key(item.get("product_name"))
        drop = False
        for prev in kept:
            if not (
                _item_has_swil_receipt_issue_headers(item)
                or _item_has_swil_receipt_issue_headers(prev)
            ):
                continue
            prev_name = _normalize_product_key(prev.get("product_name"))
            if not name or not prev_name or name == prev_name:
                continue
            short, long = (
                (name, prev_name) if len(name) <= len(prev_name) else (prev_name, name)
            )
            if len(short) < 12 or not long.startswith(short):
                continue
            try:
                same_move = (
                    abs(float(item.get("opening_qty") or 0) - float(prev.get("opening_qty") or 0))
                    <= 0.01
                    and abs(float(item.get("sales_qty") or 0) - float(prev.get("sales_qty") or 0))
                    <= 0.01
                )
            except (TypeError, ValueError):
                continue
            if not same_move:
                continue
            if item.get("closing_qty") is None and prev.get("closing_qty") is not None:
                logger.info(
                    "VISION_TABLE CROP_OVERLAP_SWIL_TRUNCATED_NAME drop=%s keep=%s",
                    str(item.get("product_name") or "")[:60],
                    str(prev.get("product_name") or "")[:60],
                )
                drop = True
                break
        if not drop:
            kept.append(item)
    return kept


def _ssa_simple_identity_error(item: Dict[str, Any]) -> Optional[float]:
    """Opening+purchase+sale_ret - sales - purch_ret - closing absolute error."""
    if not isinstance(item, dict):
        return None
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    try:
        opening = float(item.get("opening_qty") or 0)
        purchase = float(item.get("receipts_qty") or 0)
        sale_ret = float(extra.get("sale_return") or 0)
        sales = float(item.get("sales_qty") or 0)
        purch_ret = float(extra.get("purchase_return") or 0)
        closing = item.get("closing_qty")
        if closing is None:
            return None
        expected = opening + purchase + sale_ret - sales - purch_ret
        return abs(expected - float(closing))
    except (TypeError, ValueError):
        return None


def _ssa_expected_closing(item: Dict[str, Any]) -> Optional[float]:
    if not isinstance(item, dict):
        return None
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    try:
        return (
            float(item.get("opening_qty") or 0)
            + float(item.get("receipts_qty") or 0)
            + float(extra.get("sale_return") or 0)
            - float(item.get("sales_qty") or 0)
            - float(extra.get("purchase_return") or 0)
        )
    except (TypeError, ValueError):
        return None


def detect_ssa_neighbor_contamination_indices(
    items: Sequence[Dict[str, Any]],
) -> List[int]:
    """List indices where row i appears to hold row i+1's sales and/or closing.

    Generic geometry/identity signal only — never invents replacement digits.
    Used to prioritize focused Vision re-reads of the affected printed rows.
    """
    out: List[int] = []
    for i in range(len(items) - 1):
        a = items[i]
        b = items[i + 1]
        if not isinstance(a, dict) or not isinstance(b, dict):
            continue
        try:
            oa = float(a.get("opening_qty") or 0)
            sa = float(a.get("sales_qty") or 0)
            ca = a.get("closing_qty")
            ob = float(b.get("opening_qty") or 0)
            sb = float(b.get("sales_qty") or 0)
            cb = b.get("closing_qty")
            ca_f = float(ca) if ca is not None else None
            cb_f = float(cb) if cb is not None else None
        except (TypeError, ValueError):
            continue
        if ob < 1.0:
            continue
        a_err = _ssa_simple_identity_error(a)
        b_sc_empty = abs(sb) < 0.01 and (cb_f is None or abs(cb_f) < 0.01)

        # Pattern 1: a holds sales+closing that balance b; b's sales/closing empty.
        if (
            a_err is not None
            and a_err > 1.01
            and b_sc_empty
            and sa >= 0.01
            and ca_f is not None
            and abs(ob - sa - ca_f) <= 0.51
        ):
            out.extend([i, i + 1])
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION kind=sales_closing_steal "
                "prev=%r next=%r sales=%s closing=%s next_opening=%s",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
                sa,
                ca_f,
                ob,
            )
            continue

        # Pattern 1c: last product emptied; penultimate still holds a sales digit.
        if (
            i == len(items) - 2
            and b_sc_empty
            and sa >= 0.01
            and sa + 0.51 < ob
            and (a_err is None or a_err > 0.51)
        ):
            out.extend([i, i + 1])
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION kind=trailing_sales_steal "
                "prev=%r next=%r sales=%s next_opening=%s",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
                sa,
                ob,
            )
            continue

        # Pattern 2: a.closing matches b's expected closing; b.closing empty/zero.
        b_exp = _ssa_expected_closing(b)
        b_close_empty = cb_f is None or abs(cb_f) < 0.01
        if (
            a_err is not None
            and a_err > 1.01
            and b_close_empty
            and ca_f is not None
            and abs(ca_f) >= 1.0
            and b_exp is not None
            and abs(b_exp) >= 1.0
            and abs(ca_f - b_exp) <= 0.51
            and abs(oa) >= 1.0
        ):
            out.extend([i, i + 1])
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION kind=closing_steal "
                "prev=%r next=%r prev_closing=%s next_expected=%s",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
                ca_f,
                b_exp,
            )
            continue

        # Pattern 3: sparse ORIC dash hallucination — Vision fills RECEIPT=ISSUE
        # with a borrowed digit so opening+receipt-sales still equals closing
        # (a_err≈0), while the next row is emptied or uniformly overwritten.
        try:
            ra = float(a.get("receipts_qty") or 0)
        except (TypeError, ValueError):
            ra = 0.0
        b_receipts = 0.0
        try:
            b_receipts = float(b.get("receipts_qty") or 0)
        except (TypeError, ValueError):
            b_receipts = 0.0
        a_sparse_fill = (
            abs(ra - sa) < 0.01
            and sa >= 1.0
            and sa > oa + 0.51
            and ca_f is not None
            and abs(oa - ca_f) < 0.01
            and oa >= 0.01
            and (a_err is None or a_err <= 1.01)
        )
        b_uniform = (
            ob >= 1.0
            and abs(ob - b_receipts) < 0.01
            and abs(ob - sb) < 0.01
            and cb_f is not None
            and abs(ob - cb_f) < 0.01
        )
        b_emptied = (
            abs(b_receipts) < 0.01
            and abs(sb) < 0.01
            and (cb_f is None or abs(cb_f) < 0.01)
        )
        if a_sparse_fill and (b_uniform or b_emptied) and abs(sa - ob) > 0.51:
            out.extend([i, i + 1])
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION kind=oric_receipt_issue_steal "
                "prev=%r next=%r receipt_sales=%s next_opening=%s",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
                sa,
                ob,
            )
            continue

        # Pattern 4: qty|VALUE dump vertical slide — a fails identity while
        # sharing sales with b, or the next named row is emptied (bottom page).
        b_err = _ssa_simple_identity_error(b)
        shared_sales = sa >= 0.01 and abs(sa - sb) <= 0.01
        if (
            a_err is not None
            and a_err > 1.01
            and shared_sales
            and b_err is not None
            and b_err <= 0.51
            and oa >= 1.0
        ):
            out.extend([i, i + 1])
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION kind=shared_sales_slide "
                "prev=%r next=%r sales=%s",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
                sa,
            )
            continue
        if (
            b_emptied
            and oa >= 1.0
            and ob >= 1.0
            and (a_err is None or a_err > 0.51)
            and i >= max(0, len(items) - 6)
        ):
            # Bottom-of-page emptied neighbor — force focused reread of both.
            out.extend([i, i + 1])
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION kind=bottom_row_emptied "
                "prev=%r next=%r",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
            )
    return sorted(set(out))


def _detect_qty_value_column_shift_indices(
    items: Sequence[Dict[str, Any]],
    column_map: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[int]:
    """Flag rows with an orphan monetary value under a 0-qty column.

    Triggered only on paired Qty+Value tables (e.g. OP QTY/AMT, PUR QTY/AMT,
    SALE QTY/AMT, CLOSING QTY/AMT) so both horizontal money shifts (active
    qty missing its value on the same row) and vertical row-bleed orphans
    (0-qty PUR/SALE stealing the next row's value while OP/CL remain intact)
    are re-read cleanly on focused crops.
    """
    canons = {
        str(c.get("canonical") or "")
        for c in (column_map or [])
        if isinstance(c, dict)
    }
    has_op_pair = "opening_qty" in canons and "opening_value" in canons
    has_pur_pair = (
        ("purchase_qty" in canons or "receipts_qty" in canons)
        and ("purchase_value" in canons or "receipts_value" in canons)
    )
    has_sl_pair = "sales_qty" in canons and "sales_value" in canons
    has_cl_pair = "closing_qty" in canons and "closing_value" in canons
    if sum(1 for p in (has_op_pair, has_pur_pair, has_sl_pair, has_cl_pair) if p) < 2:
        return []

    def _f(v: Any) -> float:
        try:
            return float(v) if v not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0

    out: List[int] = []
    for idx, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if extra.get("is_total_row"):
            continue
        oq = _f(item.get("opening_qty"))
        ov = _f(
            item.get("opening_value")
            if item.get("opening_value") is not None
            else extra.get("opening_value")
        )
        pq = _f(item.get("receipts_qty"))
        pv_raw = (
            extra.get("purchase_value")
            if extra.get("purchase_value") is not None
            else (
                item.get("receipts_value")
                if item.get("receipts_value") is not None
                else extra.get("receipts_value")
            )
        )
        pv = _f(pv_raw)
        sq = _f(item.get("sales_qty"))
        sv = _f(item.get("sales_value"))
        cq = _f(item.get("closing_qty"))
        cv = _f(item.get("closing_value"))

        pairs = [
            (has_op_pair, oq, ov),
            (has_pur_pair, pq, pv),
            (has_sl_pair, sq, sv),
            (has_cl_pair, cq, cv),
        ]
        orphan_val = any(
            present and abs(q) <= 0.01 and abs(v) > 0.5
            for present, q, v in pairs
        )
        missing_val = any(
            present and abs(q) > 0.01 and abs(v) <= 0.01
            for present, q, v in pairs
        )
        has_alt_qty = any(
            abs(_f(extra.get(k))) > 0.01 or abs(_f(item.get(k))) > 0.01
            for k in ("free_in_qty", "free_out_qty", "sales_free_qty", "wholesale_qty")
        )
        if orphan_val and (missing_val or not has_alt_qty):
            out.append(idx)
            logger.info(
                "STOCK_VISION_MONEY_SHIFT_FLAG row=%s product=%r op=%s/%s pur=%s/%s sl=%s/%s cl=%s/%s",
                idx,
                str(item.get("product_name") or "")[:40],
                oq,
                ov,
                pq,
                pv,
                sq,
                sv,
                cq,
                cv,
            )
    return out


def _append_recovery_indices_to_meta(
    recovery_meta: List[Dict[str, Any]],
    line_items_now: Sequence[Dict[str, Any]],
    indices: Sequence[int],
) -> None:
    """Append any missing row indices to recovery_meta and keep list_index order."""
    if not indices:
        return
    have = {
        int(e.get("list_index"))
        for e in recovery_meta
        if e.get("list_index") is not None
    }
    added = False
    for li in indices:
        if li in have or not (0 <= li < len(line_items_now)):
            continue
        it = line_items_now[li]
        ex = it.get("extra") if isinstance(it.get("extra"), dict) else {}
        vidx = ex.get("vision_row_index")
        recovery_meta.append(
            {
                "list_index": li,
                "row_index": int(vidx if vidx is not None else li),
                "product_name": it.get("product_name"),
                "y_center": ex.get("y_center"),
                "quantity_difference": 999.0,
            }
        )
        have.add(li)
        added = True
    if added:
        recovery_meta.sort(
            key=lambda e: int(
                e.get("list_index")
                if e.get("list_index") is not None
                else 0
            )
        )

def _estimate_y_center_fraction(list_index: int, n_items: int) -> float:
    """Fallback y_center when Vision emits unusable coordinates."""
    if n_items <= 0:
        return 0.5
    header_frac = 0.14
    footer_frac = 0.08
    usable = max(0.2, 1.0 - header_frac - footer_frac)
    idx = max(0, min(int(list_index), n_items - 1))
    return header_frac + usable * ((idx + 0.5) / float(n_items))


def _ssa_clear_item_fields(item: Dict[str, Any], fields: Sequence[str]) -> bool:
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    changed = False
    for field in fields:
        if item.get(field) is None and fs.get(field) == "missing":
            continue
        item[field] = None
        fs[field] = "missing"
        changed = True
    if changed:
        extra["ssa_contamination_cleared"] = True
    return changed


def clear_persistent_ssa_contamination_qty(
    items: List[Dict[str, Any]],
) -> int:
    """After a failed reread, drop disputed qty rather than keep false zeros/borrows.

    Pattern-specific: sales+closing steal clears both fields on the pair; closing
    steal clears only closing. Never copies digits across rows or invents values.
    """
    if not _ssa_focused_reread_enabled() or not items:
        return 0
    cleared = 0
    for i in range(len(items) - 1):
        a = items[i]
        b = items[i + 1]
        if not isinstance(a, dict) or not isinstance(b, dict):
            continue
        try:
            sa = float(a.get("sales_qty") or 0)
            ca = a.get("closing_qty")
            ob = float(b.get("opening_qty") or 0)
            sb = float(b.get("sales_qty") or 0)
            cb = b.get("closing_qty")
            ca_f = float(ca) if ca is not None else None
            cb_f = float(cb) if cb is not None else None
        except (TypeError, ValueError):
            continue
        if ob < 1.0:
            continue
        a_err = _ssa_simple_identity_error(a)
        b_sc_empty = abs(sb) < 0.01 and (cb_f is None or abs(cb_f) < 0.01)
        if (
            a_err is not None
            and a_err > 1.01
            and b_sc_empty
            and sa >= 0.01
            and ca_f is not None
            and abs(ob - sa - ca_f) <= 0.51
        ):
            # Full sales+closing borrow onto previous row.
            if _ssa_clear_item_fields(a, ("sales_qty", "closing_qty")):
                cleared += 1
            if _ssa_clear_item_fields(b, ("sales_qty", "closing_qty")):
                cleared += 1
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION_CLEARED kind=sales_closing "
                "prev=%r next=%r",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
            )
            continue
        if (
            i == len(items) - 2
            and b_sc_empty
            and sa >= 0.01
            and sa + 0.51 < ob
            and (a_err is None or a_err > 0.51)
        ):
            if _ssa_clear_item_fields(a, ("sales_qty", "closing_qty")):
                cleared += 1
            if _ssa_clear_item_fields(b, ("sales_qty", "closing_qty")):
                cleared += 1
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION_CLEARED kind=trailing_sales "
                "prev=%r next=%r",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
            )
            continue
        b_exp = _ssa_expected_closing(b)
        b_close_empty = cb_f is None or abs(cb_f) < 0.01
        if (
            a_err is not None
            and a_err > 1.01
            and b_close_empty
            and ca_f is not None
            and abs(ca_f) >= 1.0
            and b_exp is not None
            and abs(b_exp) >= 1.0
            and abs(ca_f - b_exp) <= 0.51
        ):
            # Closing-only borrow — keep sales on both rows.
            if _ssa_clear_item_fields(a, ("closing_qty",)):
                cleared += 1
            if _ssa_clear_item_fields(b, ("closing_qty",)):
                cleared += 1
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION_CLEARED kind=closing "
                "prev=%r next=%r",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
            )
            continue

        # Pattern 3 clear: drop disputed RECEIPT/ISSUE rather than keep borrows.
        try:
            ra = float(a.get("receipts_qty") or 0)
        except (TypeError, ValueError):
            ra = 0.0
        try:
            oa = float(a.get("opening_qty") or 0)
        except (TypeError, ValueError):
            oa = 0.0
        try:
            b_receipts = float(b.get("receipts_qty") or 0)
        except (TypeError, ValueError):
            b_receipts = 0.0
        try:
            ob = float(b.get("opening_qty") or 0)
        except (TypeError, ValueError):
            ob = 0.0
        a_sparse_fill = (
            abs(ra - sa) < 0.01
            and sa >= 1.0
            and sa > oa + 0.51
            and ca_f is not None
            and abs(oa - ca_f) < 0.01
            and oa >= 0.01
            and (a_err is None or a_err <= 1.01)
        )
        b_uniform = (
            ob >= 1.0
            and abs(ob - b_receipts) < 0.01
            and abs(ob - sb) < 0.01
            and cb_f is not None
            and abs(ob - cb_f) < 0.01
        )
        b_emptied = (
            abs(b_receipts) < 0.01
            and abs(sb) < 0.01
            and (cb_f is None or abs(cb_f) < 0.01)
        )
        if a_sparse_fill and (b_uniform or b_emptied) and abs(sa - ob) > 0.51:
            if _ssa_clear_item_fields(a, ("receipts_qty", "sales_qty")):
                cleared += 1
            if _ssa_clear_item_fields(b, ("receipts_qty", "sales_qty", "closing_qty")):
                cleared += 1
            logger.info(
                "STOCK_VISION_SSA_CONTAMINATION_CLEARED kind=oric_receipt_issue "
                "prev=%r next=%r",
                str(a.get("product_name") or "")[:40],
                str(b.get("product_name") or "")[:40],
            )
    return cleared


def prioritize_ssa_recovery_meta(
    flagged_meta: Sequence[Dict[str, Any]],
    line_items: Sequence[Dict[str, Any]],
    *,
    max_rows: int = 6,
) -> List[Dict[str, Any]]:
    """Prefer neighbor-contamination pairs; cap recovery rows for a focused reread."""
    if not flagged_meta:
        return []
    items = [i for i in line_items if isinstance(i, dict)]
    n = len(items)
    contaminated = set(detect_ssa_neighbor_contamination_indices(items))
    scored: List[Tuple[int, float, Dict[str, Any]]] = []
    for entry in flagged_meta:
        if not isinstance(entry, dict):
            continue
        try:
            list_idx = int(
                entry.get("list_index")
                if entry.get("list_index") is not None
                else entry.get("row_index")
                if entry.get("row_index") is not None
                else -1
            )
        except (TypeError, ValueError):
            list_idx = -1
        try:
            diff = abs(float(entry.get("quantity_difference") or 0))
        except (TypeError, ValueError):
            diff = 0.0
        priority = 0.0
        if list_idx in contaminated:
            priority += 1000.0
        # Prefer Total-adjacent rows — Vision often steals trailing SALES/CLOSING.
        if list_idx >= 0 and n > 0 and list_idx >= max(0, n - 8):
            priority += 500.0
        if list_idx >= 0 and n > 0:
            priority += 10.0 * (list_idx / float(n))
        priority += min(diff, 200.0)
        enriched = dict(entry)
        enriched["list_index"] = list_idx
        yf = _coerce_y_center_to_fraction(enriched.get("y_center"), None)
        if yf is None and list_idx >= 0:
            enriched["y_center"] = _estimate_y_center_fraction(list_idx, n)
            enriched["y_center_estimated"] = True
        scored.append((list_idx, priority, enriched))
    scored.sort(key=lambda t: (-t[1], t[0]))
    chosen: List[Dict[str, Any]] = []
    seen: set = set()
    for list_idx, _pri, entry in scored:
        key = list_idx if list_idx >= 0 else id(entry)
        if key in seen:
            continue
        seen.add(key)
        chosen.append(entry)
        if len(chosen) >= max_rows:
            break
    # Keep reading order for the model.
    chosen.sort(
        key=lambda e: int(e.get("list_index") if e.get("list_index") is not None else 0)
    )
    logger.info(
        "STOCK_VISION_SSA_FOCUSED_REREAD selected=%s contaminated=%s of_flagged=%s",
        [str(e.get("product_name") or "")[:40] for e in chosen],
        sorted(contaminated),
        len(flagged_meta),
    )
    return chosen


def _crop_table_header_band(
    im: Any,
    header_frac: float,
    flagged: Optional[Sequence[Dict[str, Any]]],
) -> Any:
    """Crop the table header band, shifting down when phone margins push row 0 lower."""
    w, h = im.size
    first_fy: Optional[float] = None
    for entry in flagged or []:
        if not isinstance(entry, dict):
            continue
        fy_raw = entry.get("first_row_y")
        if fy_raw is None:
            continue
        fy = _coerce_y_center_to_fraction(fy_raw, h)
        if fy is not None and (first_fy is None or fy < first_fy):
            first_fy = fy
    if first_fy is not None and header_frac < first_fy <= 0.40:
        hy0 = max(0, int((first_fy - header_frac) * h))
        hy1 = max(int(h * header_frac), min(h, int((first_fy - 0.004) * h)))
        if hy1 > hy0:
            return im.crop((0, hy0, w, hy1))
    return im.crop((0, 0, w, max(1, int(h * header_frac))))


def _resize_crop_for_vision(stacked: Any, base_w: int, scale: float) -> Any:
    """Upscale a stacked header+row crop while bounding already-upscaled width."""
    eff_scale = min(float(scale), max(1.0, 3200.0 / float(max(base_w, 1))))
    if eff_scale > 1.01:
        try:
            from PIL import Image

            try:
                resample = Image.Resampling.LANCZOS
            except AttributeError:
                resample = Image.LANCZOS  # type: ignore[attr-defined]
            return stacked.resize(
                (
                    max(1, int(stacked.width * eff_scale)),
                    max(1, int(stacked.height * eff_scale)),
                ),
                resample,
            )
        except Exception:
            return stacked
    return stacked


_GENERIC_PHARMA_FORM_WORDS = frozenset(
    {
        "TAB",
        "TABS",
        "TABLET",
        "TABLETS",
        "CAP",
        "CAPS",
        "CAPSULE",
        "CAPSULES",
        "SYP",
        "SYR",
        "SYRUP",
        "LIQ",
        "LIQUID",
        "DROP",
        "DROPS",
        "GEL",
        "WASH",
        "PASTE",
        "TOOTH",
        "TOOTHPASTE",
        "CREAM",
        "POWDER",
        "SOLUTION",
        "PACK",
        "FORTE",
        "REGULAR",
        "PAIN",
        "BISTER",
        "BLISTER",
    }
)


def _anchor_recovery_y_centers_from_ocr(
    work_im: Any,
    entries: Sequence[Dict[str, Any]],
) -> Dict[int, float]:
    """Locate true vertical y-fractions of target rows via Tesseract word boxes.

    Vision models can drift vertically on tall phone photos with empty rows or
    table margins (e.g. reporting y_center=0.84 for a row actually at 0.74),
    causing top-edge clipping on focused crops. Matches on non-generic brand
    tokens in the left half of the table so generic words like TABLET/DROPS
    never pull an unrelated row.
    """
    out: Dict[int, float] = {}
    if not entries:
        return out
    try:
        from services.sales_statement_extractor import _a2z_tesseract

        pytesseract = _a2z_tesseract()
    except Exception:
        try:
            import pytesseract  # type: ignore[no-redef]
        except Exception:
            return out
    try:
        w, h = work_im.size
        if w <= 0 or h <= 0:
            return out
        # Downscale huge portrait crops so OCR runs fast while keeping lines sharp.
        ocr_im = work_im
        if max(w, h) > 1800:
            scale_ocr = 1800.0 / float(max(w, h))
            ocr_im = work_im.resize(
                (max(1, int(w * scale_ocr)), max(1, int(h * scale_ocr)))
            )
        ow, oh = ocr_im.size
        data = pytesseract.image_to_data(
            ocr_im, output_type=pytesseract.Output.DICT
        )
    except Exception:
        return out

    words: List[Tuple[float, str]] = []
    texts = data.get("text") or []
    tops = data.get("top") or []
    heights = data.get("height") or []
    lefts = data.get("left") or []
    for i, raw in enumerate(texts):
        tok_s = str(raw or "").strip()
        if not tok_s or i >= len(tops) or i >= len(heights):
            continue
        if i < len(lefts) and float(lefts[i]) > 0.55 * float(max(ow, 1)):
            continue
        yc = (float(tops[i]) + 0.5 * float(heights[i])) / float(max(oh, 1))
        if 0.0 <= yc <= 1.0:
            words.append((yc, tok_s))
    if not words:
        return out

    words.sort(key=lambda t: t[0])
    lines: List[Tuple[float, set[str]]] = []
    cur_ys: List[float] = []
    cur_toks: List[str] = []

    def _flush_line() -> None:
        if not cur_ys:
            return
        joined = " ".join(cur_toks).upper()
        # Keep both split words and dot-collapsed forms (LIV.52 -> LIV, LIV52).
        toks = set(re.findall(r"[A-Z0-9]{3,}", joined))
        collapsed = set(re.findall(r"[A-Z0-9]{3,}", re.sub(r"[.\-]+", "", joined)))
        toks |= collapsed
        if toks:
            lines.append((sum(cur_ys) / float(len(cur_ys)), toks))

    for yc, tok_s in words:
        if cur_ys and (yc - cur_ys[-1]) > 0.008:
            _flush_line()
            cur_ys = []
            cur_toks = []
        cur_ys.append(yc)
        cur_toks.append(tok_s)
    _flush_line()

    for idx_e, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        pname = str(entry.get("product_name") or "").upper()
        raw_toks = re.findall(r"[A-Z0-9]{3,}", pname)
        dot_toks = re.findall(r"[A-Z0-9]{3,}", re.sub(r"[.\-]+", "", pname))
        all_alpha = [
            t for t in dict.fromkeys(raw_toks + dot_toks) if any(c.isalpha() for c in t)
        ]
        brand_toks = [t for t in all_alpha if t not in _GENERIC_PHARMA_FORM_WORDS]
        form_toks = [t for t in all_alpha if t in _GENERIC_PHARMA_FORM_WORDS]
        if not brand_toks:
            continue
        est_y = _coerce_y_center_to_fraction(entry.get("y_center"), work_im.size[1])
        best_score = 0.0
        best_y: Optional[float] = None
        for ly, ltoks in lines:
            brand_hits = sum(1 for t in brand_toks if t in ltoks)
            if brand_hits == 0:
                continue
            form_hits = sum(1 for t in form_toks if t in ltoks)
            score = float(brand_hits * 20 + form_hits * 3)
            if est_y is not None:
                score -= abs(ly - est_y)
            if score > best_score:
                best_score = score
                best_y = ly
        if best_y is not None:
            out[idx_e] = best_y
    return out


def _encode_vision_crop(im_obj: Any, fmt: str) -> bytes:
    """Encode a PIL crop image to JPEG/PNG bytes for Vision requests."""
    import io

    buf = io.BytesIO()
    save_im = im_obj
    if fmt == "JPEG" and save_im.mode not in ("RGB", "L"):
        save_im = save_im.convert("RGB")
    save_kw: Dict[str, Any] = {"quality": 95} if fmt == "JPEG" else {}
    save_im.save(buf, format=fmt, **save_kw)
    return buf.getvalue()


def crop_ssa_focused_recovery_bands(
    image_bytes: bytes,
    flagged: Sequence[Dict[str, Any]],
    *,
    header_frac: float = 0.12,
    row_height_frac: float = 0.05,
    scale: float = 4.0,
) -> List[bytes]:
    """High-res header+row crops; merge overlapping bands and stack compactly.

    When multiple failed/shifted bands fit cleanly into a single composite
    image (height <= max(1.15*h, 4200)), emit a single image so Vertex/Gemini
    can run at MEDIA_RESOLUTION_HIGH without 400 multi-image errors.
    """
    try:
        from PIL import Image
        import io
    except Exception:
        return crop_row_bands(image_bytes, flagged, scale=scale)

    if not flagged:
        return [image_bytes]
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            work_im = im if im.mode in ("RGB", "L") else im.convert("RGB")
            w, h = work_im.size
            if h <= 0 or w <= 0:
                return [image_bytes]
            fmt = "JPEG" if image_bytes[:2] == b"\xff\xd8" else "PNG"
            header_band = _crop_table_header_band(work_im, header_frac, flagged)
            # Cluster consecutive list_index values so neighbor pairs share a crop.
            entries = [e for e in flagged if isinstance(e, dict)]
            clusters: List[List[Dict[str, Any]]] = []
            for entry in sorted(
                entries,
                key=lambda e: int(
                    e.get("list_index") if e.get("list_index") is not None else 0
                ),
            ):
                if not clusters:
                    clusters.append([entry])
                    continue
                prev = clusters[-1][-1]
                try:
                    prev_i = int(prev.get("list_index"))
                    cur_i = int(entry.get("list_index"))
                except (TypeError, ValueError):
                    clusters.append([entry])
                    continue
                if cur_i <= prev_i + 1:
                    clusters[-1].append(entry)
                else:
                    clusters.append([entry])

            margin = max(2.2 * row_height_frac, 0.11)
            ocr_y_anchors = _anchor_recovery_y_centers_from_ocr(work_im, entries)
            entry_id_to_anchor = {
                id(e): ocr_y_anchors[i]
                for i, e in enumerate(entries)
                if i in ocr_y_anchors
            }
            resolved_bands: List[Tuple[int, int, List[str], List[Dict[str, Any]]]] = []
            fallback_out: List[bytes] = []
            all_have_ys = True
            for cluster in clusters:
                ys: List[float] = []
                for entry in cluster:
                    yf_anchor = entry_id_to_anchor.get(id(entry))
                    yf = (
                        yf_anchor
                        if yf_anchor is not None
                        else _coerce_y_center_to_fraction(entry.get("y_center"), h)
                    )
                    if yf is not None:
                        ys.append(yf)
                if not ys:
                    all_have_ys = False
                    fallback_out.extend(
                        crop_row_bands(
                            image_bytes,
                            cluster,
                            row_height_frac=row_height_frac,
                            header_frac=header_frac,
                            scale=scale,
                        )
                    )
                    continue
                y0 = max(0, int((min(ys) - margin) * h))
                y1 = min(h, int((max(ys) + margin) * h))
                if y1 <= y0:
                    y1 = min(h, y0 + max(1, int(row_height_frac * h)))
                prods = [str(e.get("product_name") or "")[:30] for e in cluster]
                resolved_bands.append((y0, y1, prods, cluster))

            # Merge overlapping / nearly adjacent bands into sorted intervals.
            merged_bands: List[Tuple[int, int, List[str]]] = []
            gap_tol = max(4, int(0.02 * h))
            for y0, y1, prods, _cluster in sorted(resolved_bands, key=lambda b: b[0]):
                if merged_bands and y0 <= merged_bands[-1][1] + gap_tol:
                    pm0, pm1, pprods = merged_bands[-1]
                    merged_bands[-1] = (pm0, max(pm1, y1), pprods + prods)
                else:
                    merged_bands.append((y0, y1, list(prods)))

            divider_h = 8
            if all_have_ys and merged_bands:
                total_h = (
                    header_band.height
                    + sum((y1 - y0) for y0, y1, _ in merged_bands)
                    + divider_h * max(0, len(merged_bands) - 1)
                )
                if len(merged_bands) <= 4 and total_h <= max(int(h * 1.15), 4200):
                    composite = Image.new(
                        work_im.mode,
                        (w, total_h),
                        color=255 if work_im.mode == "L" else (255, 255, 255),
                    )
                    cur_y = 0
                    composite.paste(header_band, (0, cur_y))
                    cur_y += header_band.height
                    all_prods: List[str] = []
                    for idx_b, (y0, y1, prods) in enumerate(merged_bands):
                        if idx_b > 0:
                            cur_y += divider_h
                        row_band = work_im.crop((0, y0, w, y1))
                        composite.paste(row_band, (0, cur_y))
                        cur_y += row_band.height
                        all_prods.extend(prods)
                    composite = _resize_crop_for_vision(composite, w, scale)
                    data = _encode_vision_crop(composite, fmt)
                    logger.info(
                        "STOCK_VISION_SSA_FOCUSED_CROP composite=true bands=%s products=%s "
                        "size=%sx%s scale=%s bytes=%s",
                        len(merged_bands),
                        all_prods,
                        composite.width,
                        composite.height,
                        scale,
                        len(data),
                    )
                    return [data]

            out: List[bytes] = list(fallback_out)
            for y0, y1, prods in merged_bands:
                row_band = work_im.crop((0, y0, w, y1))
                stacked_h = header_band.height + row_band.height
                stacked = Image.new(work_im.mode, (w, stacked_h))
                stacked.paste(header_band, (0, 0))
                stacked.paste(row_band, (0, header_band.height))
                stacked = _resize_crop_for_vision(stacked, w, scale)
                data = _encode_vision_crop(stacked, fmt)
                out.append(data)
                logger.info(
                    "STOCK_VISION_SSA_FOCUSED_CROP products=%s y0=%s y1=%s "
                    "scale=%s bytes=%s",
                    prods,
                    y0,
                    y1,
                    scale,
                    len(data),
                )
            return out or [image_bytes]
    except Exception:
        logger.exception("STOCK_VISION_SSA_FOCUSED_CROP_FAILED")
        return crop_row_bands(image_bytes, flagged, scale=scale)


def crop_row_bands(
    image_bytes: bytes,
    flagged: Sequence[Dict[str, Any]],
    *,
    row_height_frac: float = 0.035,
    header_frac: float = 0.12,
    scale: float = 2.0,
) -> List[bytes]:
    """Crop flagged rows using y_center (±1.5 row heights) plus header band; upscale."""
    try:
        from PIL import Image
        import io
    except Exception:
        return [image_bytes]

    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            work_im = im if im.mode in ("RGB", "L") else im.convert("RGB")
            w, h = work_im.size
            if h <= 0 or w <= 0:
                return [image_bytes]
            fmt = "JPEG" if image_bytes[:2] == b"\xff\xd8" else "PNG"
            header_band = _crop_table_header_band(work_im, header_frac, flagged)
            out: List[bytes] = []
            half = 1.5 * row_height_frac
            for entry in flagged or []:
                if not isinstance(entry, dict):
                    continue
                y = entry.get("y_center")
                yf = _coerce_y_center_to_fraction(y, h)
                if yf is None:
                    # Fall back to full image once.
                    buf = io.BytesIO()
                    save_im = im
                    if fmt == "JPEG" and save_im.mode not in ("RGB", "L"):
                        save_im = save_im.convert("RGB")
                    save_im.save(buf, format=fmt, quality=92)
                    out.append(buf.getvalue())
                    continue
                y0 = max(0, int((yf - half) * h))
                y1 = min(h, int((yf + half) * h))
                if y1 <= y0:
                    y1 = min(h, y0 + max(1, int(row_height_frac * h)))
                row_band = im.crop((0, y0, w, y1))
                # Stack header + row band, then upscale.
                stacked_h = header_band.height + row_band.height
                stacked = Image.new(im.mode, (w, stacked_h))
                stacked.paste(header_band, (0, 0))
                stacked.paste(row_band, (0, header_band.height))
                stacked = _resize_crop_for_vision(stacked, w, scale)
                buf = io.BytesIO()
                save_im = stacked
                if fmt == "JPEG" and save_im.mode not in ("RGB", "L"):
                    save_im = save_im.convert("RGB")
                save_kw: Dict[str, Any] = {"quality": 92} if fmt == "JPEG" else {}
                save_im.save(buf, format=fmt, **save_kw)
                out.append(buf.getvalue())
            return out or [image_bytes]
    except Exception:
        return [image_bytes]


def build_reread_prompt(flagged: List[Dict[str, Any]]) -> str:
    """Targeted digit re-read — row list only, never expected values or identity diffs."""
    labels = []
    for entry in flagged or []:
        if not isinstance(entry, dict):
            continue
        labels.append(
            f"{entry.get('row_index')}:{entry.get('product_name') or ''}".strip(":")
        )
    listed = ", ".join(labels) if labels else "(none)"
    return (
        "You are re-reading specific rows from a pharmaceutical stock statement. "
        "These rows may have misread digits. Read every digit of every cell again "
        "from the image. Do not calculate or balance anything.\n"
        "When RATE sits before OPENING: RATE is a unit price. The next cell is "
        "OPENING QTY (often a small integer), then OPENING VALUE. Never emit 0 "
        "for a visible qty digit; unread/empty is null.\n"
        f"Re-read ONLY these rows: {listed}.\n"
        "Return the same JSON shape (tables array) containing only these rows, "
        "with all columns. Copy numbers exactly as printed. Empty cells are null, "
        "never 0."
    )


def build_reconciliation_recovery_prompt(flagged: List[Dict[str, Any]]) -> str:
    """Row-level recon recovery: include mismatch context; forbid inventing balance."""
    blocks: List[str] = []
    for entry in flagged or []:
        if not isinstance(entry, dict):
            continue
        headers = entry.get("headers") or []
        header_line = ", ".join(str(h) for h in headers) if headers else "(from image)"
        name = entry.get("product_name") or ""
        blocks.append(
            f"Row {entry.get('row_index')}: {name}\n"
            f"Detected columns: {header_line}\n"
            f"Opening={entry.get('opening_qty')}, "
            f"Purchase={entry.get('purchase_qty')}, "
            f"Sales={entry.get('sales_qty')}, "
            f"SalesReturn/GoodsRet={entry.get('sales_return_qty')}, "
            f"PurchaseReturn={entry.get('purchase_return_qty')}, "
            f"ExpiryDamage={entry.get('expiry_damage_qty')}, "
            f"Sample={entry.get('sample_qty')}, "
            f"extracted Closing={entry.get('extracted_closing_qty')}.\n"
            f"Expected closing mathematically equals "
            f"{entry.get('expected_closing_qty')} "
            f"(difference={entry.get('quantity_difference')}).\n"
            "Re-read BOTH quantity AND monetary/amount cells under their exact "
            "printed column headers (do not leave OP AMT or SALE AMT inside "
            "PUR AMT when PUR QTY and PUR AMT are 0; read every small 1-2 digit "
            "quantity in OP QTY, PUR QTY, SALE QTY, CLOSING QTY without "
            "dropping digits).\n"
            "Do not change the value merely to make the arithmetic balance.\n"
            "Return the value actually visible in the source."
        )
    body = "\n\n".join(blocks) if blocks else "(none)"
    return (
        "You are re-reading ONLY the failed product rows below from a "
        "pharmaceutical stock statement image. Preserve row boundaries and "
        "column positions. Distinguish quantity columns from monetary columns.\n"
        "Do not invent numbers to satisfy a formula.\n"
        "STOCK & SALES ANALYSIS grids: each product's PACK + OPENING…CLOSING "
        "digits belong to that product's printed line only. Never attach the "
        "next product's SALES/CLOSING digits to the previous product name. "
        "The last product above a Total/Quantity footer has its own SALES and "
        "CLOSING — if digits are printed there, copy them; do not emit 0 for a "
        "visible digit and do not move those digits onto the prior row. "
        "When two consecutive products are listed, read each row independently.\n"
        "Qty-only OPENING|RECEIPT|ISSUE|CLOSING: printed dashes are null. Never "
        "copy the next row's OPENING into this row's RECEIPT or ISSUE.\n"
        "Empty/unreadable cells are null, never guessed and never forced to 0.\n"
        "When RATE sits before OPENING: RATE is a unit price. The next cell is "
        "OPENING QTY (often a small integer), then OPENING VALUE. Never emit 0 "
        "for a visible qty digit.\n\n"
        f"{body}\n\n"
        "Return the same JSON shape (tables array) containing only these rows, "
        "with all columns. Copy numbers exactly as printed. Empty cells are null, "
        "never 0."
    )


def _vision_physical_qty_fingerprint(item: Dict[str, Any]) -> Optional[Tuple[Any, ...]]:
    """Numeric fingerprint of vision physical_cells (clone detection)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    physical = extra.get("physical_cells") if isinstance(extra, dict) else None
    if not isinstance(physical, dict) or not physical:
        return None
    try:
        ordered = sorted(((int(k), v) for k, v in physical.items()), key=lambda kv: kv[0])
    except (TypeError, ValueError):
        return None
    nums: List[str] = []
    for _k, v in ordered:
        s = str(v).strip() if v is not None else ""
        if re.fullmatch(r"-?\d+(?:\.\d+)?", s) or s in {"-", "—", "–"}:
            nums.append(s)
    if len(nums) < 6:
        return None
    return tuple(nums)


def _reread_fill_zero_enabled() -> bool:
    """Copy non-zero reread digits onto unread 0/null qty cells — default ON."""
    return os.getenv(
        "STOCK_VISION_REREAD_FILL_ZERO", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _fill_zero_fields_from_reread(
    item: Dict[str, Any], candidate: Dict[str, Any]
) -> bool:
    """On a failing first row, copy printed non-zero reread qty/value into blanks.

    Does not overwrite a non-zero first-pass field and never copies reread 0.
    Identity is not used to invent a missing opening qty.
    """
    if not _reread_fill_zero_enabled():
        return False
    if not isinstance(item, dict) or not isinstance(candidate, dict):
        return False
    status, _info = classify_row(read_row_fields(item))
    if status in {
        RowStatus.VALID,
        RowStatus.MINOR_DISCREPANCY,
        RowStatus.CLOSING_DERIVED,
    }:
        return False
    extra = item.setdefault("extra", {})
    cand_extra = (
        candidate.get("extra") if isinstance(candidate.get("extra"), dict) else {}
    )
    fs = extra.setdefault("field_source", {})
    filled: List[str] = []
    top_keys = (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_value",
        "closing_value",
        "opening_value",
    )
    qty_keys = {"opening_qty", "receipts_qty", "sales_qty", "closing_qty"}
    opvalue_grid = _headers_look_like_opvalue_grid(item) or _headers_look_like_opvalue_grid(
        candidate
    )
    for key in top_keys:
        src = candidate.get(key)
        if src is None and key == "opening_value":
            src = cand_extra.get("opening_value")
        try:
            src_f = float(src) if src not in (None, "") else None
        except (TypeError, ValueError):
            src_f = None
        if src_f is None or abs(src_f) < 0.001:
            continue
        # Never copy rupees into a qty slot (or money into free_out via extra).
        if key in qty_keys and _looks_money(src_f):
            continue
        # OpValue grids keep Sales Free as free_out; do not let a reread
        # promote that digit into sales_qty (inflates Sales Qty vs footer).
        if opvalue_grid and key == "sales_qty":
            continue
        # ORIC qty|value: when first pass already printed OPENING VALUE and left
        # OPENING QTY blank (VALUE-in-QTY / blank-oq realign), do not import an
        # opening qty from a degraded reread that lost opening_value (crops often
        # park the receipt digit in OPENING).
        if (
            key == "opening_qty"
            and isinstance(fs, dict)
            and fs.get("opening_qty") == "missing"
            and fs.get("opening_value") == "printed"
            and _vision_headers_look_like_oric_qty_value(item)
        ):
            cand_ov = candidate.get("opening_value")
            if cand_ov is None:
                cand_ov = cand_extra.get("opening_value")
            try:
                cand_ov_f = float(cand_ov) if cand_ov not in (None, "") else None
            except (TypeError, ValueError):
                cand_ov_f = None
            cand_fs = (
                cand_extra.get("field_source")
                if isinstance(cand_extra.get("field_source"), dict)
                else {}
            )
            if (
                cand_ov_f is None
                or abs(cand_ov_f) < 0.001
                or cand_fs.get("opening_value") != "printed"
            ):
                continue
        dst = item.get(key)
        if key == "opening_value":
            dst = extra.get("opening_value", dst)
        if not _qty_is_blank_zero(dst):
            continue
        if key == "opening_value":
            extra["opening_value"] = src_f
            item["opening_value"] = src_f
        else:
            item[key] = src_f
        if isinstance(fs, dict):
            fs[key] = "printed"
        filled.append(key)
    # free_out is extra-only; reject money copies from the reread candidate.
    cand_fo = cand_extra.get("free_out_qty")
    try:
        cand_fo_f = float(cand_fo) if cand_fo not in (None, "") else None
    except (TypeError, ValueError):
        cand_fo_f = None
    if (
        cand_fo_f is not None
        and abs(cand_fo_f) >= 0.001
        and _looks_small_qty(cand_fo_f)
        and not _looks_money(cand_fo_f)
        and _qty_is_blank_zero(extra.get("free_out_qty"))
    ):
        extra["free_out_qty"] = cand_fo_f
        if isinstance(fs, dict):
            fs["free_out_qty"] = "printed"
        filled.append("free_out_qty")
    if not filled:
        return False
    flags = list(extra.get("flags") or [])
    if "REREAD_FILL_ZERO" not in flags:
        flags.append("REREAD_FILL_ZERO")
    extra["flags"] = flags
    logger.info(
        "VISION_TABLE REREAD_FILL_ZERO product=%s fields=%s",
        str(item.get("product_name") or "")[:60],
        ",".join(filled),
    )
    return True


def merge_reread(
    first_items: List[Dict[str, Any]],
    reread_items: List[Dict[str, Any]],
    *,
    prefer_reconciled: bool = False,
) -> List[Dict[str, Any]]:
    """Replace a row only when the re-read classifies as VALID/MINOR.

    Never mix two complete readings into one row. On a failing first row,
    unread 0/null qty cells may take a printed non-zero digit from the
    re-read (see ``_fill_zero_fields_from_reread``).
    When ``prefer_reconciled`` is True (recon recovery), also accept a
    candidate that passes stock reconciliation while the first reading fails.
    """
    from services.stock_reconciliation import reconcile_row

    def _reread_norm_code(row: Dict[str, Any]) -> str:
        code = re.sub(r"\s+", "", str(row.get("product_code") or "")).strip().upper()
        return code if len(code) >= 3 and re.search(r"\d", code) else ""

    def _reread_norm_pack(row: Dict[str, Any]) -> str:
        return _normalize_product_key(row.get("packing") or "")

    reread_by_index: Dict[int, Dict[str, Any]] = {}
    reread_by_name: Dict[str, Dict[str, Any]] = {}
    reread_by_code_name: Dict[Tuple[str, str], Dict[str, Any]] = {}
    reread_by_name_pack: Dict[Tuple[str, str], Dict[str, Any]] = {}
    reread_by_name_list: Dict[str, List[Dict[str, Any]]] = {}
    for item in reread_items or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        vidx = extra.get("vision_row_index")
        if vidx is not None:
            try:
                reread_by_index[int(vidx)] = item
            except (TypeError, ValueError):
                pass
        key = _normalize_product_key(item.get("product_name"))
        if key:
            reread_by_name[key] = item
            reread_by_name_list.setdefault(key, []).append(item)
            rcode = _reread_norm_code(item)
            if rcode:
                reread_by_code_name[(rcode, key)] = item
            rpack = _reread_norm_pack(item)
            if rpack:
                reread_by_name_pack[(key, rpack)] = item

    out: List[Dict[str, Any]] = []
    for item in first_items or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        vidx = extra.get("vision_row_index")
        first_key = _normalize_product_key(item.get("product_name"))
        first_code = _reread_norm_code(item)
        first_pack = _reread_norm_pack(item)
        candidate = None
        matched_by_specific_key = False
        if vidx is not None:
            try:
                candidate = reread_by_index.get(int(vidx))
            except (TypeError, ValueError):
                candidate = None
        # Recovery crops can re-number rows; never replace product A with
        # product B just because vision_row_index collided.
        if candidate is not None and first_key:
            cand_key = _normalize_product_key(candidate.get("product_name"))
            cand_code = _reread_norm_code(candidate)
            if (cand_key and cand_key != first_key) or (
                first_code and cand_code and first_code != cand_code
            ):
                logger.info(
                    "VISION_REREAD_INDEX_NAME_MISMATCH kept=%r candidate=%r "
                    "vision_row_index=%s",
                    item.get("product_name"),
                    candidate.get("product_name"),
                    vidx,
                )
                # Same row index, OCR-mangled name: never full-replace, but
                # still harvest printed non-zero digits onto unread blanks
                # (phone ORIC recovery often flips one letter in the SKU).
                if (
                    prefer_reconciled
                    and _pcs_unit_oric_null_pad_enabled()
                    and not (first_code and cand_code and first_code != cand_code)
                ):
                    cand_flags = (
                        (candidate.get("extra") or {}).get("flags")
                        if isinstance(candidate.get("extra"), dict)
                        else None
                    )
                    if isinstance(cand_flags, list) and "PCS_ORIC_NULL_PAD" in cand_flags:
                        kept = dict(item)
                        keptextra = dict(kept.get("extra") or {})
                        kept["extra"] = keptextra
                        if _fill_zero_fields_from_reread(kept, candidate):
                            # Also pull purchase_value when first is blank.
                            try:
                                pv = (candidate.get("extra") or {}).get(
                                    "purchase_value"
                                )
                                pv_f = float(pv) if pv not in (None, "") else None
                            except (TypeError, ValueError):
                                pv_f = None
                            if pv_f is not None and abs(pv_f) >= 0.001:
                                cur_pv = keptextra.get("purchase_value")
                                if _qty_is_blank_zero(cur_pv):
                                    keptextra["purchase_value"] = pv_f
                                    fs_kept = keptextra.setdefault(
                                        "field_source", {}
                                    )
                                    if isinstance(fs_kept, dict):
                                        fs_kept["purchase_value"] = "printed"
                            logger.info(
                                "VISION_REREAD_INDEX_NAME_MISMATCH_FILL_ZERO "
                                "kept=%r candidate=%r",
                                item.get("product_name"),
                                candidate.get("product_name"),
                            )
                            out.append(kept)
                            continue
                candidate = None
        if candidate is None and first_key:
            # Prefer exact (product_code, name) and (name, packing) before bare
            # name so siblings like 03080 CLARINA ANT 1X30G vs 03046 1X60M match
            # their own crop reread row rather than colliding.
            if first_code:
                cand_cn = reread_by_code_name.get((first_code, first_key))
                if cand_cn is not None:
                    cand_pk = _reread_norm_pack(cand_cn)
                    if not (first_pack and cand_pk and first_pack != cand_pk):
                        candidate = cand_cn
                        matched_by_specific_key = True
            if candidate is None and first_pack:
                cand_np = reread_by_name_pack.get((first_key, first_pack))
                if cand_np is not None:
                    cand_cd = _reread_norm_code(cand_np)
                    if not (first_code and cand_cd and first_code != cand_cd):
                        candidate = cand_np
                        matched_by_specific_key = True
            if candidate is None:
                cand_list = reread_by_name_list.get(first_key) or []
                compat = [
                    c
                    for c in cand_list
                    if not (
                        first_code
                        and _reread_norm_code(c)
                        and first_code != _reread_norm_code(c)
                    )
                    and not (
                        first_pack
                        and _reread_norm_pack(c)
                        and first_pack != _reread_norm_pack(c)
                    )
                ]
                if len(compat) == 1 and (first_code or first_pack):
                    candidate = compat[0]
                    matched_by_specific_key = True
                elif compat:
                    candidate = compat[-1]
                elif not cand_list:
                    candidate = reread_by_name.get(first_key)
            # "TOOTH PASTE" and "TOOTHPASTE" share one key. A single re-read
            # row must not replace every sibling that collapsed to that key.
            if candidate is not None and not matched_by_specific_key:
                siblings = [
                    other
                    for other in (first_items or [])
                    if isinstance(other, dict)
                    and _normalize_product_key(other.get("product_name")) == first_key
                ]
                if len(siblings) > 1:
                    raw_item = re.sub(
                        r"\s+", " ", str(item.get("product_name") or "")
                    ).strip().lower()
                    raw_cand = re.sub(
                        r"\s+", " ", str(candidate.get("product_name") or "")
                    ).strip().lower()
                    this_fp = _vision_physical_qty_fingerprint(item)
                    cand_fp = _vision_physical_qty_fingerprint(candidate)
                    if raw_item != raw_cand and (
                        this_fp is None or cand_fp is None or this_fp != cand_fp
                    ):
                        logger.info(
                            "VISION_REREAD_SAME_KEY_DIFFERENT_ROW kept=%r "
                            "candidate=%r",
                            item.get("product_name"),
                            candidate.get("product_name"),
                        )
                        candidate = None
        if candidate is None:
            out.append(item)
            continue

        status, _info = classify_row(read_row_fields(candidate))
        accept = status in {
            RowStatus.VALID,
            RowStatus.MINOR_DISCREPANCY,
            RowStatus.CLOSING_DERIVED,
        }
        if not accept and prefer_reconciled:
            try:
                cand_ok = bool(reconcile_row(candidate).get("valid"))
                first_ok = bool(reconcile_row(item).get("valid"))
            except Exception:
                cand_ok, first_ok = False, False
            accept = cand_ok and not first_ok
        # Reject recon recovery that copies another product's digit fingerprint
        # (continuation-page hallucination that balances identity wrongly).
        # If the crop reread also re-read ``other`` with a valid different
        # tuple (Pass-1 vertical row-shift onto neighbor), use its updated tuple.
        # An all-zero row (e.g. non-moving SKU) naturally shares ('0',...) with
        # other non-moving SKUs and must not be rejected as a clone.
        if accept and prefer_reconciled:
            cand_fp = _vision_physical_qty_fingerprint(candidate)
            if cand_fp and any(re.search(r"[1-9]", str(x or "")) for x in cand_fp):
                for other in first_items or []:
                    if not isinstance(other, dict) or other is item:
                        continue
                    other_key = _normalize_product_key(other.get("product_name"))
                    if not other_key or other_key == first_key:
                        continue
                    other_fp = _vision_physical_qty_fingerprint(other)
                    other_pack = _reread_norm_pack(other)
                    other_cand = (
                        reread_by_name_pack.get((other_key, other_pack))
                        if other_pack
                        else None
                    ) or reread_by_name.get(other_key)
                    if other_cand is not None and other_cand is not candidate:
                        oc_status, _ = classify_row(read_row_fields(other_cand))
                        oc_ok = oc_status in {
                            RowStatus.VALID,
                            RowStatus.MINOR_DISCREPANCY,
                            RowStatus.CLOSING_DERIVED,
                        }
                        if not oc_ok:
                            try:
                                oc_ok = bool(reconcile_row(other_cand).get("valid"))
                            except Exception:
                                oc_ok = False
                        if oc_ok:
                            oc_fp = _vision_physical_qty_fingerprint(other_cand)
                            if oc_fp:
                                other_fp = oc_fp
                    if other_fp == cand_fp:
                        logger.info(
                            "VISION_REREAD_CLONE_FP_REJECTED kept=%r "
                            "candidate_matches=%r fingerprint=%s",
                            item.get("product_name"),
                            other.get("product_name"),
                            cand_fp[:8],
                        )
                        accept = False
                        break
        # Do not let recon recovery invent Opening/Receipt when the first
        # reading already treated the row as SALE+CLOSING-only.
        fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
        cand_extra = (
            candidate.get("extra") if isinstance(candidate.get("extra"), dict) else {}
        )
        cfs = (
            cand_extra.get("field_source")
            if isinstance(cand_extra.get("field_source"), dict)
            else {}
        )
        _first_has_open_or_pur = (
            fs.get("purchase_qty") == "printed"
            or fs.get("receipts_qty") == "printed"
            or fs.get("opening_value") == "printed"
            or fs.get("purchase_value") == "printed"
        )
        if (
            accept
            and not _first_has_open_or_pur
            and fs.get("opening_qty") == "missing"
            and fs.get("sales_qty") == "printed"
            and (
                cfs.get("opening_qty") == "printed"
                or cfs.get("purchase_qty") == "printed"
                or cfs.get("receipts_qty") == "printed"
            )
        ):
            logger.info(
                "SALE_CLOSING_ONLY reread_rejected invented_opening_or_purchase "
                "product=%s",
                str(item.get("product_name") or "")[:80],
            )
            accept = False
        # ORIC qty|value: first pass blanked OPENING QTY but kept OPENING VALUE —
        # reject a reread that invents opening_qty while dropping opening_value.
        if (
            accept
            and fs.get("opening_qty") == "missing"
            and fs.get("opening_value") == "printed"
            and cfs.get("opening_qty") == "printed"
            and cfs.get("opening_value") != "printed"
            and _vision_headers_look_like_oric_qty_value(item)
        ):
            logger.info(
                "VISION_REREAD_ORIC_QV_KEEP_BLANK_OPENING product=%s",
                str(item.get("product_name") or "")[:80],
            )
            accept = False
        # ORIC qty|value: never replace a printed CLOSING with a reread that
        # dropped it (pack-column shift on recovery crops).
        try:
            _first_cq = abs(float(item.get("closing_qty") or 0))
        except (TypeError, ValueError):
            _first_cq = 0.0
        try:
            _first_cv = abs(float(item.get("closing_value") or 0))
        except (TypeError, ValueError):
            _first_cv = 0.0
        _first_has_close = (
            (fs.get("closing_qty") == "printed" and _first_cq > 0.01)
            or (fs.get("closing_value") == "printed" and _first_cv > 0.01)
        )
        if (
            accept
            and os.getenv(
                "STOCK_VISION_ORIC_QV_KEEP_PRINTED_CLOSING", "true"
            ).strip().lower()
            in {"1", "true", "yes", "on"}
            and _first_has_close
            and cfs.get("closing_qty") != "printed"
            and cfs.get("closing_value") != "printed"
            and _vision_headers_look_like_oric_qty_value(item)
        ):
            logger.info(
                "VISION_REREAD_ORIC_QV_KEEP_CLOSING product=%s "
                "first_cq=%s first_cv=%s",
                str(item.get("product_name") or "")[:60],
                item.get("closing_qty"),
                item.get("closing_value"),
            )
            accept = False
        if accept:
            out.append(candidate)
        else:
            kept = dict(item)
            keptextra = dict(kept.get("extra") or {})
            kept["extra"] = keptextra
            _fill_zero_fields_from_reread(kept, candidate)
            keptextra = dict(kept.get("extra") or {})
            candidates = list(keptextra.get("candidates") or [])
            candidates.append(
                {
                    "source": "vision_reread",
                    "fields": {
                        k: candidate.get(k)
                        for k in (
                            "product_name",
                            "opening_qty",
                            "receipts_qty",
                            "sales_qty",
                            "closing_qty",
                            "sales_value",
                            "closing_value",
                            "opening_value",
                        )
                    },
                    "status": status.value,
                }
            )
            keptextra["candidates"] = candidates
            kept["extra"] = keptextra
            out.append(kept)
    return out


# ---------------------------------------------------------------------------
# Phase 2b-2 fallback meta (thread-local) so early returns still carry budgets
# ---------------------------------------------------------------------------

import threading

_VISION_TABLE_TLS = threading.local()


def stash_vision_table_fallback_meta(meta: Optional[Dict[str, Any]]) -> None:
    payload = dict(meta or {})
    _VISION_TABLE_TLS.meta = payload
    # Lead SKUs kept separately so Op_Stk can prepend after take()/apply clears meta.
    leads = payload.get("lead_products")
    if isinstance(leads, list) and leads:
        _VISION_TABLE_TLS.lead_products = list(leads)


def take_vision_table_lead_products() -> List[Any]:
    leads = getattr(_VISION_TABLE_TLS, "lead_products", None) or []
    _VISION_TABLE_TLS.lead_products = None
    return list(leads) if isinstance(leads, list) else []


def take_vision_table_fallback_meta() -> Dict[str, Any]:
    meta = getattr(_VISION_TABLE_TLS, "meta", None) or {}
    _VISION_TABLE_TLS.meta = None
    return dict(meta) if isinstance(meta, dict) else {}


def apply_vision_table_fallback_meta(result: Dict[str, Any]) -> Dict[str, Any]:
    meta = take_vision_table_fallback_meta()
    if not meta or not isinstance(result, dict):
        return result
    extra = result.setdefault("totals", {}).setdefault("extra", {})
    if not isinstance(extra, dict):
        return result
    prior = 0
    try:
        prior = int(extra.get("gemini_calls") or 0)
    except (TypeError, ValueError):
        prior = 0
    try:
        carried = int(meta.get("gemini_calls") or 0)
    except (TypeError, ValueError):
        carried = 0
    extra["gemini_calls"] = max(prior, carried)
    try:
        budget = int(meta.get("gemini_budget") or 0)
    except (TypeError, ValueError):
        budget = 0
    if budget > 0:
        extra["gemini_budget"] = budget
    return result


# ---------------------------------------------------------------------------
# Phase 2b-2: primary path behind STOCK_VISION_TABLE (default ON)
# ---------------------------------------------------------------------------


def stock_vision_table_enabled() -> bool:
    """STOCK_VISION_TABLE — default ON. Kill switch: false."""
    return os.getenv("STOCK_VISION_TABLE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def stock_vision_table_types() -> set:
    raw = os.getenv("STOCK_VISION_TABLE_TYPES", "image")
    return {part.strip().lower() for part in str(raw).split(",") if part.strip()}


def vision_table_active_for(input_type: Optional[str]) -> bool:
    if not stock_vision_table_enabled():
        return False
    return str(input_type or "").strip().lower() in stock_vision_table_types()


def is_scanned_pdf_bytes(file_bytes: bytes, doc: Any = None) -> bool:
    """Same embedded-char test as _maybe_early_vision_for_image_only_pdf."""
    embedded_chars = 0
    try:
        if doc is not None:
            page_count = int(getattr(doc, "page_count", 0) or 0)
            for page_index in range(page_count):
                embedded_chars += len(
                    re.sub(r"\s+", "", doc[page_index].get_text("text") or "")
                )
        else:
            import fitz

            opened = fitz.open(stream=file_bytes, filetype="pdf")
            try:
                for page in opened:
                    embedded_chars += len(re.sub(r"\s+", "", page.get_text("text") or ""))
            finally:
                opened.close()
    except Exception:
        return False
    return embedded_chars < 40


def _empty_result(filename: str, ext: str) -> Dict[str, Any]:
    return {
        "source_file": filename,
        "source_format": (ext or "").lstrip("."),
        "stockist_name": None,
        "stockist_address": None,
        "company_name": None,
        "period_from": None,
        "period_to": None,
        "report_title": None,
        "line_items": [],
        "totals": {"sales_value": None, "closing_value": None, "extra": {}},
    }


def _column_map_sale_closing_only(column_map: Sequence[Dict[str, Any]]) -> bool:
    """Headers print SALE+CLOSING (optionally RE-ORDER/M.EXP) without Opening/Receipt."""
    canons = {
        str(c.get("canonical") or "")
        for c in (column_map or [])
        if isinstance(c, dict)
    }
    has_sales = "sales_qty" in canons
    has_closing = "closing_qty" in canons
    has_opening = "opening_qty" in canons
    has_purchase = bool(canons & {"purchase_qty", "receipts_qty"})
    return bool(has_sales and has_closing and not has_opening and not has_purchase)


def _peel_pack_from_line_items(items: Optional[Sequence[Dict[str, Any]]]) -> None:
    """Peel trailing pack tokens out of product_name consistently before merge/stamp."""
    try:
        from services.sales_statement_extractor import _main_stock_peel_pack_into_field

        for _prod in items or []:
            if isinstance(_prod, dict):
                _main_stock_peel_pack_into_field(_prod)
    except Exception as exc:
        logger.info(
            "VISION_TABLE PACK_PEEL_FROM_NAME skipped err=%s",
            type(exc).__name__,
        )


def _apply_recovery_model_override(vision_ctx: Dict[str, Any]) -> None:
    """Escalate targeted reread/recovery calls from lite models to Flash."""
    try:
        model_config, _ = _resolve_vision_model_config()
        cur_name = str(model_config.get("name") or "")
        if "lite" in cur_name.lower():
            esc_model = os.getenv(
                "STOCK_VISION_RECOVERY_MODEL", "gemini-2.5-flash"
            ).strip()
            if esc_model:
                vision_ctx["model"] = esc_model
    except Exception:
        pass


def _clear_stray_margin_row_codes(
    items: Optional[Sequence[Dict[str, Any]]],
    column_map: Optional[Sequence[Dict[str, Any]]],
) -> int:
    """Clear 1-2 digit Excel/WPS row-margin numbers misread into Barcode."""
    has_code_col = any(
        isinstance(c, dict) and str(c.get("canonical") or "") == "product_code"
        for c in (column_map or [])
    )
    if not has_code_col or not items:
        return 0
    long_codes = 0
    short_hits: List[Tuple[Dict[str, Any], str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("product_code") or "").strip()
        if not code:
            continue
        if len(code) >= 4:
            long_codes += 1
        elif re.fullmatch(r"\d{1,2}", code):
            short_hits.append((it, code))
    if long_codes < 8 or not (1 <= len(short_hits) <= 3):
        return 0
    cleared = 0
    for it, bad in short_hits:
        it["product_code"] = None
        ex = it.setdefault("extra", {})
        if isinstance(ex, dict):
            fs = ex.setdefault("field_source", {})
            if isinstance(fs, dict):
                fs["product_code"] = "missing"
        cleared += 1
        logger.info(
            "VISION_TABLE CLEAR_MARGIN_ROW_CODE product=%r stray_code=%r",
            it.get("product_name"),
            bad,
        )
    return cleared


def _is_degraded_bottom_clipped_total_row(
    kept_totals: Sequence[Dict[str, Any]],
    products: Sequence[Dict[str, Any]],
    column_map: Optional[Sequence[Dict[str, Any]]],
) -> bool:
    """True when one bottom-edge Total Value row under-reads complete reconciled lines.

    Mobile WPS/Excel screenshots frequently slice the last row horizontally
    through the waist of every digit (``y_center >= 0.88``), producing misread
    amounts strictly below the exact sum of the unclipped visible rows while
    all >=10 product rows carry printed money and balance cleanly.
    """
    if len(kept_totals or []) != 1 or len(products or []) < 10:
        return False
    ftr = kept_totals[0]
    if not isinstance(ftr, dict):
        return False
    fname = str(ftr.get("product_name") or "").strip()
    if not fname or re.search(r"(?i)grand\s+total", fname):
        return False
    if not re.search(r"(?i)total\s+values?\b", fname):
        return False
    ftr_ex = ftr.get("extra") if isinstance(ftr.get("extra"), dict) else {}
    try:
        y_center = float(ftr_ex.get("y_center")) if ftr_ex.get("y_center") is not None else None
    except (TypeError, ValueError):
        y_center = None
    if y_center is None or y_center < 0.88:
        return False
    canons = {
        str(c.get("canonical") or "")
        for c in (column_map or [])
        if isinstance(c, dict)
    }
    if not {"sales_value", "closing_value"}.issubset(canons):
        return False
    from services.stock_reconciliation import reconcile_row

    nz_money = 0
    recon_pass = 0
    recon_fail = 0
    for it in products:
        if not isinstance(it, dict):
            continue
        it_ex = it.get("extra") if isinstance(it.get("extra"), dict) else {}
        fs = it_ex.get("field_source") if isinstance(it_ex.get("field_source"), dict) else {}
        try:
            sv_f = float(it.get("sales_value") or 0.0)
        except (TypeError, ValueError):
            sv_f = 0.0
        try:
            cv_f = float(it.get("closing_value") or 0.0)
        except (TypeError, ValueError):
            cv_f = 0.0
        if (abs(sv_f) >= 0.01 and fs.get("sales_value") == "printed") or (
            abs(cv_f) >= 0.01 and fs.get("closing_value") == "printed"
        ):
            nz_money += 1
        rec = reconcile_row(it)
        if rec.get("status") == "SKIPPED":
            continue
        if rec.get("valid"):
            recon_pass += 1
        else:
            recon_fail += 1
    if nz_money < 3 or recon_fail > 1 or recon_pass < max(10, int(len(products) * 0.9)):
        return False

    def _item_val(it: Dict[str, Any], keys: Tuple[str, ...]) -> float:
        ex = it.get("extra") if isinstance(it.get("extra"), dict) else {}
        for k in keys:
            raw = it.get(k) if k != "purchase_value" else ex.get(k)
            if raw in (None, ""):
                raw = ex.get(k)
            if raw not in (None, ""):
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    pass
        return 0.0

    compared = 0
    under_big = 0
    under_mid = 0
    for keys in (
        ("purchase_value", "receipts_value"),
        ("sales_value",),
        ("closing_value",),
    ):
        ftr_v = None
        for k in keys:
            raw = ftr.get(k) if k != "purchase_value" else ftr_ex.get(k)
            if raw in (None, ""):
                raw = ftr_ex.get(k)
            if raw not in (None, ""):
                try:
                    ftr_v = float(raw)
                    break
                except (TypeError, ValueError):
                    pass
        line_sum = round(sum(_item_val(it, keys) for it in products if isinstance(it, dict)), 2)
        if ftr_v is None or line_sum <= 100.0:
            continue
        compared += 1
        # A genuine cumulative total across missing pages would exceed line_sum.
        if ftr_v > line_sum + 0.05:
            return False
        deficit = round(line_sum - ftr_v, 2)
        if deficit >= 0.51:
            under_big += 1
        elif deficit >= 0.25:
            under_mid += 1
    return compared >= 2 and (under_big >= 1 or under_mid >= 2)


def _stamp_vision_result(
    *,
    filename: str,
    ext: str,
    line_items: List[Dict[str, Any]],
    column_map: List[Dict[str, Any]],
    classified: Dict[str, Any],
    errors: List[str],
    gemini_calls: int,
    gemini_budget: int,
    stockist_name: Any = None,
    stockist_address: Any = None,
    company_name: Any = None,
    statement_period: Any = None,
    totals_rows: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    result = _empty_result(filename, ext)
    products, peeled_totals = _peel_vision_total_named_items(line_items)
    _clear_stray_margin_row_codes(products, column_map)
    # Pack|Sales|Closing|Cl Value screenshots often glue Pack into Product Name
    # (…OR6S / …CHO(10S / …SPRAY100 ML). Peel into packing — never invent.
    _peel_pack_from_line_items(products)
    extra_totals: List[Dict[str, Any]] = list(totals_rows or [])
    _extend_or_merge_vision_totals(extra_totals, peeled_totals)
    _reconcile_near_expiry_non_deduction(products, extra_totals, column_map)
    result["line_items"] = products
    totals_rows = extra_totals
    if stockist_name:
        result["stockist_name"] = stockist_name
    if stockist_address:
        result["stockist_address"] = stockist_address
    if company_name:
        _cn = re.sub(r"\s*\{[^}]*$", "", str(company_name).strip()).strip()
        result["company_name"] = _cn or company_name
    _prefer_customer_name_stockist(result, column_map, products)
    _correct_letterhead_stockist(result)
    period = str(statement_period or "").strip()
    if period:
        # Accept only a clear printed report range — never a guessed single date.
        m = re.search(
            r"(\d{1,2}[./-](?:\d{1,2}|[A-Za-z]{3,9})[./-]\d{2,4}|\d{4}-\d{2}-\d{2})"
            r"\s*(?:up\s*to\s*:?|to\s*:?|-|–|—)\s*"
            r"(\d{1,2}[./-](?:\d{1,2}|[A-Za-z]{3,9})[./-]\d{2,4}|\d{4}-\d{2}-\d{2})",
            period,
            re.I,
        )
        if m:
            try:
                from services.sales_statement_extractor import _normalize_date

                pf = _normalize_date(m.group(1))
                pt = _normalize_date(m.group(2))
            except Exception:
                pf = pt = None
            if pf:
                result["period_from"] = pf
            if pt:
                result["period_to"] = pt
            if pf or pt:
                result["totals"]["extra"]["statement_period_source"] = "vision_header"
            else:
                result["report_title"] = result.get("report_title") or period
        else:
            # "Oct26" / "Month Of Oct26" / "10/2026" is a period label, not the report title.
            m_mon = re.search(
                r"(?:For\s+The\s+Month\s+Of\s*:?\s*)?([A-Za-z]{3,9})\s*'?(\d{2,4})\s*$",
                period,
                re.I,
            )
            m_num_mon = re.fullmatch(
                r"\s*(?:Month\s*:?\s*)?(0?[1-9]|1[0-2])\s*[/\-]\s*(20\d{2})\s*",
                period,
                re.I,
            )
            month_applied = False
            if m_mon or m_num_mon:
                try:
                    import calendar as _cal

                    if m_mon:
                        from services.sales_statement_extractor import _MONTH_MAP

                        mo = _MONTH_MAP.get(m_mon.group(1).lower()[:3]) or _MONTH_MAP.get(
                            m_mon.group(1).lower()
                        )
                        y = int(m_mon.group(2))
                        if y < 100:
                            y += 2000
                    else:
                        mo = int(m_num_mon.group(1))
                        y = int(m_num_mon.group(2))
                    if mo and 2000 <= y <= 2099:
                        last = _cal.monthrange(y, mo)[1]
                        result["period_from"] = f"{y:04d}-{mo:02d}-01"
                        result["period_to"] = f"{y:04d}-{mo:02d}-{last:02d}"
                        result["totals"]["extra"]["statement_period_source"] = (
                            "vision_month_of"
                        )
                        month_applied = True
                except Exception:
                    month_applied = False
            if month_applied:
                if not str(result.get("report_title") or "").strip():
                    result["report_title"] = "STOCK & SALES STATEMENT"
            elif not re.fullmatch(r"[A-Za-z]{3,9}\s*'?\d{2,4}", period):
                # Keep raw text only when it is not a MonYY crumb.
                result["report_title"] = result.get("report_title") or period
    # Op.Stk / LMS1 grids print STOCK & SALES STATEMENT (or ANALYSIS) above the table.
    if not str(result.get("report_title") or "").strip():
        canons = {
            str(c.get("canonical") or "")
            for c in (column_map or [])
            if isinstance(c, dict)
        }
        has_barcode_hdr = any(
            isinstance(c, dict)
            and re.search(r"\bbar\s*code\b", str(c.get("header_text") or ""), re.I)
            for c in (column_map or [])
        )
        if (
            has_barcode_hdr
            and {
                "opening_qty",
                "sales_qty",
                "closing_qty",
                "sales_value",
                "closing_value",
            }.issubset(canons)
            and "opening_value" not in canons
        ):
            result["report_title"] = "Stock And Sales"
        elif {"opening_qty", "sales_qty", "closing_qty"}.issubset(canons) and bool(
            canons & {"purchase_qty", "receipts_qty"}
        ):
            _has_swilerp_hdrs = any(
                isinstance(c, dict)
                and re.search(
                    r"\bdump\b|near\s*exp|op\.?\s*bal",
                    str(c.get("header_text") or ""),
                    re.I,
                )
                for c in (column_map or [])
            ) and any(
                isinstance(c, dict)
                and re.search(r"\bissue\b", str(c.get("header_text") or ""), re.I)
                for c in (column_map or [])
            )
            result["report_title"] = (
                "Sales & Stock Statement"
                if _has_swilerp_hdrs
                else "STOCK & SALES STATEMENT"
            )
    extra = result["totals"]["extra"]
    extra["extraction_method"] = "vision_table"
    extra["vision_table_final"] = True
    extra["column_map"] = column_map
    extra["row_status_counts"] = classified.get("row_status_counts") or {}
    extra["valid_ratio"] = classified.get("valid_ratio")
    extra["vision_table_errors"] = list(errors or [])
    extra["gemini_calls"] = int(gemini_calls)
    extra["gemini_budget"] = int(gemini_budget)
    if _column_map_sale_closing_only(column_map):
        extra["stock_identity_kind"] = "sale_closing_only"
        extra["stock_identity_formula"] = (
            "sales=SALE; closing=CLOSING; no opening or receipt columns"
        )
        logger.info(
            "SALE_CLOSING_ONLY vision_table stamped stock_identity_kind=sale_closing_only "
            "rows=%s",
            len(line_items or []),
        )
    elif _columns_look_like_zl_opening_primary_closing(column_map):
        extra["stock_identity_kind"] = "zl_opening_primary_closing"
        extra["layout"] = "zl_opening_primary_closing"
        extra["stock_identity_formula"] = (
            "opening=Opening_bal_qty; purchase=Primary_qty; closing=Closing_bal_qty; "
            "sales_qty=opening+Primary-closing; "
            "sales_value/closing_value=qty*Secondaryrate"
        )
        logger.info(
            "ZL_OPENING_PRIMARY_CLOSING vision_table stamped "
            "stock_identity_kind=zl_opening_primary_closing rows=%s",
            len(line_items or []),
        )
    elif _column_map_item_pack_free_return(column_map):
        # PRODUCT|PACK|OPENING|PURCHASE|FREE|P.RETURN|…|SALE|…|CLOSING — qty only.
        extra["layout"] = "item_pack_free_return"
        extra["stock_identity_kind"] = "item_pack_free_return"
        extra["stock_identity_formula"] = (
            "closing=opening+purchase-sales; FREE/P.RETURN/S.RETURN blank=0; "
            "no sales_value column"
        )
        extra["no_sales_value"] = True
        extra["qty_only"] = True
        logger.info(
            "VISION_TABLE stamped layout=item_pack_free_return "
            "stock_identity_kind=item_pack_free_return rows=%s",
            len(line_items or []),
        )
    else:
        # Barcode|Name|Pack|Opening|Purchase|Sale|Closing|Pur/Sale/Closing Value
        # — stamp generic open+purchase−sale identity (never SaleRet placeholders).
        canons = {
            str(c.get("canonical") or "")
            for c in (column_map or [])
            if isinstance(c, dict)
        }
        has_open = "opening_qty" in canons
        has_buy = bool(canons & {"purchase_qty", "receipts_qty"})
        has_sale = "sales_qty" in canons
        has_close = "closing_qty" in canons
        _has_active_expiry = any(
            isinstance(it, dict)
            and (
                it.get("expiry_damage_qty") not in (None, "")
                or (
                    isinstance(it.get("extra"), dict)
                    and (
                        it["extra"].get("expiry_damage_qty") not in (None, "")
                        or it["extra"].get("exp_damage") not in (None, "")
                    )
                )
            )
            for it in products
        )
        has_saleret = bool(canons & {"sales_return_qty", "sale_return"}) or (
            bool(canons & {"expiry_damage_qty", "exp_damage"}) and _has_active_expiry
        )
        if has_open and has_buy and has_sale and has_close and not has_saleret:
            extra["stock_identity_kind"] = "opening_receipts_sales_closing"
            extra.setdefault(
                "stock_identity_formula",
                "closing=opening+purchase-sales",
            )
            logger.info(
                "VISION_TABLE stamped stock_identity_kind=opening_receipts_sales_closing "
                "rows=%s reason=open_purchase_sale_closing_headers",
                len(line_items or []),
            )
            _no_line_sales_cols = (
                "closing_value" in canons
                and not (
                    canons
                    & {
                        "sales_value",
                        "opening_value",
                        "purchase_value",
                        "receipts_value",
                        "rate",
                        "free_in_qty",
                    }
                )
            )
            if _no_line_sales_cols and products:
                _any_nz_sv = any(
                    abs(float(it.get("sales_value") or 0.0)) >= 0.01
                    for it in products
                    if isinstance(it, dict)
                )
                if not _any_nz_sv:
                    for it in products:
                        if not isinstance(it, dict):
                            continue
                        it["sales_value"] = None
                        _it_ex = it.setdefault("extra", {})
                        if isinstance(_it_ex, dict):
                            _it_fs = _it_ex.setdefault("field_source", {})
                            if isinstance(_it_fs, dict):
                                _it_fs["sales_value"] = "missing"
                    extra["no_line_sales_value"] = True
                    if any(
                        isinstance(c, dict)
                        and re.search(
                            r"(?i)\bop[_\s.]*stk\b|\brcpts?\b|\bcl[_\s.]*stk\b",
                            str(c.get("header_text") or ""),
                        )
                        for c in (column_map or [])
                    ):
                        extra.setdefault("layout", "op_stk_rcpts_sales_closing")
    clipped_demoted = False
    if totals_rows:
        kept_totals, footer_money = _filter_lstsl_footer_total_rows(list(totals_rows))
        if footer_money:
            extra["lstsl_footer_values"] = dict(footer_money)
            if footer_money.get("sales_value") is not None:
                result["totals"]["sales_value"] = footer_money["sales_value"]
            if footer_money.get("closing_value") is not None:
                result["totals"]["closing_value"] = footer_money["closing_value"]
            for key in ("opening_value", "receipts_value", "last_month_sales_value"):
                if footer_money.get(key) is not None:
                    extra[key] = footer_money[key]
            if footer_money.get("receipts_value") is not None:
                extra["purchase_value"] = footer_money["receipts_value"]
            logger.info(
                "VISION_TABLE LSTSL_FOOTER_MONEY keys=%s",
                sorted(footer_money.keys()),
            )
        if kept_totals:
            # Marg Opening|Purchase|SaleReturn|TotalReceived|Sale|Closing|Order:
            # remap TOTAL QTY / TOTAL VALUE by header columns before promote.
            try:
                n_fix = _repair_marg_dual_footer_column_map(kept_totals)
                if n_fix:
                    extra["marg_dual_footer_remap"] = n_fix
            except Exception as exc:
                logger.info(
                    "VISION_TABLE MARG_FOOTER_REMAP_SKIP err=%s",
                    type(exc).__name__,
                )
            try:
                n_ssa = _repair_ssa_purchase_grid_footers_from_physical(kept_totals)
                if n_ssa:
                    extra["ssa_purchase_footer_physical_remap"] = n_ssa
            except Exception as exc:
                logger.info(
                    "VISION_TABLE SSA_PURCHASE_FOOTER_REMAP_SKIP err=%s",
                    type(exc).__name__,
                )
            _subtotal_fixes = _reconcile_grand_total_from_printed_subtotals(
                kept_totals, products
            )
            if not _subtotal_fixes and kept_totals:
                _last_ex = (
                    kept_totals[-1].get("extra")
                    if isinstance(kept_totals[-1], dict)
                    else None
                )
                if isinstance(_last_ex, dict) and _last_ex.get(
                    "grand_total_subtotal_repaired"
                ):
                    _subtotal_fixes = list(_last_ex["grand_total_subtotal_repaired"])
            if _subtotal_fixes:
                extra["grand_total_subtotal_repaired"] = _subtotal_fixes
            if _is_degraded_bottom_clipped_total_row(
                kept_totals, products, column_map
            ):
                extra["clipped_vision_total_row_ignored"] = list(kept_totals)
                kept_totals = []
                clipped_demoted = True
                logger.info(
                    "VISION_TABLE CLIPPED_FOOTER_IGNORED rows=%s "
                    "reason=bottom_clipped_underreads_reconciled_lines",
                    len(products),
                )
        if kept_totals:
            extra["vision_table_total_rows"] = kept_totals
            for _tr in kept_totals:
                if isinstance(_tr, dict) and isinstance(_tr.get("extra"), dict):
                    if _tr["extra"].get("footer_text") and not extra.get("footer_text"):
                        extra["footer_text"] = _tr["extra"]["footer_text"]
                    if _tr["extra"].get("labeled_kv_footer") and not extra.get("labeled_kv_footer"):
                        extra["labeled_kv_footer"] = True
            # Promote printed TOTAL-row money when top-level totals are still null.
            # Never invent — only copy values already mapped from the TOTAL row.
            promoted = _promote_printed_total_row_money(
                result["totals"], kept_totals
            )
            if promoted:
                extra["printed_total_row_source"] = "vision_table_total_rows"
                logger.info(
                    "VISION_TABLE PRINTED_TOTAL_ROW_MONEY keys=%s",
                    sorted(promoted),
                )
            _has_remapped_money_footer = any(
                isinstance(_tr, dict)
                and isinstance(_tr.get("extra"), dict)
                and _tr["extra"].get("remapped_qty_to_value_footer")
                for _tr in kept_totals
            )
            _any_line_money_printed = any(
                isinstance(it, dict)
                and isinstance(it.get("extra"), dict)
                and isinstance(it["extra"].get("field_source"), dict)
                and any(
                    it["extra"]["field_source"].get(mk) == "printed"
                    and abs(float(it.get(mk) or it["extra"].get(mk) or 0.0)) >= 0.005
                    for mk in (
                        "opening_value",
                        "receipts_value",
                        "purchase_value",
                        "sales_value",
                        "closing_value",
                    )
                )
                for it in products
            )
            if _has_remapped_money_footer and not _any_line_money_printed:
                op_q = _sum_vision_product_fields(products, ("opening_qty",))
                pu_q = _sum_vision_product_fields(
                    products, ("receipts_qty", "purchase_qty")
                )
                sl_q = _sum_vision_product_fields(products, ("sales_qty",))
                cl_q = _sum_vision_product_fields(products, ("closing_qty",))
                if op_q is not None and result["totals"].get("opening_qty") in (None, ""):
                    result["totals"]["opening_qty"] = op_q
                    extra["opening_qty"] = op_q
                if pu_q is not None and result["totals"].get("receipts_qty") in (None, ""):
                    result["totals"]["receipts_qty"] = pu_q
                    result["totals"]["purchase_qty"] = pu_q
                    extra["receipts_qty"] = pu_q
                    extra["purchase_qty"] = pu_q
                if sl_q is not None and result["totals"].get("sales_qty") in (None, ""):
                    result["totals"]["sales_qty"] = sl_q
                    extra["sales_qty"] = sl_q
                if cl_q is not None and result["totals"].get("closing_qty") in (None, ""):
                    result["totals"]["closing_qty"] = cl_q
                    extra["closing_qty"] = cl_q
                extra["total_row_source"] = "line_item_sum"
                extra["total_value_row_source"] = "footer_total_as_value"
                extra["product_rows_qty_only"] = True
                extra["qty_only"] = False
                extra["has_printed_sales_value"] = True
                extra["no_sales_value"] = False
            # Qty-only lines stamp sales_value=0.0 — mirror printed totals for UI.
            try:
                from services.stock_native_resolver import (
                    _mirror_line_value_sums_from_totals,
                )

                _mirror_line_value_sums_from_totals(result)
            except Exception:
                pass
            try:
                extra["printed_total_validation"] = (
                    _validate_final_totals_against_printed(result, kept_totals)
                )
            except Exception as exc:
                extra["printed_total_validation"] = {
                    "compared": False,
                    "reason": f"error:{type(exc).__name__}",
                }
            # Stamp footer-vs-visible-line gap without inventing product values.
            _ptv = extra.get("printed_total_validation")
            if (
                isinstance(_ptv, dict)
                and _ptv.get("compared")
                and _ptv.get("ok") is False
                and isinstance(_ptv.get("discrepancies"), dict)
                and _ptv.get("discrepancies")
            ):
                _line = _ptv.get("line_sums") if isinstance(_ptv.get("line_sums"), dict) else {}
                _printed = (
                    _ptv.get("printed_total")
                    if isinstance(_ptv.get("printed_total"), dict)
                    else {}
                )
                _qty_mis = [
                    k
                    for k in (_ptv.get("discrepancies") or {})
                    if str(k).endswith("_qty")
                ]
                _val_mis = [
                    k
                    for k in (_ptv.get("discrepancies") or {})
                    if str(k).endswith("_value")
                ]
                # Printed TOTAL already transferred onto totals.* → gap is
                # informational (visible zeros / sparse active rows), not a hard
                # TOTAL_MISMATCH that forces Gemini / tanks quality.
                _printed_transferred = bool(_ptv.get("printed_totals_transferred"))
                if _printed_transferred and not _val_mis:
                    extra["footer_vs_visible_line_sums"] = True
                    extra["printed_values_authoritative"] = True
                    extra.pop("TOTAL_MISMATCH", None)
                    extra.pop("total_mismatch", None)
                    extra["total_mismatch_reason"] = "footer_vs_visible_line_sums_kept"
                else:
                    extra["TOTAL_MISMATCH"] = True
                    extra["total_mismatch"] = True
                    extra["total_mismatch_reason"] = "footer_vs_visible_line_sums"
                    flags = list(extra.get("flags") or [])
                    if "TOTAL_MISMATCH" not in flags:
                        flags.append("TOTAL_MISMATCH")
                    extra["flags"] = flags
                extra["footer_qty_validation"] = {
                    "kind": "printed_footer_vs_line_qty_sums",
                    "is_valid": bool(_printed_transferred and not _val_mis)
                    or not bool(_qty_mis),
                    "mismatch_fields": list(_qty_mis),
                    "printed_values_authoritative": True,
                    "row_reconciliation_independent": True,
                    "note": (
                        "Visible product cells sum to line_sums; printed TOTAL "
                        "differs. Product values are not invented from the footer."
                    ),
                    "line_sums": dict(_line),
                    "printed_total": dict(_printed),
                }
                # Keep true product money sums even if UI mirrors footer later.
                if _line:
                    if _line.get("sales_value") is not None:
                        extra["product_line_sales_value_sum"] = _line.get("sales_value")
                    if _line.get("closing_value") is not None:
                        extra["product_line_closing_value_sum"] = _line.get(
                            "closing_value"
                        )
                    if _line.get("opening_value") is not None:
                        extra["product_line_opening_value_sum"] = _line.get(
                            "opening_value"
                        )
                    if _line.get("receipts_value") is not None:
                        extra["product_line_receipts_value_sum"] = _line.get(
                            "receipts_value"
                        )
                extra["visible_line_vs_footer"] = {
                    "line_sums": dict(_line),
                    "printed_total": dict(_printed),
                    "qty_mismatch_fields": list(_qty_mis),
                    "value_mismatch_fields": list(_val_mis),
                    "explanation": (
                        "All visible product rows were extracted. Non-zero printed "
                        "cells match line_items; remaining rows print 0. Printed "
                        "TOTAL exceeds visible line sums — not distributed."
                    ),
                }
                logger.info(
                    "VISION_TABLE FOOTER_VS_VISIBLE_LINES TOTAL_MISMATCH "
                    "qty_fields=%s value_fields=%s line_open=%s printed_open=%s",
                    _qty_mis,
                    _val_mis,
                    (_line or {}).get("opening_qty"),
                    (_printed or {}).get("opening_qty"),
                )
        elif footer_money:
            extra["printed_total_validation"] = {
                "compared": False,
                "reason": "lstsl_footer_only",
            }
    if clipped_demoted:
        op_q = _sum_vision_product_fields(products, ("opening_qty",))
        pu_q = _sum_vision_product_fields(products, ("receipts_qty", "purchase_qty"))
        sl_q = _sum_vision_product_fields(products, ("sales_qty",))
        cl_q = _sum_vision_product_fields(products, ("closing_qty",))
        pv = _sum_vision_product_fields(products, ("purchase_value", "receipts_value"))
        sv = _sum_vision_product_fields(products, ("sales_value",))
        cv = _sum_vision_product_fields(products, ("closing_value",))
        if op_q is not None:
            result["totals"]["opening_qty"] = op_q
            extra["opening_qty"] = op_q
        if pu_q is not None:
            result["totals"]["receipts_qty"] = pu_q
            result["totals"]["purchase_qty"] = pu_q
            extra["receipts_qty"] = pu_q
        if sl_q is not None:
            result["totals"]["sales_qty"] = sl_q
            extra["sales_qty"] = sl_q
        if cl_q is not None:
            result["totals"]["closing_qty"] = cl_q
            extra["closing_qty"] = cl_q
        if pv is not None:
            result["totals"]["purchase_value"] = pv
            result["totals"]["receipts_value"] = pv
            extra["purchase_value"] = pv
            extra["receipts_value"] = pv
            extra["inward_value"] = pv
        if sv is not None:
            result["totals"]["sales_value"] = sv
            extra["sales_value"] = sv
            extra["has_printed_sales_value"] = True
            extra["sales_value_source"] = "line_item_sum"
        if cv is not None:
            result["totals"]["closing_value"] = cv
            extra["closing_value"] = cv
            extra["closing_value_source"] = "line_item_sum"
        extra["total_row_source"] = "line_item_sum_clipped_footer_ignored"
        extra["total_value_row_source"] = "line_item_sum"
    _dump_q = _sum_vision_product_fields(products, ("dump_qty",))
    if _dump_q is not None and result["totals"].get("dump_qty") in (None, ""):
        result["totals"]["dump_qty"] = _dump_q
        extra["dump_qty"] = _dump_q
    _near_q = _sum_vision_product_fields(products, ("near_expiry_qty",))
    if _near_q is not None and result["totals"].get("near_expiry_qty") in (None, ""):
        result["totals"]["near_expiry_qty"] = _near_q
        extra["near_expiry_qty"] = _near_q
    # Barcode|Name|Pack|Opening|Purchase|Sale|Closing|Pur/Sale/Closing Value has no
    # Opening Value column on product rows — do not fail validation on missing opening_value.
    _stamp_canons = {
        str(c.get("canonical") or "")
        for c in (column_map or [])
        if isinstance(c, dict)
    }
    _any_line_opv = any(
        isinstance(it, dict)
        and (
            it.get("opening_value") not in (None, "")
            or (
                isinstance(it.get("extra"), dict)
                and it["extra"].get("opening_value") not in (None, "")
            )
        )
        and isinstance(it.get("extra"), dict)
        and (it["extra"].get("field_source") or {}).get("opening_value") == "printed"
        for it in products
    )
    if (
        "opening_value" not in _stamp_canons
        and "closing_value" in _stamp_canons
        and bool(_stamp_canons & {"sales_value", "purchase_value", "receipts_value"})
        and not _any_line_opv
        and extra.get("opening_value") in (None, "")
        and not extra.get("qty_only")
    ):
        extra["no_opening_value"] = True
    # TOTAL VALUE present → never claim qty_only (blocks sales-value recovery).
    has_total_value = False
    for row in (totals_rows or []):
        if not isinstance(row, dict):
            continue
        if _is_printed_value_total_row_name(row.get("product_name")):
            has_total_value = True
            break
        if row.get("sales_value") not in (None, "") or row.get("closing_value") not in (
            None,
            "",
        ):
            has_total_value = True
            break
    if has_total_value:
        extra["has_printed_sales_value"] = True
        extra.pop("qty_only", None)
        extra.pop("no_sales_value", None)
        extra["total_value_row_source"] = (
            extra.get("total_value_row_source") or "vision_table_total_value"
        )
    validation = extra.get("printed_total_validation")
    footer_mismatch = bool(
        isinstance(validation, dict)
        and validation.get("compared")
        and validation.get("ok") is False
    ) or bool(extra.get("marg_dual_footer_remap") and not (
        result.get("totals", {}).get("sales_value") not in (None, "")
        and result.get("totals", {}).get("sales_qty") not in (None, "")
    ))
    # Also mismatch when Sale Return / Total Received parked in sale/closing.
    try:
        sq = result.get("totals", {}).get("sales_qty")
        sv = result.get("totals", {}).get("sales_value")
        cq = result.get("totals", {}).get("closing_qty")
        recv = extra.get("total_receive_qty")
        sret = None
        for tr in (totals_rows or []):
            if isinstance(tr, dict) and isinstance(tr.get("extra"), dict):
                if tr["extra"].get("sale_return") not in (None, ""):
                    sret = tr["extra"].get("sale_return")
                if tr["extra"].get("sale_return_value") not in (None, ""):
                    sret = tr["extra"].get("sale_return_value")
                if tr["extra"].get("total_receive_qty") not in (None, ""):
                    recv = tr["extra"].get("total_receive_qty")
        if (
            sret is not None
            and sq is not None
            and abs(float(sq) - float(sret)) < 0.01
        ):
            footer_mismatch = True
        if (
            sret is not None
            and sv is not None
            and abs(float(sv) - float(sret)) < 0.01
        ):
            footer_mismatch = True
        if (
            recv is not None
            and cq is not None
            and abs(float(cq) - float(recv)) < 0.01
        ):
            footer_mismatch = True
    except (TypeError, ValueError):
        pass
    cumulative_partial = _footer_is_valid_cumulative_continuation(result)
    if cumulative_partial:
        extra["footer_cumulative_partial_page"] = True
        extra.pop("vision_footer_mismatch", None)
        extra["stock_image_vision_decided"] = True
        logger.info(
            "VISION_TABLE CUMULATIVE_PARTIAL_FOOTER_KEPT sales_qty=%s sales_value=%s closing_qty=%s closing_value=%s",
            result.get("totals", {}).get("sales_qty"),
            result.get("totals", {}).get("sales_value"),
            result.get("totals", {}).get("closing_qty"),
            result.get("totals", {}).get("closing_value"),
        )
    elif footer_mismatch:
        extra["vision_footer_mismatch"] = True
        # Allow post-pipeline recovery / Gemini when footers disagree.
        extra["stock_image_vision_decided"] = False
        logger.info(
            "VISION_TABLE FOOTER_MISMATCH stock_image_vision_decided=false "
            "sales_qty=%s sales_value=%s closing_qty=%s",
            result.get("totals", {}).get("sales_qty"),
            result.get("totals", {}).get("sales_value"),
            result.get("totals", {}).get("closing_qty"),
        )
    else:
        # Skip post-pipeline Gemini gates only when footers look consistent.
        extra["stock_image_vision_decided"] = True
    extra["final_selected_extraction"] = "vision_table"
    return result


def _footer_is_valid_cumulative_continuation(result: Dict[str, Any]) -> bool:
    """True when visible lines all reconcile on a headerless continuation page
    and the printed cumulative footer passes its own identity (>= all line sums).
    """
    if not isinstance(result, dict):
        return False
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    items = result.get("line_items") or []
    if len(items) < 3:
        return False
    ptv = extra.get("printed_total_validation")
    if not isinstance(ptv, dict) or not ptv.get("compared") or ptv.get("ok") is not False:
        return False

    def _f(val: Any) -> Optional[float]:
        try:
            return float(val) if val not in (None, "") else None
        except (TypeError, ValueError):
            return None

    # Every visible product row with printed/present qtys must balance.
    checked = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        oq = _f(it.get("opening_qty")) or 0.0
        rq = _f(it.get("receipts_qty")) or 0.0
        sq = _f(it.get("sales_qty")) or 0.0
        cq = _f(it.get("closing_qty"))
        if cq is None:
            cv_it = _f(it.get("closing_value")) or 0.0
            if (
                abs(oq) <= 0.01
                and abs(rq) <= 0.01
                and abs(sq) <= 0.01
                and abs(cv_it) <= 0.01
            ):
                cq = 0.0
            else:
                return False
        checked += 1
        if abs((oq + rq - sq) - cq) > 0.51:
            return False
    if checked < 3:
        return False

    line_sums = ptv.get("line_sums") if isinstance(ptv.get("line_sums"), dict) else {}
    printed = ptv.get("printed_total") if isinstance(ptv.get("printed_total"), dict) else {}
    fo = _f(printed.get("opening_qty"))
    fr = _f(printed.get("receipts_qty"))
    fs = _f(printed.get("sales_qty"))
    fc = _f(printed.get("closing_qty"))
    if None in (fo, fr, fs, fc):
        return False
    # Printed footer must itself balance: opening + receipts - sales == closing.
    if abs((fo + fr - fs) - fc) > 0.51:
        return False
    lo = _f(line_sums.get("opening_qty")) or 0.0
    lr = _f(line_sums.get("receipts_qty")) or 0.0
    ls = _f(line_sums.get("sales_qty")) or 0.0
    lc = _f(line_sums.get("closing_qty")) or 0.0
    if fo + 0.51 < lo or fr + 0.51 < lr or fs + 0.51 < ls or fc + 0.51 < lc:
        return False
    # Strictly cumulative on opening/sales/closing vs visible rows.
    if not (fo > lo + 0.51 and (fs > ls + 0.51 or fc > lc + 0.51)):
        return False
    for vk in ("opening_value", "receipts_value", "sales_value", "closing_value"):
        fv = _f(printed.get(vk))
        lv = _f(line_sums.get(vk)) or 0.0
        if fv is not None and fv + 0.51 < lv:
            return False
    sv = _f(totals.get("sales_value"))
    cv = _f(totals.get("closing_value"))
    if sv is None or sv <= 1.0 or cv is None or cv <= 1.0:
        return False
    return True


def _pages_for_flagged(
    page_images: List[bytes],
    item_page: List[int],
    flagged_line_indices: List[int],
) -> List[bytes]:
    pages_needed = set()
    for idx in flagged_line_indices:
        if 0 <= idx < len(item_page):
            pages_needed.add(item_page[idx])
    if not pages_needed:
        return list(page_images)
    return [page_images[p] for p in sorted(pages_needed) if 0 <= p < len(page_images)]


def _vision_result_medica_columns_collapsed(result: Dict[str, Any]) -> bool:
    """True when Vision dropped Medica SALE/STOCK and misfiled SALE VAL / STK VAL.

    Printed Medica order is OPSTK|PURCH|SALE|SALE VAL|IN/OT|STOCK|STK VAL.
    Collapsed headers look like OPSTK|PURCH|SALE VAL|IN/OT|STK VAL with no
    closing_qty column — sales/closing go missing and closing is derived.
    """
    extra = (result.get("totals") or {}).get("extra") or {}
    cmap = extra.get("column_map") or []
    headers: List[str] = []
    canons: List[str] = []
    for col in cmap:
        if not isinstance(col, dict):
            continue
        headers.append(str(col.get("header_text") or ""))
        canons.append(str(col.get("canonical") or ""))
    if not headers:
        items = result.get("line_items") or []
        first = items[0] if items and isinstance(items[0], dict) else {}
        headers = list(
            ((first.get("extra") or {}).get("vision_column_headers") or [])
            if isinstance(first, dict)
            else []
        )
    blob = " ".join(headers).upper()
    if "OPSTK" not in blob or "PURCH" not in blob:
        return False
    if "IN/OT" not in blob and "IN / OT" not in blob and "INOT" not in re.sub(
        r"\s+", "", blob
    ):
        return False
    # Vision often glues IN/OT + STOCK into one header and truncates STK VAL →
    # "STK V". That looks like closing_qty is mapped, but cells are IN/OT zeros.
    merged_in_ot_stock = any(
        re.search(r"IN\s*/\s*OT\s+STOCK|INOT\s*STOCK", h, re.I) for h in headers
    )
    has_separate_stock = any(
        re.fullmatch(r"\s*STOCK\s*", h or "", re.I) for h in headers
    )
    sale_val_as_qty = False
    stk_val_ignored = False
    for col in cmap:
        if not isinstance(col, dict):
            continue
        ht = re.sub(r"\s+", " ", str(col.get("header_text") or "").strip().lower())
        canon = str(col.get("canonical") or "")
        if ht in {"sale val", "sale value", "sales value", "sval"} and canon == "sales_qty":
            sale_val_as_qty = True
        if ht in {
            "stk val",
            "stkval",
            "stock value",
            "stk value",
            "stk v",
            "stkv",
        } and canon in {
            "ignore",
            "value_marker",
        }:
            stk_val_ignored = True
    if sale_val_as_qty:
        return True
    if merged_in_ot_stock and not has_separate_stock:
        return True
    has_closing_qty = "closing_qty" in canons
    if has_closing_qty and not stk_val_ignored:
        return False
    # OPSTK+PURCH+IN/OT without a closing_qty column = collapsed Medica grid.
    if stk_val_ignored or re.search(r"\bSTK\s*VA?L?\b", blob, re.I):
        if not has_closing_qty or stk_val_ignored:
            return True
    # Closing derived on most rows while sales money/qty were never printed-read.
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    if len(items) < 3:
        return False
    derived = 0
    sales_money = 0
    opening_nonzero = 0
    closing_nonzero = 0
    for item in items:
        fs = (item.get("extra") or {}).get("field_source") or {}
        if str(fs.get("closing_qty") or "") == "derived":
            derived += 1
        try:
            if abs(float(item.get("sales_value") or 0)) > 0:
                sales_money += 1
        except (TypeError, ValueError):
            pass
        try:
            if abs(float(item.get("opening_qty") or 0)) > 0:
                opening_nonzero += 1
        except (TypeError, ValueError):
            pass
        try:
            if abs(float(item.get("closing_qty") or 0)) > 0 or abs(
                float(item.get("closing_value") or 0)
            ) > 0:
                closing_nonzero += 1
        except (TypeError, ValueError):
            pass
    if derived >= max(3, int(len(items) * 0.5)) and sales_money == 0:
        return True
    # Opening printed but closing left all-zero on Medica OPSTK/PURCH grids.
    if (
        opening_nonzero >= max(3, int(len(items) * 0.2))
        and closing_nonzero == 0
        and sales_money == 0
    ):
        return True
    return False


def _vision_table_quality_fallback_reason(result: Dict[str, Any]) -> Optional[str]:
    """When Vision returns names but almost no printed qtys, hand back to OCR/Gemini.

    Local STOCK_VISION_TABLE=on was keeping valid_ratio=0 / all-zero rows as
    status=ok and skipping the path that works on server (flag off / legacy).
    """
    if os.getenv("STOCK_VISION_TABLE_QUALITY_FALLBACK", "true").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return None
    items = result.get("line_items") or []
    if not items:
        return "empty_line_items"
    # Code|ITEM|PACKING mis-map: product_name is mostly "60 S" / "30 ML".
    pack_name_hits = 0
    named = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        pname = str(it.get("product_name") or "").strip()
        if not pname:
            continue
        named += 1
        if _classify_layout_cell(pname) == "pack":
            pack_name_hits += 1
    if named >= 5 and pack_name_hits >= max(4, int(named * 0.50)):
        logger.info(
            "VISION_TABLE quality_fallback reason=product_names_are_packing "
            "pack_names=%s named=%s",
            pack_name_hits,
            named,
        )
        return "product_names_are_packing"
    if _vision_result_medica_columns_collapsed(result):
        logger.info(
            "VISION_TABLE quality_fallback reason=medica_columns_collapsed rows=%s",
            len(items),
        )
        return "medica_columns_collapsed"
    extra = (result.get("totals") or {}).get("extra") or {}
    # LstSL sheets always print Close; deriving every closing_qty means Vision
    # lost the column (phone chrome / footer Open. Value bleed).
    column_map = extra.get("column_map") or []
    header_blob = " ".join(
        str(c.get("header_text") or "")
        for c in column_map
        if isinstance(c, dict)
    )
    if re.search(r"(?i)\bLstSL\b|\bLMS\b", header_blob) and re.search(
        r"(?i)\bOpen(?:ing)?\b", header_blob
    ):
        has_close = any(
            isinstance(c, dict) and c.get("canonical") == "closing_qty"
            for c in column_map
        )
        if not has_close:
            logger.info(
                "VISION_TABLE quality_fallback reason=lstsl_missing_close rows=%s",
                len(items),
            )
            return "lstsl_missing_close"
        # Close mapped (or repaired from Open.) but cells empty — sideways /
        # chrome-bleed reads leave almost every closing derived/missing.
        product_items = [
            it
            for it in items
            if isinstance(it, dict) and str(it.get("product_name") or "").strip()
        ]
        if len(product_items) >= 3:
            printed_close = 0
            for it in product_items:
                fs = (it.get("extra") or {}).get("field_source") or {}
                if fs.get("closing_qty") == "printed":
                    printed_close += 1
            if printed_close < max(1, len(product_items) // 4):
                logger.info(
                    "VISION_TABLE quality_fallback reason=lstsl_close_unpopulated "
                    "printed_close=%s rows=%s",
                    printed_close,
                    len(product_items),
                )
                return "lstsl_close_unpopulated"
    try:
        valid_ratio = float(extra.get("valid_ratio") or 0.0)
    except (TypeError, ValueError):
        valid_ratio = 0.0
    try:
        min_ratio = float(os.getenv("STOCK_VISION_TABLE_MIN_VALID_RATIO", "0.50") or 0.50)
    except (TypeError, ValueError):
        min_ratio = 0.50
    counts = extra.get("row_status_counts") or {}
    try:
        missing = int(counts.get("MISSING_VALUE") or 0)
    except (TypeError, ValueError):
        missing = 0
    # Closing Stock QTY|VALUE: money was parked in QTY and re-slotted to VALUE,
    # leaving closing_qty missing. That is a partial read — keep Vision table
    # rather than falling through to filename-_ZA_ SSA (hallucinates SKUs).
    parked = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        flags = (item.get("extra") or {}).get("flags") or []
        if "CLOSING_VALUE_PARKED_IN_QTY" in flags:
            parked += 1
    parked_ratio = parked / max(len(items), 1)
    if parked_ratio >= 0.20:
        logger.info(
            "VISION_TABLE quality_fallback skip reason=closing_value_parked_in_qty "
            "parked=%s rows=%s valid_ratio=%s",
            parked,
            len(items),
            valid_ratio,
        )
        return None

    def _keep_oric_qty_value_money() -> bool:
        if not (
            _vision_result_is_oric_qty_value_grid(result)
            and os.getenv(
                "STOCK_VISION_KEEP_ORIC_QTY_VALUE", "true"
            ).strip().lower()
            in {"1", "true", "yes", "on"}
        ):
            return False
        money_hits = _vision_result_oric_qv_money_hits(result)
        if money_hits < 3:
            return False
        logger.info(
            "VISION_TABLE quality_fallback skip "
            "reason=keep_oric_qty_value_money "
            "valid_ratio=%s money_hits=%s rows=%s",
            valid_ratio,
            money_hits,
            len(items),
        )
        return True

    def _keep_sale_sval_money() -> bool:
        """Keep Sale|SVal grids when SVal money was read despite recon gaps."""
        sale_hits = 0
        sval_hits = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                if abs(float(item.get("sales_qty") or 0)) > 0.05:
                    sale_hits += 1
            except (TypeError, ValueError):
                pass
            try:
                if abs(float(item.get("sales_value") or 0)) > 50.0:
                    sval_hits += 1
            except (TypeError, ValueError):
                pass
        if sval_hits < max(5, len(items) // 5) and not (
            sale_hits >= max(5, len(items) // 4) and sval_hits >= 3
        ):
            return False
        logger.info(
            "VISION_TABLE quality_fallback skip "
            "reason=keep_sale_sval_money "
            "valid_ratio=%s sale_hits=%s sval_hits=%s rows=%s",
            valid_ratio,
            sale_hits,
            sval_hits,
            len(items),
        )
        return True

    if missing / max(len(items), 1) >= 0.50:
        # Same ORIC qty|value keep as valid_ratio_low — header-driven zeroes
        # every VALUE column on STOCK & SALES ANALYSIS photos.
        if _keep_oric_qty_value_money():
            return None
        if _keep_sale_sval_money():
            return None
        # Qty-only Op/Pur/Sales/Cl (incl. FREE/P.RETURN dash grids): dashes →
        # MISSING_VALUE inflate the ratio; keep Vision so SALE is not lost to
        # gemini_extraction_fallback.
        if _keep_printed_op_pur_sales_cl(result, counts):
            logger.info(
                "VISION_TABLE quality_fallback skip "
                "reason=keep_printed_op_pur_sales_cl_missing "
                "valid_ratio=%s missing=%s rows=%s",
                valid_ratio,
                missing,
                len(items),
            )
            return None
        return "missing_value_ratio_high"
    nonzero = False
    for item in items:
        for field in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
            try:
                val = item.get(field)
                if val is None or val == "":
                    continue
                if abs(float(val)) > 0:
                    nonzero = True
                    break
            except (TypeError, ValueError):
                continue
        if nonzero:
            break
    if not nonzero:
        return "all_zero_qtys"
    # Identity mismatches with printed qtys stay on the Vision path (recon flags
    # the row). Only treat low valid_ratio as empty/unreadable extraction when
    # almost no movement columns were read.
    if valid_ratio < min_ratio and missing / max(len(items), 1) >= 0.25:
        # Qty-only Opening/Purchased/Sales/Closing sheets often leave Purchased
        # blank and printed closing may not equal Op+Pur-Sales (returns not
        # printed). Keep Vision when those headers resolved — do not hand the
        # page to OPBAL/Medica/generic early Vision.
        if _keep_printed_op_pur_sales_cl(result, counts):
            logger.info(
                "VISION_TABLE quality_fallback skip "
                "reason=keep_printed_op_pur_sales_cl "
                "valid_ratio=%s missing=%s rows=%s",
                valid_ratio,
                missing,
                len(items),
            )
            return None
        # STOCK & SALES ANALYSIS qty|value: pack/dash align recovers many rows;
        # falling through to header-driven zeroes every VALUE column.
        if _keep_oric_qty_value_money():
            return None
        if _keep_sale_sval_money():
            return None
        return "valid_ratio_low"
    return None


def build_headerless_qty_value_table_prompt() -> str:
    """Prompt specialization for cropped headerless Qty+Value screen pages."""
    return build_table_prompt() + (
        "\nHEADERLESS QTY+VALUE SCREEN CONTINUATION RULE: This image shows the continuation "
        "and TOTAL rows of a stock statement whose column headers scrolled off-screen. "
        "There are NO extra spacer columns between data columns! Align columns strictly "
        "left-to-right as exact physical columns with column_count equal to printed columns "
        "(e.g. 11 for [Product Name, Pack, Opening Qty, Opening Value, Receipt Qty, "
        "Receipt Value, Sales Qty, Sales Value, Closing Qty, Closing Value, Extra] — NEVER "
        "append phantom blank columns like column_count = 13 or 15!). "
        "Emit synthetic header_rows matching those physical column names left-to-right: "
        "[[{text:'Product Name',col_index:0},{text:'Pack',col_index:1},"
        "{text:'Opening Qty',col_index:2},{text:'Opening Value',col_index:3},"
        "{text:'Receipt Qty',col_index:4},{text:'Receipt Value',col_index:5},"
        "{text:'Sales Qty',col_index:6},{text:'Sales Value',col_index:7},"
        "{text:'Closing Qty',col_index:8},{text:'Closing Value',col_index:9},"
        "{text:'Extra',col_index:10}]] (omitting Extra if only 10 columns are printed, "
        "or adjusting if a Rate column is printed). CRITICAL: Every printed hyphen '-' is a "
        "real cell value \"-\" inside its quantity column — on zero rows keep ['-', '0.00'] "
        "per pair rather than dropping '-' or shifting '0.00' left! Look strictly horizontally "
        "across each printed text line so you NEVER copy a number from the row above or below "
        "into a different product's row."
    )


def _crop_bright_screen_bezel_region(image_bytes: bytes) -> Optional[bytes]:
    """Crop a bright monitor/phone screen out of a darker bedsheet/bezel photo.

    Returns enhanced JPEG bytes only when a clear bright rectangular frame sits
    inside a darker border; returns None on normal scans and borderless sheets.
    Orientation uses the local EXIF helper (6.0 / 6× upright guard).
    """
    if not image_bytes:
        return None
    try:
        import io
        import numpy as np
        from PIL import Image, ImageEnhance, ImageFilter, ImageOps
    except Exception:
        return None
    try:
        oriented = _exif_orient_image_bytes(image_bytes)
        im = Image.open(io.BytesIO(oriented)).convert("RGB")
        arr = np.array(im)
        h, w = arr.shape[:2]
        if w < 600 or h < 400:
            return None
        gray = (0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).astype(
            np.uint8
        )
        mask = (gray > 135).astype(np.uint8) * 255
        bbox: Optional[Tuple[int, int, int, int, float]] = None
        best_contour = None
        try:
            import cv2

            kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
            opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            cnts, _ = cv2.findContours(opened, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if cnts:
                c = max(cnts, key=cv2.contourArea)
                bx, by, bw, bh = cv2.boundingRect(c)
                bbox = (bx, by, bw, bh, float(cv2.contourArea(c)))
                best_contour = c
        except Exception:
            small = Image.fromarray(mask, mode="L").resize(
                (max(32, w // 8), max(32, h // 8)), Image.Resampling.NEAREST
            )
            opened_im = small.filter(ImageFilter.MinFilter(3)).filter(
                ImageFilter.MaxFilter(3)
            )
            sm = np.array(opened_im) > 127
            ys, xs = np.where(sm)
            if len(xs) > 0:
                sx = w / float(sm.shape[1])
                sy = h / float(sm.shape[0])
                bx = int(xs.min() * sx)
                by = int(ys.min() * sy)
                bw = max(1, int((xs.max() + 1) * sx) - bx)
                bh = max(1, int((ys.max() + 1) * sy) - by)
                c_area = float(np.count_nonzero(sm)) * sx * sy
                bbox = (bx, by, bw, bh, c_area)
        if bbox is None:
            return None
        x, y, bw, bh, contour_area = bbox
        frame_area = float(w * h)
        area_frac = (bw * bh) / frame_area if frame_area > 0 else 1.0
        rect_fill = contour_area / float(bw * bh) if bw > 0 and bh > 0 else 0.0
        if not (0.20 <= area_frac <= 0.78 and rect_fill >= 0.78):
            return None
        if bw < 0.45 * w or bh < 0.25 * h:
            return None
        in_med = float(np.median(gray[y : y + bh : 4, x : x + bw : 4]))
        outside_mask = np.ones((h, w), dtype=bool)
        outside_mask[y : y + bh, x : x + bw] = False
        out_samples = gray[::4, ::4][outside_mask[::4, ::4]]
        if len(out_samples) < 50:
            return None
        out_med = float(np.median(out_samples))
        if in_med < 180.0 or out_med > 125.0 or (in_med - out_med) < 75.0:
            return None
        pad = 12
        x0, y0 = max(0, x - pad), max(0, y - pad)
        x1, y1 = min(w, x + bw + pad), min(h, y + bh + pad)
        crop_arr = arr[y0:y1, x0:x1]
        unwarped = False
        if best_contour is not None:
            try:
                import cv2

                hull = cv2.convexHull(best_contour)
                cmask = np.zeros((h, w), dtype=np.uint8)
                cv2.drawContours(cmask, [hull], -1, 255, -1)
                xs_scan = np.arange(x + int(0.08 * bw), x + int(0.92 * bw), 8)
                top_pts, bot_pts = [], []
                for xs_col in xs_scan:
                    ys_col = np.where(cmask[:, xs_col] > 0)[0]
                    if len(ys_col) > bh * 0.5:
                        top_pts.append((float(xs_col), float(ys_col[0])))
                        bot_pts.append((float(xs_col), float(ys_col[-1])))
                if len(top_pts) >= 8 and len(bot_pts) >= 8:
                    vx_t, vy_t, x0_t, y0_t = cv2.fitLine(
                        np.array(top_pts, dtype=np.float32), cv2.DIST_HUBER, 0, 0.01, 0.01
                    ).ravel()
                    vx_b, vy_b, x0_b, y0_b = cv2.fitLine(
                        np.array(bot_pts, dtype=np.float32), cv2.DIST_HUBER, 0, 0.01, 0.01
                    ).ravel()
                    if abs(vx_t) > 1e-4 and abs(vx_b) > 1e-4:
                        top_deg = abs(float(np.degrees(np.arctan2(vy_t, vx_t))))
                        bot_deg = abs(float(np.degrees(np.arctan2(vy_b, vx_b))))
                        if (
                            top_deg <= 10.0
                            and bot_deg <= 10.0
                            and max(top_deg, bot_deg) >= 0.25
                        ):
                            xL = max(0.0, float(x - pad))
                            xR = min(float(w - 1), float(x + bw + pad))
                            ytL = float(y0_t + (xL - x0_t) * (vy_t / vx_t) - pad)
                            ytR = float(y0_t + (xR - x0_t) * (vy_t / vx_t) - pad)
                            ybL = float(y0_b + (xL - x0_b) * (vy_b / vx_b) + pad)
                            ybR = float(y0_b + (xR - x0_b) * (vy_b / vx_b) + pad)
                            hL, hR = ybL - ytL, ybR - ytR
                            dw = int(round(xR - xL))
                            dh = int(round(max(hL, hR)))
                            if (
                                dw >= 200
                                and dh >= 100
                                and 0.5 * bh <= min(hL, hR)
                                and max(hL, hR) <= 1.5 * bh
                            ):
                                src_q = np.array(
                                    [[xL, ytL], [xR, ytR], [xR, ybR], [xL, ybL]],
                                    dtype=np.float32,
                                )
                                dst_q = np.array(
                                    [[0, 0], [dw, 0], [dw, dh], [0, dh]],
                                    dtype=np.float32,
                                )
                                mat = cv2.getPerspectiveTransform(src_q, dst_q)
                                crop_arr = cv2.warpPerspective(
                                    arr,
                                    mat,
                                    (dw, dh),
                                    flags=cv2.INTER_CUBIC,
                                    borderMode=cv2.BORDER_REPLICATE,
                                )
                                unwarped = True
            except Exception:
                unwarped = False
        crop = Image.fromarray(crop_arr)
        crop = ImageOps.autocontrast(crop, cutoff=1)
        crop = ImageEnhance.Sharpness(crop).enhance(1.5)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=95)
        logger.info(
            "VISION_TABLE BRIGHT_SCREEN_BEZEL_CROP orig=%sx%s box=(%s,%s,%s,%s) unwarped=%s in_med=%.0f out_med=%.0f fill=%.2f",
            w,
            h,
            x0,
            y0,
            x1,
            y1,
            unwarped,
            in_med,
            out_med,
            rect_fill,
        )
        return buf.getvalue()
    except Exception:
        logger.info("VISION_TABLE BRIGHT_SCREEN_BEZEL_CROP status=failed")
        return None


def _apply_vision_table_post_map_passes(
    all_items: List[Dict[str, Any]],
    all_totals: List[Dict[str, Any]],
    column_map: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Apply deterministic post-map column/shift/total passes to mapped rows."""
    cols = list(column_map or [])
    _apply_purchase_sale_stock_left_shift_pass(all_items, cols)
    _apply_closing_money_parked_in_qty_pass(all_items)
    _apply_closing_qty_parked_in_value_pass(all_items)
    _apply_sval_money_from_physical_cells_pass(all_items, columns=cols)
    _apply_issue_value_left_shift_pass(all_items)
    _apply_closing_pair_unswap_pass(all_items)
    _apply_tot_qty_value_header_shift_pass(all_items)
    _apply_negative_qty_unread_pass(all_items)
    _apply_unread_zero_opening_pass(all_items)
    _apply_item_pack_free_opening_in_purchase_pass(all_items, cols)
    _apply_item_pack_free_sale_in_free_pass(all_items, cols)
    _apply_unread_zero_closing_pass(all_items)
    _apply_closing_qty_from_header_pass(all_items, cols)
    _apply_issue_from_header_pass(all_items, cols, allow_value_gap_synth=False)
    for i, item in enumerate(all_items):
        if not isinstance(item, dict):
            continue
        nxt = all_items[i + 1] if i + 1 < len(all_items) else None
        _repair_closing_value_parked_in_sales_value(
            item, nxt if isinstance(nxt, dict) else None
        )
        _repair_pack_rate_opening_receipt_sales_in_free(item)
        _repair_clear_money_duplicate_free_out(item)
    _repair_pack_rate_closing_shifted_to_prev(all_items)
    for item in all_items:
        if isinstance(item, dict):
            _repair_pack_rate_sales_parked_in_receipt(item)
            _repair_pack_rate_spurious_sale_return(item)
    _clear_neighbor_stolen_closing_fields(all_items)
    peeled_items, peeled_totals = _peel_vision_total_named_items(all_items)
    _extend_or_merge_vision_totals(all_totals, peeled_totals)
    return peeled_items


def _should_try_headerless_full_table_recovery(
    *,
    errors: Sequence[str],
    column_map: Sequence[Dict[str, Any]],
    all_totals: Sequence[Dict[str, Any]],
    flagged: Sequence[int],
    money_shift_idxs: Sequence[int],
) -> bool:
    """True when headerless Call 1 collapsed Qty|Value columns and broke rows/totals."""
    err_set = {str(e) for e in (errors or [])}
    if "DATA_HEADER_LAYOUT_REPAIR" not in err_set or "CELL_LAYOUT_QTY_VALUE_REPAIR" not in err_set:
        return False
    col_canons = {
        str(c.get("canonical") or "")
        for c in (column_map or [])
        if isinstance(c, dict)
    } - {"", "ignore"}
    missing_closing = "closing_qty" not in col_canons and len(col_canons) >= 5
    money_in_total_qty = False
    for tot in all_totals or []:
        if not isinstance(tot, dict):
            continue
        for key in ("receipts_qty", "sales_qty", "closing_qty"):
            raw = tot.get(key)
            num = parse_number(raw) if raw not in (None, "") else None
            if (
                num is not None
                and abs(float(num)) >= 100.0
                and abs(float(num) - int(float(num))) > 0.001
            ):
                money_in_total_qty = True
                break
        if money_in_total_qty:
            break
    if not (missing_closing or money_in_total_qty):
        return False
    return bool(flagged or money_shift_idxs or money_in_total_qty)


def _result_has_closing_qty_column(
    column_map: Sequence[Dict[str, Any]],
    items: Sequence[Dict[str, Any]],
) -> bool:
    """True when this read already mapped a closing-qty column.

    The vision-table loop keeps an untrusted cell-layout map off the shared
    column_map variable. A printed closing_qty on a row is the same evidence.
    """
    if any(
        isinstance(col, dict) and col.get("canonical") == "closing_qty"
        for col in (column_map or [])
    ):
        return True
    for item in items or []:
        if not isinstance(item, dict):
            continue
        source = (item.get("extra") or {}).get("field_source")
        if isinstance(source, dict) and source.get("closing_qty") == "printed":
            return True
    return False


def _headerless_second_read_replaces_first(
    *,
    prior_flagged: int,
    prior_valid_ratio: float,
    prior_has_closing_qty: bool,
    new_flagged: int,
    new_valid_ratio: float,
    new_has_closing_qty: bool,
) -> bool:
    """True when the headerless re-read is strictly better, or it restores closing qty.

    A tie on flagged-row count and valid ratio keeps the first read. The re-read
    still replaces that tie when the first map had no closing_qty column and the
    re-read mapped one. A higher flagged count or a lower valid ratio never replaces.
    """
    if new_flagged > prior_flagged or new_valid_ratio < prior_valid_ratio:
        return False
    if new_flagged < prior_flagged or new_valid_ratio > prior_valid_ratio:
        return True
    return (not prior_has_closing_qty) and bool(new_has_closing_qty)


def run_vision_table_path(
    file_bytes: bytes,
    input_type: str,
    ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Primary Vision-table extract. Returns {status, reason, result, ...}.

    status=ok keeps the vision result (even with identity failures).
    status=fallback hands control back to the existing pipeline.
    """
    ctx = dict(ctx or {})
    filename = str(ctx.get("filename") or "upload")
    ext = str(ctx.get("ext") or "")
    request_id = str(ctx.get("request_id") or "-")
    kind = str(input_type or "").strip().lower()

    def _log(msg: str, **fields: Any) -> None:
        parts = " ".join(f"{k}={v}" for k, v in fields.items())
        logger.info("VISION_TABLE request_id=%s %s %s", request_id, msg, parts)

    try:
        from services.stock_row_classifier import (
            bump_gemini_calls,
            classify_result,
            get_gemini_calls,
            veto_decision,
        )

        page_images: List[bytes]
        image_bytes_for_vision: bytes = file_bytes
        if kind == "image":
            # Upright pixels before crop/split/Gemini (Orientation=6 phone JPEGs).
            image_bytes_for_vision = _exif_orient_image_bytes(file_bytes)
            ow, oh = _image_dimensions(file_bytes)
            nw, nh = _image_dimensions(image_bytes_for_vision)
            if (nw, nh) != (ow, oh) and nw > 0 and nh > 0:
                _log(
                    "exif_transpose",
                    from_w=ow,
                    from_h=oh,
                    to_w=nw,
                    to_h=nh,
                )
            cropped = None
            try:
                from services.sales_statement_extractor import (
                    _crop_bright_spreadsheet_region,
                )

                cropped = _crop_bright_spreadsheet_region(image_bytes_for_vision)
            except Exception:
                cropped = None
            base_img = cropped or image_bytes_for_vision
            if cropped:
                _log("table_crop_applied", bytes=len(cropped))
            # Narrow tall Pack|Rate|…|Cl Value strips: 2x before split/Gemini.
            upscaled = _upscale_narrow_stacked_vision_image(base_img)
            if upscaled is not base_img and len(upscaled) != len(base_img):
                uw, uh = _image_dimensions(upscaled)
                _log("narrow_stacked_upscale", to_w=uw, to_h=uh, bytes=len(upscaled))
                base_img = upscaled
                image_bytes_for_vision = upscaled
            phone_up = _upscale_phone_wide_qty_grid_image(base_img)
            if phone_up is not base_img and len(phone_up) != len(base_img):
                uw, uh = _image_dimensions(phone_up)
                _log("phone_wide_qty_upscale", to_w=uw, to_h=uh, bytes=len(phone_up))
                base_img = phone_up
                image_bytes_for_vision = phone_up
            page_images = [base_img]
            gemini_budget = 2
        elif kind == "scanned_pdf":
            from services.gemini_extraction_fallback import _pdf_images

            page_images = _pdf_images(file_bytes, max_pages=500)
            if not page_images:
                _log("status=fallback", reason="INVALID_VISION_JSON")
                return {
                    "status": "fallback",
                    "reason": "INVALID_VISION_JSON",
                    "result": None,
                    "gemini_calls": 0,
                    "gemini_budget": 2,
                }
            pages_per = _pages_per_call()
            n_batches = max(1, (len(page_images) + pages_per - 1) // pages_per)
            gemini_budget = n_batches + 1
        else:
            _log("status=fallback", reason="unsupported_input_type")
            return {
                "status": "fallback",
                "reason": "unsupported_input_type",
                "result": None,
                "gemini_calls": 0,
                "gemini_budget": 2,
            }

        pages_per = _pages_per_call()
        # Tall-image vertical split: default defers for recon-recovery priority.
        # STOCK_VISION_VERTICAL_SPLIT_EAGER=true spends both Gemini slots on
        # overlapping top/bottom halves so dense statements keep product qtys.
        # Narrow-stacked 2x upscale + eager halves is the reliable path for
        # Pack|Rate|Prev|Opening|…|Cl Value OKEN strips (full-frame shifts
        # Prev Sale into Opening and parks Sale Value into Cl Value).
        deferred_vertical_split = False
        eager_vertical_split = False
        original_image_for_reread: Optional[bytes] = (
            image_bytes_for_vision if kind == "image" else None
        )
        if (
            kind == "image"
            and len(page_images) == 1
            and _needs_vertical_split(page_images[0])
        ):
            if _vertical_split_eager_enabled():
                page_images = _vertical_halves(page_images[0])
                pages_per = 1
                gemini_budget = max(int(gemini_budget), len(page_images))
                eager_vertical_split = True
                _log(
                    "vertical_split_eager",
                    halves=len(page_images),
                    height=_image_dimensions(image_bytes_for_vision)[1],
                    min_height=_split_min_height(),
                    gemini_budget=gemini_budget,
                )
            else:
                deferred_vertical_split = True
                _log(
                    "vertical_split_deferred",
                    reason="recon_priority",
                    height=_image_dimensions(image_bytes_for_vision)[1],
                    min_height=_split_min_height(),
                )

        all_items: List[Dict[str, Any]] = []
        all_totals: List[Dict[str, Any]] = []
        item_page: List[int] = []
        column_map: List[Dict[str, Any]] = []
        errors: List[str] = []
        carry = None
        stockist_name = None
        stockist_address = None
        company_name = None
        statement_period = None
        calls = 0
        global_row = 0
        coerce_total: Dict[str, int] = {}
        tables_found_total = 0

        for start in range(0, len(page_images), pages_per):
            batch = page_images[start : start + pages_per]
            _vision_ctx: Dict[str, Any] = {
                "label": "stock_vision_table",
                "request_id": request_id,
            }
            _grid_prompt = str(ctx.get("prompt") or "")
            if _grid_prompt:
                _vision_ctx["prompt"] = _grid_prompt
            _ctx_model = str(ctx.get("model") or "").strip()
            if _ctx_model:
                _vision_ctx["model"] = _ctx_model
            raw = extract_stock_table_vision(batch, _vision_ctx)
            calls += 1
            _log_vision_boundary(
                "raw_vision_response",
                {
                    "batch_start": start,
                    "tables": len(raw.get("tables") or [])
                    if isinstance(raw, dict)
                    else 0,
                    "error": raw.get("error") if isinstance(raw, dict) else None,
                    "sample_rows": [
                        {
                            "row_index": r.get("row_index"),
                            "cells": (r.get("cells") or [])[:14],
                        }
                        for t in (raw.get("tables") or [])[:1]
                        if isinstance(t, dict)
                        for r in (t.get("rows") or [])[:12]
                        if isinstance(r, dict)
                    ],
                    "headers": [
                        [
                            {
                                "col_index": c.get("col_index"),
                                "text": c.get("text"),
                            }
                            for c in (hr if isinstance(hr, list) else [])
                            if isinstance(c, dict)
                        ]
                        for t in (raw.get("tables") or [])[:1]
                        if isinstance(t, dict)
                        for hr in (t.get("header_rows") or [])[:1]
                    ],
                },
                request_id=request_id,
            )
            if raw.get("error"):
                _log(
                    "status=fallback",
                    reason=raw.get("error") or "INVALID_VISION_JSON",
                    gemini_calls=calls,
                    truncated=bool(raw.get("truncated")),
                )
                return {
                    "status": "fallback",
                    "reason": str(raw.get("error") or "INVALID_VISION_JSON"),
                    "result": None,
                    "gemini_calls": calls,
                    "gemini_budget": gemini_budget,
                }
            mapped = map_vision_table(raw, carry_header=carry, request_id=request_id)
            for k, v in (mapped.get("coercions") or {}).items():
                coerce_total[k] = coerce_total.get(k, 0) + int(v or 0)
            tables_found_total += int(mapped.get("tables_found") or 0)
            if any(str(e) == "STRUCTURAL_ERROR" for e in (mapped.get("errors") or [])):
                if not mapped.get("line_items"):
                    # Later vertical-split half failed headers: keep earlier
                    # halves instead of wiping KOFLET-style rows already mapped.
                    if all_items:
                        logger.info(
                            "VISION_TABLE STRUCTURAL_ERROR empty_batch skipped "
                            "kept_rows=%s gemini_calls=%s request_id=%s",
                            len(all_items),
                            calls,
                            request_id,
                        )
                        _adopt_longer_printed_value_total(all_items, raw)
                        errors.append("STRUCTURAL_ERROR")
                        continue
                    _log("status=fallback", reason="STRUCTURAL_ERROR", gemini_calls=calls)
                    return {
                        "status": "fallback",
                        "reason": "STRUCTURAL_ERROR",
                        "result": None,
                        "gemini_calls": calls,
                        "gemini_budget": gemini_budget,
                    }
            hu = mapped.get("header_used")
            if isinstance(hu, dict) and (
                not hu.get("untrusted_carry")
                or hu.get("zl_opening_bal_year_month_repair")
            ):
                if not hu.get("untrusted_carry"):
                    carry = hu
                column_map = list(mapped.get("column_map") or column_map)
            errors.extend(str(e) for e in (mapped.get("errors") or []))
            if mapped.get("stockist_name") and not stockist_name:
                stockist_name = mapped.get("stockist_name")
            if mapped.get("stockist_address") and not stockist_address:
                stockist_address = mapped.get("stockist_address")
            if mapped.get("company_name") and not company_name:
                company_name = mapped.get("company_name")
            if mapped.get("statement_period") and not statement_period:
                statement_period = mapped.get("statement_period")
            for item in mapped.get("line_items") or []:
                extra = item.setdefault("extra", {})
                extra["vision_row_index"] = global_row
                item_page.append(start)
                all_items.append(item)
                global_row += 1
            for tot in mapped.get("totals_rows") or []:
                all_totals.append(tot)

        if not all_items:
            _log("status=fallback", reason="zero_product_rows", gemini_calls=calls)
            return {
                "status": "fallback",
                "reason": "zero_product_rows",
                "result": None,
                "gemini_calls": calls,
                "gemini_budget": gemini_budget,
            }

        if eager_vertical_split:
            all_items, dedupe_errs = dedupe_crop_overlap_rows(all_items)
            errors.extend(str(e) for e in dedupe_errs)
            # Re-stamp sequential vision_row_index after overlap drop.
            for i, item in enumerate(all_items):
                if isinstance(item, dict):
                    item.setdefault("extra", {})["vision_row_index"] = i
            _log("vertical_split_deduped", rows=len(all_items))

        # Apply shared deterministic post-map normalization passes before stamping.
        all_items = _apply_vision_table_post_map_passes(
            all_items, all_totals, column_map or []
        )
        def _restamp_totals_after_reread() -> None:
            nonlocal result
            if not all_totals:
                return
            _restamped_rr = _stamp_vision_result(
                filename=filename,
                ext=ext,
                line_items=result.get("line_items") or [],
                column_map=column_map,
                classified=classify_result(result),
                errors=errors,
                gemini_calls=calls,
                gemini_budget=gemini_budget,
                stockist_name=result.get("stockist_name"),
                stockist_address=result.get("stockist_address"),
                company_name=result.get("company_name"),
                statement_period=statement_period,
                totals_rows=all_totals,
            )
            if result.get("period_from") and not _restamped_rr.get("period_from"):
                _restamped_rr["period_from"] = result.get("period_from")
            if result.get("period_to") and not _restamped_rr.get("period_to"):
                _restamped_rr["period_to"] = result.get("period_to")
            if result.get("report_title") and not _restamped_rr.get("report_title"):
                _restamped_rr["report_title"] = result.get("report_title")
            result["totals"] = _restamped_rr["totals"]
            result = apply_stock_reconciliation(
                result, request_id=request_id, page=1, recovery_attempt=1
            )

        _apply_closing_qty_from_header_pass(all_items, column_map or [])
        _apply_issue_from_header_pass(
            all_items, column_map or [], allow_value_gap_synth=False
        )
        # Re-apply Pack|Rate neighbor fixes after ISSUE_FROM_HEADER so Sale
        # Value cells are not revived into sales_value after Cl Value move.
        for i, item in enumerate(all_items):
            if not isinstance(item, dict):
                continue
            nxt = all_items[i + 1] if i + 1 < len(all_items) else None
            _repair_closing_value_parked_in_sales_value(
                item, nxt if isinstance(nxt, dict) else None
            )
            _repair_pack_rate_opening_receipt_sales_in_free(item)
            _repair_clear_money_duplicate_free_out(item)
        # Closing-up-shift before Sales-in-Receipt (latter needs correct Closing).
        _repair_pack_rate_closing_shifted_to_prev(all_items)
        for item in all_items:
            if isinstance(item, dict):
                _repair_pack_rate_sales_parked_in_receipt(item)
                _repair_pack_rate_spurious_sale_return(item)
        _clear_neighbor_stolen_closing_fields(all_items)
        # After neighbor clears — derive sales/closing_value from final qtys.
        _apply_zl_opening_primary_closing_rate_value_pass(all_items, column_map or [])

        all_items, peeled_totals = _peel_vision_total_named_items(all_items)
        _extend_or_merge_vision_totals(all_totals, peeled_totals)

        # Dense Excel screenshots often truncate mid-list before --Total-->>.
        # Spend a remaining Gemini slot on the bottom band for the printed
        # TOTAL money row ONLY when no product rows already need recon recovery
        # (otherwise defer until after recon recovery if budget remains).
        def _run_footer_total_pass_into(target_totals: List[Dict[str, Any]]) -> bool:
            nonlocal calls
            if not (
                _vision_footer_total_pass_enabled()
                and kind == "image"
                and calls < gemini_budget
                and original_image_for_reread
                and all_items
                and not _vision_totals_have_sales_money(target_totals)
            ):
                return False
            try:
                footer_img = _crop_image_bottom_band(original_image_for_reread)
                header_hint = " | ".join(
                    str(c.get("header_text") or "")
                    for c in (column_map or [])
                    if isinstance(c, dict)
                )[:240]
                footer_raw = extract_stock_table_vision(
                    [footer_img],
                    {
                        "label": "stock_vision_footer_total",
                        "request_id": request_id,
                        "prompt": build_footer_total_prompt(header_hint),
                    },
                )
                calls += 1
                if not footer_raw.get("error"):
                    footer_mapped = map_vision_table(
                        footer_raw,
                        carry_header=carry,
                        request_id=request_id,
                    )
                    recovered: List[Dict[str, Any]] = []
                    for tot in footer_mapped.get("totals_rows") or []:
                        if isinstance(tot, dict):
                            recovered.append(tot)
                    for it in footer_mapped.get("line_items") or []:
                        if not isinstance(it, dict):
                            continue
                        name = str(it.get("product_name") or "")
                        if _is_vision_total_row_name(name):
                            it = dict(it)
                            it["is_total_row"] = True
                            recovered.append(it)
                    if recovered and _vision_totals_have_sales_money(recovered):
                        _extend_or_merge_vision_totals(target_totals, recovered)
                        logger.info(
                            "VISION_TABLE FOOTER_TOTAL_PASS recovered=%s "
                            "sales_value=%s",
                            len(recovered),
                            recovered[-1].get("sales_value"),
                        )
                    else:
                        logger.info(
                            "VISION_TABLE FOOTER_TOTAL_PASS no_money_total "
                            "rows=%s",
                            len(recovered),
                        )
                else:
                    logger.info(
                        "VISION_TABLE FOOTER_TOTAL_PASS error=%s",
                        footer_raw.get("error"),
                    )
                return True
            except Exception:
                logger.exception(
                    "VISION_TABLE FOOTER_TOTAL_PASS failed request_id=%s",
                    request_id,
                )
                return False

        from services.stock_reconciliation import reconcile_row as _pre_reconcile_row

        _has_pre_recon_failures = any(
            isinstance(_it, dict) and not _pre_reconcile_row(_it).get("valid")
            for _it in all_items
        )
        footer_total_pass_used = (
            False
            if _has_pre_recon_failures
            else _run_footer_total_pass_into(all_totals)
        )

        result = _stamp_vision_result(
            filename=filename,
            ext=ext,
            line_items=all_items,
            column_map=column_map,
            classified=classify_result({"line_items": all_items}),
            errors=errors,
            gemini_calls=calls,
            gemini_budget=gemini_budget,
            stockist_name=stockist_name,
            stockist_address=stockist_address,
            company_name=company_name,
            statement_period=statement_period,
            totals_rows=all_totals,
        )
        if footer_total_pass_used:
            result.setdefault("totals", {}).setdefault("extra", {})[
                "vision_footer_total_pass"
            ] = True
        if any(
            isinstance(c, dict)
            and c.get("source") == "zl_opening_bal_year_month_repair"
            for c in (column_map or [])
        ):
            try:
                from services.sales_statement_extractor import (
                    _finalize_zl_opening_bal_sheet,
                )

                # Mrp parked in rate → extra.mrp; Secondaryrate is phys col 4.
                for it in result.get("line_items") or []:
                    if not isinstance(it, dict):
                        continue
                    extra_it = it.setdefault("extra", {})
                    if not isinstance(extra_it, dict):
                        continue
                    phys = extra_it.get("physical_cells")
                    if not isinstance(phys, dict):
                        phys = {}
                    if extra_it.get("mrp") in (None, ""):
                        mrp_tok = phys.get("3")
                        if mrp_tok in (None, "") and it.get("rate") not in (None, ""):
                            mrp_tok = it.get("rate")
                        if mrp_tok not in (None, ""):
                            try:
                                extra_it["mrp"] = float(mrp_tok)
                            except (TypeError, ValueError):
                                pass
                    rate_tok = phys.get("4")
                    if rate_tok not in (None, ""):
                        try:
                            rate_f = float(rate_tok)
                            # Secondaryrate is paisa-shaped; prefer it over Mrp.
                            if abs(rate_f - round(rate_f)) > 0.001 or extra_it.get(
                                "unit_rate"
                            ) in (None, ""):
                                extra_it["unit_rate"] = rate_f
                        except (TypeError, ValueError):
                            pass
                    if not result.get("stockist_name"):
                        cust = str(phys.get("0") or "").strip()
                        if cust and not re.fullmatch(r"\d+", cust):
                            result["stockist_name"] = cust
                result = _finalize_zl_opening_bal_sheet(
                    result,
                    extraction_method="zl_opening_bal_year_month_vision",
                    derive_secondary_sales=True,
                )
                logger.info(
                    "VISION_TABLE ZL_OPENING_BAL_YEAR_MONTH_FINALIZE "
                    "rows=%s request_id=%s",
                    len(result.get("line_items") or []),
                    request_id,
                )
            except Exception:
                logger.exception(
                    "ZL_OPENING_BAL_YEAR_MONTH_FINALIZE failed request_id=%s",
                    request_id,
                )
        bump_gemini_calls(result, 0)
        result["totals"]["extra"]["gemini_calls"] = calls
        result["totals"]["extra"]["gemini_budget"] = gemini_budget
        result["totals"]["extra"]["vision_normalize_coercions"] = coerce_total
        result["totals"]["extra"]["tables_found"] = tables_found_total
        if deferred_vertical_split:
            result["totals"]["extra"]["vertical_split_deferred"] = "recon_priority"
        if eager_vertical_split:
            result["totals"]["extra"]["vertical_split_eager"] = True
        _log_vision_boundary(
            "api_response_payload",
            {
                "note": "pre-reconciliation vision result (DB/API use same line_items keys)",
                "extraction_method": ((result.get("totals") or {}).get("extra") or {}).get(
                    "extraction_method"
                ),
                "line_items": [
                    {
                        "product_name": it.get("product_name"),
                        "lms": (it.get("extra") or {}).get("lms"),
                        "opening_qty": it.get("opening_qty"),
                        "receipts_qty": it.get("receipts_qty"),
                        "sales_qty": it.get("sales_qty"),
                        "closing_qty": it.get("closing_qty"),
                        "closing_value": it.get("closing_value"),
                        "physical_cells": (it.get("extra") or {}).get("physical_cells"),
                    }
                    for it in (result.get("line_items") or [])
                    if "BONN" in str(it.get("product_name") or "").upper()
                    or "ARJUNA" in str(it.get("product_name") or "").upper()
                    or "BRESOL" in str(it.get("product_name") or "").upper()
                ],
            },
            request_id=request_id,
        )
        _log_vision_boundary(
            "db_payload_before_persist",
            {
                "note": "same line_item dicts returned to /extract-sales-statement caller",
                "count": len(result.get("line_items") or []),
            },
            request_id=request_id,
        )

        classified = classify_result(result)
        result["totals"]["extra"]["row_status_counts"] = (
            classified.get("row_status_counts") or {}
        )
        result["totals"]["extra"]["valid_ratio"] = classified.get("valid_ratio")

        # Priority: reconcile BEFORE optional identity reread / secondary Vision.
        from services.stock_reconciliation import (
            apply_stock_reconciliation,
            flagged_row_indices,
            flagged_row_recovery_meta,
        )

        # SSA purchase grids: re-slot physical_cells before recon so TOTAL→sales
        # collapses are fixed and recon recovery does not overwrite good digits
        # with balancing clones.
        try:
            from services.sales_statement_extractor import (
                _repair_ssa_analysis_result_from_physical_cells,
            )

            _repair_ssa_analysis_result_from_physical_cells(result, ocr_text="")
        except Exception:
            logger.exception(
                "SSA_PHYSICAL_REMAP failed pre-recon request_id=%s", request_id
            )

        result = apply_stock_reconciliation(
            result, request_id=request_id, page=1, recovery_attempt=0
        )
        flagged = flagged_row_indices(result)
        zl_ym = any(
            isinstance(c, dict)
            and c.get("source") == "zl_opening_bal_year_month_repair"
            for c in (column_map or [])
        ) or str(
            ((result.get("totals") or {}).get("extra") or {}).get("extraction_method")
            or ""
        ).startswith("zl_opening_bal_year_month")
        money_shift_idxs = _detect_qty_value_column_shift_indices(
            result.get("line_items") or [], column_map
        )
        # Headerless Qty|Value screen photos only. One Gemini call, and only
        # while this file is still under the shared budget (image default 2).
        if (
            calls < gemini_budget
            and calls < 2
            and kind == "image"
            and original_image_for_reread
            and not zl_ym
            and _should_try_headerless_full_table_recovery(
                errors=errors,
                column_map=column_map,
                all_totals=all_totals,
                flagged=flagged,
                money_shift_idxs=money_shift_idxs,
            )
        ):
            _screen_crop = _crop_bright_screen_bezel_region(original_image_for_reread)
            _hdr_rec_img = _screen_crop or original_image_for_reread
            _hdr_ctx: Dict[str, Any] = {
                "label": "stock_vision_headerless_full_table_recovery",
                "prompt": build_headerless_qty_value_table_prompt(),
                "request_id": request_id,
            }
            _apply_recovery_model_override(_hdr_ctx)
            raw_hdr = extract_stock_table_vision([_hdr_rec_img], _hdr_ctx)
            calls += 1
            result["totals"]["extra"]["gemini_calls"] = calls
            if not raw_hdr.get("error"):
                mapped_hdr = map_vision_table(
                    raw_hdr, carry_header=None, request_id=request_id
                )
                _hdr_errs = [str(e) for e in (mapped_hdr.get("errors") or [])]
                _hdr_items = list(mapped_hdr.get("line_items") or [])
                _hdr_totals = list(mapped_hdr.get("totals_rows") or [])
                _hdr_cols = list(mapped_hdr.get("column_map") or [])
                _hdr_canons = {
                    str(c.get("canonical") or "")
                    for c in _hdr_cols
                    if isinstance(c, dict)
                }
                if (
                    "STRUCTURAL_ERROR" not in _hdr_errs
                    and len(_hdr_items) >= max(1, int(0.7 * len(all_items)))
                    and "closing_qty" in _hdr_canons
                ):
                    for idx_r, it_r in enumerate(_hdr_items):
                        if isinstance(it_r, dict):
                            it_r.setdefault("extra", {})["vision_row_index"] = idx_r
                    _hdr_items = _apply_vision_table_post_map_passes(
                        _hdr_items, _hdr_totals, _hdr_cols
                    )
                    _hdr_cls = classify_result({"line_items": _hdr_items})
                    _hdr_stamped = _stamp_vision_result(
                        filename=filename,
                        ext=ext,
                        line_items=_hdr_items,
                        column_map=_hdr_cols,
                        classified=_hdr_cls,
                        errors=_hdr_errs,
                        gemini_calls=calls,
                        gemini_budget=gemini_budget,
                        stockist_name=mapped_hdr.get("stockist_name") or stockist_name,
                        stockist_address=mapped_hdr.get("stockist_address") or stockist_address,
                        company_name=mapped_hdr.get("company_name") or company_name,
                        statement_period=mapped_hdr.get("statement_period") or statement_period,
                        totals_rows=_hdr_totals,
                    )
                    _hdr_reconciled = apply_stock_reconciliation(
                        _hdr_stamped, request_id=request_id, page=1, recovery_attempt=1
                    )
                    _hdr_flagged = flagged_row_indices(_hdr_reconciled)
                    _old_vr = float(
                        ((result.get("totals") or {}).get("extra") or {}).get("valid_ratio")
                        or 0.0
                    )
                    _new_cls = classify_result(_hdr_reconciled)
                    _new_vr = float(_new_cls.get("valid_ratio") or 0.0)
                    _prior_has_closing = _result_has_closing_qty_column(
                        column_map, all_items
                    )
                    if _headerless_second_read_replaces_first(
                        prior_flagged=len(flagged),
                        prior_valid_ratio=_old_vr,
                        prior_has_closing_qty=_prior_has_closing,
                        new_flagged=len(_hdr_flagged),
                        new_valid_ratio=_new_vr,
                        new_has_closing_qty="closing_qty" in _hdr_canons,
                    ):
                        all_items = _hdr_reconciled.get("line_items") or _hdr_items
                        all_totals = _hdr_totals
                        column_map = _hdr_cols
                        errors = _hdr_errs
                        _hdr_reconciled["totals"]["extra"]["row_status_counts"] = (
                            _new_cls.get("row_status_counts") or {}
                        )
                        _hdr_reconciled["totals"]["extra"]["valid_ratio"] = _new_vr
                        _hdr_reconciled["totals"]["extra"][
                            "headerless_full_table_recovery"
                        ] = True
                        if _screen_crop:
                            _hdr_reconciled["totals"]["extra"][
                                "bright_screen_bezel_cropped"
                            ] = True
                        result = _hdr_reconciled
                        flagged = _hdr_flagged
                        money_shift_idxs = _detect_qty_value_column_shift_indices(
                            all_items, column_map
                        )
                        logger.info(
                            "STOCK_VISION_HEADERLESS_FULL_TABLE_RECOVERY accepted=true "
                            "cropped=%s rows=%s flagged=%s valid_ratio=%s calls=%s",
                            bool(_screen_crop),
                            len(all_items),
                            len(flagged),
                            _new_vr,
                            calls,
                        )
        if (
            (flagged or money_shift_idxs)
            and calls < gemini_budget
            and kind in {"image", "scanned_pdf"}
            and not zl_ym
        ):
            logger.info(
                "STOCK_RECONCILIATION_RECOVERY request_id=%s flagged=%s "
                "money_shift=%s gemini_calls=%s budget=%s",
                request_id,
                len(flagged),
                len(money_shift_idxs),
                calls,
                gemini_budget,
            )
            flagged_meta = (
                flagged_row_recovery_meta(result, column_map) if flagged else []
            )
            line_items_now = result.get("line_items") or []
            contamination_idxs = detect_ssa_neighbor_contamination_indices(
                line_items_now
            )
            ssa_like = (
                _headers_look_like_ssa_purchase_qty_grid(column_map)
                or _headers_look_like_ssa_oric_qty_grid(column_map)
                or _headers_look_like_ssa_qty_value_dump(column_map)
            )
            if not ssa_like:
                # Continuation pages often lack headers; detect SSA-like
                # physical grids from line items instead.
                ssa_like = any(
                    isinstance(it, dict)
                    and isinstance(
                        (it.get("extra") or {}).get("physical_cells"), dict
                    )
                    and len((it.get("extra") or {}).get("physical_cells") or {})
                    >= 8
                    for it in line_items_now[:5]
                )
            use_focused = _ssa_focused_reread_enabled() and (
                ssa_like or bool(contamination_idxs) or bool(money_shift_idxs)
            )
            recovery_meta = (
                prioritize_ssa_recovery_meta(
                    flagged_meta,
                    line_items_now,
                    max_rows=8,
                )
                if (use_focused and flagged_meta)
                else list(flagged_meta)
            )
            if use_focused and contamination_idxs:
                _append_recovery_indices_to_meta(
                    recovery_meta, line_items_now, contamination_idxs
                )
            if money_shift_idxs:
                _append_recovery_indices_to_meta(
                    recovery_meta, line_items_now, money_shift_idxs
                )
            if (
                use_focused
                and len(line_items_now) >= 8
                and len(flagged_meta) <= 4
                and len(recovery_meta) < 8
            ):
                # Dense-table vertical row-shift: a failing row's valid tuple
                # often landed on its preceding neighbor (making that neighbor
                # look balanced). Include idx-1 in the same composite crop so
                # merge_reread verifies both rows together without extra calls.
                _adj: List[int] = []
                for _fm in flagged_meta:
                    if not isinstance(_fm, dict):
                        continue
                    _li = _fm.get("list_index")
                    if isinstance(_li, int) and _li > 0:
                        _adj.append(_li - 1)
                if _adj:
                    _max_add = max(0, 8 - len(recovery_meta))
                    _append_recovery_indices_to_meta(
                        recovery_meta, line_items_now, _adj[:_max_add]
                    )
            if recovery_meta:
                _row_ys = [
                    float((it.get("extra") or {}).get("y_center"))
                    for it in line_items_now
                    if isinstance(it, dict)
                    and isinstance(it.get("extra"), dict)
                    and (it.get("extra") or {}).get("y_center") is not None
                ]
                _first_row_y = min(_row_ys) if _row_ys else None
                if _first_row_y is not None:
                    for _rm in recovery_meta:
                        if isinstance(_rm, dict):
                            _rm["first_row_y"] = _first_row_y
                if use_focused:
                    # Crop from the page each prioritized row came from.
                    if kind == "scanned_pdf":
                        reread_images = []
                        by_page: Dict[int, List[Dict[str, Any]]] = {}
                        for entry in recovery_meta:
                            li = int(entry.get("list_index") or -1)
                            page_i = (
                                item_page[li]
                                if 0 <= li < len(item_page)
                                else 0
                            )
                            by_page.setdefault(int(page_i), []).append(entry)
                        for page_i, meta in sorted(by_page.items()):
                            if 0 <= page_i < len(page_images):
                                reread_images.extend(
                                    crop_ssa_focused_recovery_bands(
                                        page_images[page_i], meta
                                    )
                                )
                        if not reread_images:
                            reread_images = _pages_for_flagged(
                                page_images, item_page, flagged
                            )
                    else:
                        base = original_image_for_reread or (
                            page_images[0] if page_images else file_bytes
                        )
                        reread_images = crop_ssa_focused_recovery_bands(
                            base, recovery_meta
                        )
                elif kind == "scanned_pdf":
                    reread_images = _pages_for_flagged(
                        page_images, item_page, flagged
                    )
                else:
                    base = original_image_for_reread or (
                        page_images[0] if page_images else file_bytes
                    )
                    reread_images = crop_row_bands(base, recovery_meta)
                prompt = build_reconciliation_recovery_prompt(recovery_meta)
                _rec_ctx: Dict[str, Any] = {
                    "label": "stock_vision_table_recon_recovery",
                    "prompt": prompt,
                    "request_id": request_id,
                }
                _apply_recovery_model_override(_rec_ctx)
                raw2 = extract_stock_table_vision(
                    reread_images,
                    _rec_ctx,
                )
                calls += 1
                result["totals"]["extra"]["gemini_calls"] = calls
                if use_focused:
                    result["totals"]["extra"]["ssa_focused_reread"] = True
                    result["totals"]["extra"]["ssa_focused_reread_rows"] = [
                        str(e.get("product_name") or "") for e in recovery_meta
                    ]
                if not raw2.get("error"):
                    mapped2 = map_vision_table(
                        raw2, carry_header=carry, request_id=request_id
                    )
                    _peel_pack_from_line_items(mapped2.get("line_items"))
                    # Focused SSA reread: re-slot physical cells before merge so
                    # pack/REPL fixes apply to the fresh Vision digits.
                    if use_focused:
                        try:
                            from services.sales_statement_extractor import (
                                _headers_look_like_oric_qty_value_pairs,
                                _item_looks_like_group_wise_sales_headers,
                                _item_looks_like_oric_qty_value_grid,
                                _repair_ssa_analysis_item_from_physical_cells,
                            )

                            for _it in mapped2.get("line_items") or []:
                                if not isinstance(_it, dict):
                                    continue
                                if _item_looks_like_group_wise_sales_headers(_it):
                                    continue
                                _hdrs_it = (
                                    (_it.get("extra") or {}).get("vision_column_headers")
                                    if isinstance(_it.get("extra"), dict)
                                    else None
                                )
                                if _item_looks_like_oric_qty_value_grid(_it) or (
                                    _headers_look_like_oric_qty_value_pairs(_hdrs_it)
                                ):
                                    continue
                                _repair_ssa_analysis_item_from_physical_cells(_it)
                        except Exception:
                            logger.exception(
                                "SSA_FOCUSED_REREAD_REMAP_FAILED request_id=%s",
                                request_id,
                            )
                    merged = merge_reread(
                        result.get("line_items") or [],
                        mapped2.get("line_items") or [],
                        prefer_reconciled=True,
                    )
                    result["line_items"] = merged
                    all_items = merged
                result = apply_stock_reconciliation(
                    result, request_id=request_id, page=1, recovery_attempt=1
                )
                if use_focused:
                    n_cleared = clear_persistent_ssa_contamination_qty(
                        result.get("line_items") or []
                    )
                    if n_cleared:
                        result["totals"]["extra"][
                            "ssa_contamination_cleared_rows"
                        ] = n_cleared
                        all_items = result.get("line_items") or all_items
                _restamp_totals_after_reread()

        # Optional secondary Vision (identity reread) only if budget remains.
        decision = veto_decision(result, kind)
        if decision.get("veto") and calls < gemini_budget:
            flagged_idxs = [
                int(i)
                for i in (decision.get("flagged_rows") or [])
                if isinstance(i, int) or str(i).isdigit()
            ]
            # Prefer rows still failing reconciliation; fall back to veto list.
            still_bad = flagged_row_indices(result)
            target_idxs = still_bad or flagged_idxs
            flagged_meta = []
            for idx in target_idxs:
                if 0 <= idx < len(all_items):
                    item = all_items[idx]
                    flagged_meta.append(
                        {
                            "row_index": int(
                                ((item.get("extra") or {}).get("vision_row_index") or idx)
                            ),
                            "product_name": item.get("product_name"),
                            "y_center": (item.get("extra") or {}).get("y_center"),
                        }
                    )
            if flagged_meta:
                _row_ys_rr = [
                    float((it.get("extra") or {}).get("y_center"))
                    for it in all_items
                    if isinstance(it, dict)
                    and isinstance(it.get("extra"), dict)
                    and (it.get("extra") or {}).get("y_center") is not None
                ]
                if _row_ys_rr:
                    _fy_rr = min(_row_ys_rr)
                    for _fm in flagged_meta:
                        _fm["first_row_y"] = _fy_rr
                if kind == "scanned_pdf":
                    reread_images = _pages_for_flagged(
                        page_images, item_page, target_idxs
                    )
                else:
                    base = original_image_for_reread or (
                        page_images[0] if page_images else file_bytes
                    )
                    reread_images = crop_row_bands(base, flagged_meta)
                prompt = build_reread_prompt(flagged_meta)
                _rr_ctx: Dict[str, Any] = {
                    "label": "stock_vision_table_reread",
                    "prompt": prompt,
                    "request_id": request_id,
                }
                _apply_recovery_model_override(_rr_ctx)
                raw2 = extract_stock_table_vision(
                    reread_images,
                    _rr_ctx,
                )
                calls += 1
                result["totals"]["extra"]["gemini_calls"] = calls
                if not raw2.get("error"):
                    mapped2 = map_vision_table(
                        raw2, carry_header=carry, request_id=request_id
                    )
                    _peel_pack_from_line_items(mapped2.get("line_items"))
                    merged = merge_reread(
                        result.get("line_items") or [],
                        mapped2.get("line_items") or [],
                    )
                    classified = classify_result({"line_items": merged})
                    result["line_items"] = merged
                    result["totals"]["extra"]["row_status_counts"] = (
                        classified.get("row_status_counts") or {}
                    )
                    result["totals"]["extra"]["valid_ratio"] = classified.get(
                        "valid_ratio"
                    )
                    all_items = merged
                    result = apply_stock_reconciliation(
                        result, request_id=request_id, page=1, recovery_attempt=1
                    )
                    _restamp_totals_after_reread()
        elif decision.get("veto") and calls >= gemini_budget:
            result["totals"]["extra"]["reread_skipped"] = "budget"
        elif deferred_vertical_split and calls >= gemini_budget:
            result["totals"]["extra"]["reread_skipped"] = "budget"

        if (
            _has_pre_recon_failures
            and not footer_total_pass_used
            and calls < gemini_budget
            and not _vision_totals_have_sales_money(all_totals)
        ):
            _late_footer_totals = list(all_totals)
            if _run_footer_total_pass_into(_late_footer_totals):
                result["totals"]["extra"]["gemini_calls"] = calls
                result["totals"]["extra"]["vision_footer_total_pass"] = True
                if _vision_totals_have_sales_money(_late_footer_totals):
                    _restamped = _stamp_vision_result(
                        filename=filename,
                        ext=ext,
                        line_items=result.get("line_items") or [],
                        column_map=column_map,
                        classified=classify_result(result),
                        errors=errors,
                        gemini_calls=calls,
                        gemini_budget=gemini_budget,
                        stockist_name=result.get("stockist_name"),
                        stockist_address=result.get("stockist_address"),
                        company_name=result.get("company_name"),
                        statement_period=statement_period,
                        totals_rows=_late_footer_totals,
                    )
                    result["totals"] = _restamped["totals"]

        # Focused local OCR repair on 4-pair qty|value TOTAL rows before burning a
        # second Gemini call: fixes single dropped/shifted qty cells (e.g.
        # receipts_qty=0/sales_qty=595 when printed is 595 / 92523.15 | 940 / 169607.55)
        # directly against the 4 printed rupee amounts on the same TOTAL line.
        _post_ftr_ex = (
            ((result.get("totals") or {}).get("extra") or {})
            if isinstance(result.get("totals"), dict)
            else {}
        )
        _post_sv = (
            _post_ftr_ex.get("stock_validation")
            if isinstance(_post_ftr_ex.get("stock_validation"), dict)
            else {}
        )
        _ftr_qty_mismatch = bool(
            _post_ftr_ex.get("vision_footer_mismatch")
            or _post_sv.get("footer_vs_line_mismatch")
        ) and not bool(_post_ftr_ex.get("footer_cumulative_partial_page"))
        _post_totals_list = list(_post_ftr_ex.get("vision_table_total_rows") or all_totals or [])
        if (
            _ftr_qty_mismatch
            and _post_totals_list
            and kind == "image"
            and original_image_for_reread
            and all_items
            and int(_post_ftr_ex.get("stock_reconciliation_fail_count") or 0) == 0
        ):
            repaired_tot = _repair_vision_footer_qty_from_ocr(
                original_image_for_reread,
                all_items,
                _post_totals_list[-1],
            )
            if isinstance(repaired_tot, dict):
                new_totals = list(_post_totals_list[:-1]) + [repaired_tot]
                all_totals = new_totals
                _restamped = _stamp_vision_result(
                    filename=filename,
                    ext=ext,
                    line_items=result.get("line_items") or [],
                    column_map=column_map,
                    classified=classify_result(result),
                    errors=errors,
                    gemini_calls=calls,
                    gemini_budget=gemini_budget,
                    stockist_name=result.get("stockist_name"),
                    stockist_address=result.get("stockist_address"),
                    company_name=result.get("company_name"),
                    statement_period=statement_period,
                    totals_rows=new_totals,
                )
                result["totals"] = _restamped["totals"]
                result["totals"]["extra"]["vision_footer_ocr_repair"] = True
                result = apply_stock_reconciliation(
                    result,
                    request_id=request_id,
                    page=1,
                    recovery_attempt=1,
                )
                _post_ftr_ex = (result.get("totals") or {}).get("extra") or {}
                _post_sv = (
                    _post_ftr_ex.get("stock_validation")
                    if isinstance(_post_ftr_ex.get("stock_validation"), dict)
                    else {}
                )
                _ftr_qty_mismatch = bool(
                    _post_ftr_ex.get("vision_footer_mismatch")
                    or _post_sv.get("footer_vs_line_mismatch")
                ) and not bool(_post_ftr_ex.get("footer_cumulative_partial_page"))
                _post_totals_list = list(
                    _post_ftr_ex.get("vision_table_total_rows") or all_totals or []
                )
                logger.info(
                    "VISION_TABLE FOOTER_OCR_REPAIR opening=%s receipts=%s sales=%s closing=%s cumulative=%s",
                    repaired_tot.get("opening_qty"),
                    repaired_tot.get("receipts_qty"),
                    repaired_tot.get("sales_qty"),
                    repaired_tot.get("closing_qty"),
                    bool(_post_ftr_ex.get("footer_cumulative_partial_page")),
                )

        # Focused header+footer reread when a printed TOTAL row already carries
        # values (so footer_total_pass above skipped) yet its qty cells (0 vs 425
        # or free_out-shifted sales) break closing identity or disagree with
        # balanced line sums.
        if (
            _vision_footer_total_pass_enabled()
            and _ftr_qty_mismatch
            and _post_totals_list
            and kind == "image"
            and calls < gemini_budget
            and original_image_for_reread
            and all_items
            and int(_post_ftr_ex.get("stock_reconciliation_fail_count") or 0) == 0
        ):
            try:
                footer_img = _crop_header_plus_footer_band(
                    original_image_for_reread, all_items
                )
                header_hint = " | ".join(
                    str(c.get("header_text") or "")
                    for c in (column_map or [])
                    if isinstance(c, dict)
                )[:240]
                _fq_ctx: Dict[str, Any] = {
                    "label": "stock_vision_footer_qty_reread",
                    "request_id": request_id,
                    "prompt": build_footer_total_prompt(header_hint),
                }
                _apply_recovery_model_override(_fq_ctx)
                footer_raw = extract_stock_table_vision([footer_img], _fq_ctx)
                calls += 1
                result["totals"]["extra"]["gemini_calls"] = calls
                if not footer_raw.get("error"):
                    footer_mapped = map_vision_table(
                        footer_raw,
                        carry_header=carry,
                        request_id=request_id,
                    )
                    cand_totals: List[Dict[str, Any]] = [
                        t
                        for t in (footer_mapped.get("totals_rows") or [])
                        if isinstance(t, dict)
                    ]
                    for it in footer_mapped.get("line_items") or []:
                        if not isinstance(it, dict):
                            continue
                        if (
                            _is_vision_total_row_name(it.get("product_name"))
                            or _looks_like_blank_name_group_wise_total(it, column_map)
                            or not str(it.get("product_name") or "").strip()
                        ):
                            it_c = dict(it)
                            it_c["is_total_row"] = True
                            cand_totals.append(it_c)
                    for ct in cand_totals:
                        _repair_clear_money_duplicate_free_out(ct)
                        _repair_sales_qty_parked_in_free_out(ct)
                        _remap_total_values_money_parked_in_qty(ct)

                    def _score_tot_row(tot_row: Dict[str, Any]) -> Tuple[float, float]:
                        def _tf(v: Any) -> float:
                            try:
                                return float(v) if v not in (None, "") else 0.0
                            except (TypeError, ValueError):
                                return 0.0

                        to = _tf(tot_row.get("opening_qty"))
                        tr = _tf(tot_row.get("receipts_qty"))
                        ts = _tf(tot_row.get("sales_qty"))
                        tc = _tf(tot_row.get("closing_qty"))
                        id_err = abs((to + tr - ts) - tc)
                        line_o = sum(_tf(x.get("opening_qty")) for x in all_items if isinstance(x, dict))
                        line_r = sum(_tf(x.get("receipts_qty")) for x in all_items if isinstance(x, dict))
                        line_s = sum(_tf(x.get("sales_qty")) for x in all_items if isinstance(x, dict))
                        line_c = sum(_tf(x.get("closing_qty")) for x in all_items if isinstance(x, dict))
                        line_gap = abs(to - line_o) + abs(tr - line_r) + abs(ts - line_s) + abs(tc - line_c)
                        return (round(id_err + line_gap, 3), id_err)

                    if cand_totals and _post_totals_list:
                        cur_last = _post_totals_list[-1]
                        best_cand = min(cand_totals, key=_score_tot_row)
                        if (
                            isinstance(cur_last, dict)
                            and _score_tot_row(best_cand) < _score_tot_row(cur_last)
                        ):
                            cur_ex = cur_last.get("extra") if isinstance(cur_last.get("extra"), dict) else {}
                            best_ex = best_cand.setdefault("extra", {})
                            for mk in ("opening_value", "receipts_value", "sales_value", "closing_value"):
                                if best_cand.get(mk) in (None, "") and cur_last.get(mk) not in (None, ""):
                                    best_cand[mk] = cur_last.get(mk)
                                if best_ex.get(mk) in (None, "") and cur_ex.get(mk) not in (None, ""):
                                    best_ex[mk] = cur_ex.get(mk)
                            if best_ex.get("purchase_value") in (None, "") and cur_ex.get("purchase_value") not in (None, ""):
                                best_ex["purchase_value"] = cur_ex.get("purchase_value")
                            new_totals = list(_post_totals_list[:-1]) + [best_cand]
                            all_totals = new_totals
                            _restamped = _stamp_vision_result(
                                filename=filename,
                                ext=ext,
                                line_items=result.get("line_items") or [],
                                column_map=column_map,
                                classified=classify_result(result),
                                errors=errors,
                                gemini_calls=calls,
                                gemini_budget=gemini_budget,
                                stockist_name=result.get("stockist_name"),
                                stockist_address=result.get("stockist_address"),
                                company_name=result.get("company_name"),
                                statement_period=statement_period,
                                totals_rows=new_totals,
                            )
                            result["totals"] = _restamped["totals"]
                            result["totals"]["extra"]["vision_footer_qty_reread"] = True
                            result = apply_stock_reconciliation(
                                result,
                                request_id=request_id,
                                page=1,
                                recovery_attempt=1,
                            )
                            logger.info(
                                "VISION_TABLE FOOTER_QTY_REREAD updated opening=%s receipts=%s sales=%s closing=%s",
                                best_cand.get("opening_qty"),
                                best_cand.get("receipts_qty"),
                                best_cand.get("sales_qty"),
                                best_cand.get("closing_qty"),
                            )
            except Exception:
                logger.exception(
                    "VISION_TABLE FOOTER_QTY_REREAD failed request_id=%s",
                    request_id,
                )

        # After recon/reread merges: money must not remain in closing_qty.
        _post_cols = (
            ((result.get("totals") or {}).get("extra") or {}).get("column_map")
            or []
        )
        if not _post_cols:
            _post_cols = []
            for _it in result.get("line_items") or []:
                _ex = _it.get("extra") if isinstance(_it, dict) else None
                if isinstance(_ex, dict) and _ex.get("column_map"):
                    _post_cols = _ex.get("column_map") or []
                    break
        _apply_purchase_sale_stock_left_shift_pass(
            result.get("line_items") or [], _post_cols
        )
        _apply_closing_money_parked_in_qty_pass(result.get("line_items") or [])
        _apply_closing_qty_parked_in_value_pass(result.get("line_items") or [])
        _apply_sval_money_from_physical_cells_pass(
            result.get("line_items") or [], columns=_post_cols
        )
        _apply_issue_value_left_shift_pass(result.get("line_items") or [])
        _apply_closing_pair_unswap_pass(result.get("line_items") or [])
        _apply_tot_qty_value_header_shift_pass(result.get("line_items") or [])
        _apply_negative_qty_unread_pass(result.get("line_items") or [])
        _apply_unread_zero_opening_pass(result.get("line_items") or [])
        _apply_item_pack_free_opening_in_purchase_pass(
            result.get("line_items") or [], _post_cols
        )
        _apply_item_pack_free_sale_in_free_pass(
            result.get("line_items") or [], _post_cols
        )
        _apply_unread_zero_closing_pass(result.get("line_items") or [])
        _apply_closing_qty_from_header_pass(
            result.get("line_items") or [], _post_cols
        )
        _apply_issue_from_header_pass(
            result.get("line_items") or [], _post_cols
        )
        # OpValue Group Wise: after reread/SSA-adjacent merges, drop sales_value
        # copies from free_out and restore mirrored opening on no-movement rows.
        for _it in result.get("line_items") or []:
            if not isinstance(_it, dict):
                continue
            _repair_clear_money_duplicate_free_out(_it)
            _repair_opvalue_opening_mirrored_in_sales(_it)
            _repair_opening_stk_item_from_physical_cells(_it)
            _repair_opening_stk_no_movement_sales_mirror(_it)
            _repair_pur_free_sale_closing_left_shift(_it)

        products, peeled = _peel_vision_total_named_items(result.get("line_items"))
        result["line_items"] = products
        if peeled:
            extra = result["totals"]["extra"]
            extra["vision_table_total_rows"] = list(
                extra.get("vision_table_total_rows") or []
            ) + peeled
            logger.info(
                "VISION_TABLE TOTAL_ROW_NAME post_merge_peeled=%s",
                len(peeled),
            )

        try:
            from services.sale_and_stock_analysis_grid import (
                apply_sale_and_stock_analysis_grid,
                maybe_retry_sale_and_stock_analysis_grid,
            )

            result = apply_sale_and_stock_analysis_grid(result)
            if kind == "image":
                _grid_image = original_image_for_reread or (
                    page_images[0] if page_images else b""
                )
                result, _grid_extra_calls = maybe_retry_sale_and_stock_analysis_grid(
                    result,
                    _grid_image,
                    request_id=request_id,
                    calls=calls,
                    budget=int(gemini_budget),
                    used_dedicated_prompt=bool(
                        ctx.get("sale_and_stock_analysis_grid")
                    ),
                )
                calls += int(_grid_extra_calls or 0)
                try:
                    from services.sale_and_stock_analysis_grid import (
                        enrich_sale_and_stock_analysis_footer_from_image,
                        enrich_sale_and_stock_analysis_qty_from_image,
                    )

                    result = enrich_sale_and_stock_analysis_footer_from_image(
                        result, _grid_image
                    )
                    result = enrich_sale_and_stock_analysis_qty_from_image(
                        result, _grid_image
                    )
                    # Do not re-reslot from vision_raw_cells after OCR — that
                    # would wipe OCR-cleared openings / recovered Sale* cells.
                except Exception:
                    pass
                # Grid/OCR repairs happen after the first recon pass — refresh
                # identity, financial validation, and row_status so quality
                # cannot claim success on stale pre-grid failures.
                try:
                    from services.stock_reconciliation import (
                        apply_printed_financial_validation,
                        apply_stock_reconciliation,
                    )

                    result = apply_stock_reconciliation(
                        result, request_id=request_id, page=1, recovery_attempt=1
                    )
                    result = apply_printed_financial_validation(result)
                    _tex = ((result.get("totals") or {}).get("extra") or {})
                    _fail_n = int(_tex.get("stock_identity_fail_count") or 0)
                    _fv = _tex.get("financial_validation") or {}
                    _fin_bad = (
                        isinstance(_fv, dict)
                        and _fv.get("is_valid") is False
                        and int(_fv.get("mismatch_count") or 0) > 0
                    ) or (
                        isinstance(_fv, dict)
                        and _fv.get("is_valid") is False
                        and _fv.get("unresolved_reason")
                    )
                    if _fail_n > 0 or _fin_bad:
                        _eq = dict(_tex.get("extraction_quality") or {})
                        _reasons = list(_eq.get("reasons") or [])
                        if _fail_n > 0 and "stock_identity_failure" not in _reasons:
                            _reasons.append("stock_identity_failure")
                        if _fin_bad and "footer_totals_mismatch" not in _reasons:
                            if _fv.get("mismatch_count"):
                                _reasons.append("footer_totals_mismatch")
                        _eq["reasons"] = _reasons
                        _eq["quality"] = "poor"
                        try:
                            _eq["score"] = min(int(_eq.get("score") or 40), 40)
                        except (TypeError, ValueError):
                            _eq["score"] = 40
                        _eq["should_fallback"] = bool(_eq.get("should_fallback"))
                        _tex["extraction_quality"] = _eq
                        # Fail-closed marker for API/progress — not a clean success.
                        _tex["grid_validation_failed"] = True
                except Exception:
                    logger.info(
                        "SALE_AND_STOCK_ANALYSIS_GRID layout=%s "
                        "stage=post_grid_recon_skip request_id=%s",
                        "sale_and_stock_analysis_grid",
                        request_id,
                    )
        except Exception:
            logger.info(
                "SALE_AND_STOCK_ANALYSIS_GRID layout=sale_and_stock_analysis_grid "
                "stage=skip request_id=%s",
                request_id,
            )

        classified = classify_result(result)
        # Recount from line_items so row_status_counts cannot drift from
        # the statuses actually stamped on products (post-grid OCR/recon).
        from collections import Counter

        _status_counter = Counter(
            str((it.get("extra") or {}).get("row_status") or "")
            for it in (result.get("line_items") or [])
            if isinstance(it, dict)
            and str(it.get("product_name") or "").strip()
            and not str(it.get("product_name") or "")
            .strip()
            .upper()
            .startswith(("TOTAL", "GRAND"))
        )
        result["totals"]["extra"]["row_status_counts"] = {
            key: int(_status_counter.get(key) or 0)
            for key in (
                "VALID",
                "MINOR_DISCREPANCY",
                "CLOSING_DERIVED",
                "COLUMN_ASSIGNMENT_SUSPECTED",
                "OCR_VALUE_SUSPECTED",
                "MISSING_VALUE",
                "STRUCTURAL_ERROR",
            )
        }
        result["totals"]["extra"]["valid_ratio"] = classified.get("valid_ratio")
        result["totals"]["extra"]["gemini_calls"] = calls

        quality_fail = _vision_table_quality_fallback_reason(result)
        if quality_fail:
            result["totals"]["extra"]["vision_table_quality_fallback"] = quality_fail
            _log(
                "status=fallback",
                reason=quality_fail,
                rows=len(result.get("line_items") or []),
                valid_ratio=result["totals"]["extra"].get("valid_ratio"),
                recon_fail=result["totals"]["extra"].get(
                    "stock_reconciliation_fail_count"
                ),
                gemini_calls=calls,
            )
            return {
                "status": "fallback",
                "reason": quality_fail,
                "result": result,
                "gemini_calls": calls,
                "gemini_budget": gemini_budget,
                "skipped_gates": [],
            }

        skipped = [
            "early_vision",
            "ocr_probes",
            "apply_direct_stock_image_gemini",
            "maybe_apply_gemini_fallback",
            "sanitize_numeric_overrides",
        ]
        _log(
            "status=ok",
            rows=len(result.get("line_items") or []),
            valid_ratio=result["totals"]["extra"].get("valid_ratio"),
            recon_fail=result["totals"]["extra"].get("stock_reconciliation_fail_count"),
            gemini_calls=calls,
            skipped_gates=",".join(skipped),
        )
        return {
            "status": "ok",
            "reason": "ok",
            "result": result,
            "gemini_calls": calls,
            "gemini_budget": gemini_budget,
            "skipped_gates": skipped,
        }
    except Exception as exc:
        _log("status=fallback", reason="exception", error=type(exc).__name__)
        logger.info(
            "VISION_TABLE request_id=%s exception=%s detail=%s",
            request_id,
            type(exc).__name__,
            str(exc)[:300],
        )
        return {
            "status": "fallback",
            "reason": "exception",
            "result": None,
            "gemini_calls": int(ctx.get("gemini_calls") or 0),
            "gemini_budget": 2,
        }


# ab78706 printed-cell repairs. Derived sales stay off.
def _zl_opening_primary_closing_rate_value_enabled() -> bool:
    """STOCK_VISION_ZL_OPENING_PRIMARY_CLOSING_RATE_VALUE — default ON.

    No sales column on Opening_bal|Primary|Closing grids. Derive:
    sales_qty = opening + Primary − closing (printed movement only);
    sales_value / closing_value = qty × Secondaryrate when rate is printed.
    """
    return False

def _repair_zl_item_primary_holds_closing(item: Dict[str, Any]) -> bool:
    """When Closing is 0 and Primary holds a whole qty ≤ Opening, restore Closing.

    Vision often parks Closing under Primary and leaves Closing as 0 (integer),
    which then inflates derived sales to opening+Primary. Re-slot printed digits
    only — Primary becomes 0.
    """
    if not isinstance(item, dict):
        return False
    extra = item.setdefault("extra", {})
    if str(extra.get("layout") or "") not in {"", "zl_opening_primary_closing"}:
        # Still allow when layout not stamped yet.
        headers = extra.get("vision_column_headers") or []
        blob = " ".join(str(h or "") for h in headers).lower()
        if not (
            "primary" in blob
            and ("opening" in blob or "opening_bal" in blob.replace(" ", ""))
            and ("closing" in blob or "closing_bal" in blob.replace(" ", ""))
        ):
            return False
    fs = extra.setdefault("field_source", {})
    if not isinstance(fs, dict):
        return False
    try:
        oq = float(item.get("opening_qty")) if item.get("opening_qty") not in (None, "") else None
        pq = float(item.get("receipts_qty")) if item.get("receipts_qty") not in (None, "") else None
        if pq is None and item.get("purchase_qty") not in (None, ""):
            pq = float(item.get("purchase_qty"))
        cq = float(item.get("closing_qty")) if item.get("closing_qty") not in (None, "") else None
    except (TypeError, ValueError):
        return False
    if oq is None or pq is None:
        return False
    if pq <= 0.001:
        return False
    if cq is not None and abs(cq) > 0.001:
        return False
    if oq + 0.001 < pq:
        return False
    # Primary should look like a whole closing qty, not money.
    if abs(pq - round(pq)) > 0.001:
        return False
    item["receipts_qty"] = 0.0
    if "purchase_qty" in item:
        item["purchase_qty"] = 0.0
    item["closing_qty"] = float(pq)
    fs["purchase_qty"] = "printed"
    fs["closing_qty"] = "printed"
    logger.info(
        "VISION_TABLE ZL_PRIMARY_HOLDS_CLOSING product=%s opening=%s "
        "primary_was=%s closing_now=%s",
        str(item.get("product_name") or "")[:60],
        oq,
        pq,
        item["closing_qty"],
    )
    return True

def _apply_zl_opening_primary_closing_rate_value_pass(
    items: Sequence[Dict[str, Any]],
    column_map: Sequence[Dict[str, Any]],
) -> None:
    """Derive sales + money from printed Opening/Primary/Closing/rate."""
    if not _zl_opening_primary_closing_rate_value_enabled():
        return
    if not _columns_look_like_zl_opening_primary_closing(column_map):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        extra = item.setdefault("extra", {})
        fs = extra.setdefault("field_source", {})
        if not isinstance(fs, dict):
            continue
        extra["layout"] = "zl_opening_primary_closing"
        if _repair_zl_item_primary_holds_closing(item):
            # Closing was restored — drop stale 0 closing_value so rate×qty runs.
            item["closing_value"] = None
            fs["closing_value"] = "missing"
        rate = extra.get("unit_rate")
        if rate is None:
            rate = extra.get("secondary_rate")
        try:
            rate_f = float(rate) if rate not in (None, "") else None
        except (TypeError, ValueError):
            rate_f = None
        if rate_f is not None and rate_f > 0:
            extra["unit_rate"] = rate_f
            extra["secondary_rate"] = rate_f

        def _f(key: str) -> Optional[float]:
            raw = item.get(key)
            if raw is None and key == "receipts_qty":
                raw = item.get("purchase_qty")
            try:
                return float(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                return None

        oq_f = _f("opening_qty")
        pq_f = _f("receipts_qty")
        if pq_f is None:
            pq_f = _f("purchase_qty")
        cq_f = _f("closing_qty")

        # sales = opening + Primary − closing (Primary=0 when absent).
        # Never invent when opening or closing were not read.
        if oq_f is not None and cq_f is not None:
            primary = 0.0 if pq_f is None else pq_f
            sales_q = round(oq_f + primary - cq_f, 6)
            if sales_q < -0.001:
                item["sales_qty"] = None
                item["sales_value"] = None
                fs["sales_qty"] = "missing"
                fs["sales_value"] = "missing"
            else:
                if sales_q < 0:
                    sales_q = 0.0
                item["sales_qty"] = float(sales_q)
                fs["sales_qty"] = "derived"
                if rate_f is not None and rate_f > 0:
                    item["sales_value"] = round(float(sales_q) * rate_f, 2)
                    fs["sales_value"] = "derived"
                else:
                    item["sales_value"] = None
                    fs["sales_value"] = "missing"
                logger.info(
                    "VISION_TABLE ZL_OPENING_PRIMARY_CLOSING_DERIVED_SALES "
                    "product=%s opening=%s primary=%s closing=%s "
                    "sales_qty=%s sales_value=%s",
                    str(item.get("product_name") or "")[:60],
                    oq_f,
                    primary,
                    cq_f,
                    item.get("sales_qty"),
                    item.get("sales_value"),
                )
        else:
            item["sales_qty"] = None
            item["sales_value"] = None
            fs["sales_qty"] = "missing"
            fs["sales_value"] = "missing"

        if (
            rate_f is not None
            and rate_f > 0
            and cq_f is not None
            and abs(cq_f) > 0.001
            and _closing_value_missing(item)
        ):
            item["closing_value"] = round(cq_f * rate_f, 2)
            fs["closing_value"] = "derived"
            logger.info(
                "VISION_TABLE ZL_OPENING_PRIMARY_CLOSING_RATE_VALUE "
                "product=%s closing_qty=%s rate=%s closing_value=%s",
                str(item.get("product_name") or "")[:60],
                cq_f,
                rate_f,
                item["closing_value"],
            )

def _prefer_customer_name_stockist(
    result: Dict[str, Any],
    column_map: Sequence[Dict[str, Any]],
    products: Sequence[Dict[str, Any]],
) -> bool:
    """Prefer Customer_name cell when Vision stockist_name is OCR garbage.

    Opening_bal|Primary|Closing grids print the agency in Customer_name on
    every row. Use that when the header stockist looks contaminated (SKU codes,
    long digit runs, glued product text).
    """
    if not isinstance(result, dict):
        return False
    if not _columns_look_like_zl_opening_primary_closing(column_map):
        return False
    cust_idx = None
    for col in column_map or []:
        if not isinstance(col, dict):
            continue
        ht = normalize_header(col.get("header_text") or "")
        if "customer" in ht and "code" not in ht and "name" in ht.replace(" ", ""):
            try:
                cust_idx = int(col.get("col_index"))
            except (TypeError, ValueError):
                cust_idx = None
            break
        if ht in {"customer name", "customer_name", "customername"}:
            try:
                cust_idx = int(col.get("col_index"))
            except (TypeError, ValueError):
                cust_idx = None
            break
    if cust_idx is None:
        # Fall back: first ignore column labeled customer, or physical cell 0.
        for col in column_map or []:
            if not isinstance(col, dict):
                continue
            ht = normalize_header(col.get("header_text") or "")
            if "customer" in ht and "code" not in ht:
                try:
                    cust_idx = int(col.get("col_index"))
                except (TypeError, ValueError):
                    cust_idx = None
                break
    if cust_idx is None:
        cust_idx = 0

    candidate = None
    for item in products or []:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        cells = extra.get("vision_raw_cells") or extra.get("physical_cells")
        text = None
        if isinstance(cells, (list, tuple)) and cust_idx < len(cells):
            text = cells[cust_idx]
        elif isinstance(cells, dict):
            text = cells.get(str(cust_idx), cells.get(cust_idx))
        if text is None:
            continue
        name = str(text).strip()
        if not name or len(name) < 4:
            continue
        # Reject material codes / pure digits.
        if re.fullmatch(r"\d{5,}", name):
            continue
        if re.search(r"(?i)\b(?:tablets?|syrup|capsules?|gel|lozenges?)\b", name):
            continue
        candidate = name
        break
    if not candidate:
        return False

    current = str(result.get("stockist_name") or "").strip()
    contaminated = False
    if not current:
        contaminated = True
    elif len(current) > 60:
        contaminated = True
    elif re.search(r"\d{6,}", current):
        contaminated = True
    elif re.search(
        r"(?i)\b(?:tablets?|syrup|capsules?|gel|lozenges?|gasex|ashwagandha)\b",
        current,
    ):
        contaminated = True
    elif candidate.lower() not in current.lower() and current.lower() not in candidate.lower():
        # Header OCR drifted entirely away from the Customer_name cell.
        if re.search(r"\d", current) and not re.search(r"\d", candidate):
            contaminated = True
    if not contaminated:
        return False
    result["stockist_name"] = candidate
    logger.info(
        "VISION_TABLE CUSTOMER_NAME_STOCKIST was=%r now=%r",
        current[:80] if current else None,
        candidate[:80],
    )
    return True
