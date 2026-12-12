"""Native-lane table builders for the shared stock header resolver (Phase 3b).

Pure builders: turn sheet / text / PDF / DOCX sources into header_cells +
row tokens. No I/O beyond structures passed in. No Gemini.
"""

from __future__ import annotations

import logging
import os
import re
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

from services.stock_header_resolver import (
    ALIASES,
    _merge_sl_iss_header_cells,
    decode_pdf_pseudo_digits,
    normalize_header,
    parse_number,
    resolve_columns,
)

_CLOSING_ALIASES = frozenset(
    normalize_header(a) for a in (ALIASES.get("closing") or [])
) | {
    normalize_header(a)
    for a in (
        "cls",
        "cl",
        "bal",
        "balance",
        "closing qty",
        "closing stock",
        "closstock",
        "cl stk",
        "cb",
    )
}


def _is_closing_alias(text: Any) -> bool:
    norm = normalize_header(text)
    if not norm:
        return False
    if norm in _CLOSING_ALIASES:
        return True
    compact = re.sub(r"\s+", "", norm)
    if compact in {"cls", "cl", "bal", "cb", "closing", "closstock", "clstk", "clsqty"}:
        return True
    from services.stock_header_resolver import _pick_group

    group, _conf, _reason = _pick_group(norm)
    return group == "closing"


def _alias_hit(text: Any) -> bool:
    """True when the cell text hits any resolver alias group."""
    key = str(text or "")
    if key in _ALIAS_HIT_CACHE:
        return _ALIAS_HIT_CACHE[key]
    norm = normalize_header(text)
    if not norm:
        _ALIAS_HIT_CACHE[key] = False
        return False
    from services.stock_header_resolver import _pick_group

    group, conf, _reason = _pick_group(norm)
    hit = group is not None and conf > 0
    _ALIAS_HIT_CACHE[key] = hit
    return hit


def _cell_text(cell: Any) -> str:
    if cell is None:
        return ""
    if isinstance(cell, dict):
        return str(cell.get("text") or cell.get("value") or "").strip()
    return str(cell).strip()


def _header_cells_from_row(
    row: Sequence[Any],
    *,
    subheader: Optional[Sequence[Any]] = None,
    use_index: bool = True,
) -> List[Dict[str, Any]]:
    cells: List[Dict[str, Any]] = []
    width = max(len(row), len(subheader or []))
    for idx in range(width):
        text = _cell_text(row[idx] if idx < len(row) else "")
        sub = ""
        if subheader is not None and idx < len(subheader):
            sub = _cell_text(subheader[idx])
        if not text and not sub:
            continue
        # Expand merged-looking blanks already handled by caller; here one cell/col.
        entry: Dict[str, Any] = {
            "text": text or sub,
            "col_index": idx,
            "x_center": float(idx) if use_index else None,
            "subheader_text": sub or None,
        }
        cells.append(entry)
    return cells


def _score_header_cells(header_cells: List[Dict[str, Any]]) -> Tuple[int, bool]:
    hits = 0
    has_closing = False
    for cell in header_cells:
        text = cell.get("text") or ""
        sub = cell.get("subheader_text") or ""
        combined = f"{text} {sub}".strip()
        if _alias_hit(combined) or _alias_hit(text):
            hits += 1
        if _is_closing_alias(combined) or _is_closing_alias(text) or _is_closing_alias(sub):
            has_closing = True
    return hits, has_closing


def from_sheet(
    rows: List[List[Any]],
) -> List[Dict[str, Any]]:
    """Return candidates of {header_cells, data_rows, header_row_index}.

    Header = row (or two-row group) with the most resolver alias hits, at least
    3 hits including a closing alias. Merged header cells: a non-empty cell
    followed by empty cells that belong to the same span is expanded by the
    caller via subheader pairing; here empty trailing cells inherit the prior
    non-empty parent label as text for alias scoring only when the next row
    has Qty/Value children.
    """
    if not rows:
        return []
    best: Optional[Dict[str, Any]] = None
    best_hits = 0
    scan = min(len(rows), 60)
    for ri in range(scan):
        row = rows[ri] if isinstance(rows[ri], list) else []
        candidates = [(row, None, ri)]
        if ri + 1 < scan and isinstance(rows[ri + 1], list):
            # Two-row: parent on ri, Qty/Value on ri+1.
            candidates.append((row, rows[ri + 1], ri))
        for parent, child, header_idx in candidates:
            # Expand merged parent: fill empty parent cells from last non-empty.
            expanded = list(parent)
            last = ""
            for i, cell in enumerate(expanded):
                text = _cell_text(cell)
                if text:
                    last = text
                elif last and child is not None and i < len(child) and _cell_text(child[i]):
                    expanded[i] = last
            header_cells = _header_cells_from_row(expanded, subheader=child)
            hits, has_closing = _score_header_cells(header_cells)
            if hits < 3 or not has_closing:
                continue
            if hits > best_hits:
                data_start = header_idx + (2 if child is not None else 1)
                data_rows = [
                    r for r in rows[data_start:] if isinstance(r, list)
                ]
                best_hits = hits
                best = {
                    "header_cells": header_cells,
                    "data_rows": data_rows,
                    "header_row_index": header_idx,
                    "two_row_header": child is not None,
                }
    return [best] if best else []


def from_fixed_width(
    lines: Sequence[str],
    column_plan: Dict[str, Any],
) -> Dict[str, Any]:
    """Build header_cells / tokens from a fixed-width column plan.

    column_plan values are (start, end) char windows or dicts with start/end.
    """
    header_cells: List[Dict[str, Any]] = []
    windows: List[Tuple[str, int, int]] = []
    for idx, (name, win) in enumerate(column_plan.items()):
        if isinstance(win, dict):
            start = int(win.get("start") or win.get("begin") or 0)
            end = int(win.get("end") or start + 1)
            label = str(win.get("label") or name)
        elif isinstance(win, (list, tuple)) and len(win) >= 2:
            start, end = int(win[0]), int(win[1])
            label = str(name)
        else:
            continue
        center = (start + end) / 2.0
        header_cells.append(
            {
                "text": label,
                "col_index": idx,
                "x_center": center,
                "subheader_text": None,
            }
        )
        windows.append((str(name), start, end))

    data_rows: List[List[Dict[str, Any]]] = []
    for line in lines:
        if not isinstance(line, str):
            continue
        tokens: List[Dict[str, Any]] = []
        for idx, (_name, start, end) in enumerate(windows):
            chunk = line[start:end] if start < len(line) else ""
            text = chunk.strip()
            if not text:
                continue
            tokens.append(
                {
                    "text": text,
                    "col_index": idx,
                    "x": (start + end) / 2.0,
                }
            )
        if tokens:
            data_rows.append(tokens)
    return {"header_cells": header_cells, "data_rows": data_rows}


def from_text_header(lines: Sequence[str]) -> Dict[str, Any]:
    """TXT / legacy-doc text: header by alias hits; x = character centre."""
    best_idx = -1
    best_hits = 0
    best_tokens: List[str] = []
    for i, line in enumerate(lines[:80]):
        if not isinstance(line, str) or not line.strip():
            continue
        # Prefer whitespace-split tokens preserving positions.
        parts = list(re.finditer(r"\S+", line))
        if len(parts) < 3:
            continue
        hits = sum(1 for m in parts if _alias_hit(m.group(0)))
        has_closing = any(_is_closing_alias(m.group(0)) for m in parts)
        if hits >= 3 and has_closing and hits > best_hits:
            best_hits = hits
            best_idx = i
            best_tokens = [m.group(0) for m in parts]

    if best_idx < 0:
        return {"header_cells": [], "data_rows": []}

    header_line = lines[best_idx]
    header_cells: List[Dict[str, Any]] = []
    for idx, m in enumerate(re.finditer(r"\S+", header_line)):
        start, end = m.start(), m.end()
        header_cells.append(
            {
                "text": m.group(0),
                "col_index": idx,
                "x_center": (start + end) / 2.0,
                "subheader_text": None,
            }
        )

    data_rows: List[List[Dict[str, Any]]] = []
    for line in lines[best_idx + 1 :]:
        if not isinstance(line, str) or not line.strip():
            continue
        if re.match(r"^\s*TOTAL\b", line, re.I):
            continue
        tokens: List[Dict[str, Any]] = []
        for idx, m in enumerate(re.finditer(r"\S+", line)):
            start, end = m.start(), m.end()
            tokens.append(
                {
                    "text": m.group(0),
                    "col_index": idx,
                    "x": (start + end) / 2.0,
                }
            )
        if tokens:
            data_rows.append(tokens)
    return {"header_cells": header_cells, "data_rows": data_rows}


_QUALIFIER_WORDS = frozenset(
    {
        "free",
        "stock",
        "rate",
        "amt",
        "amount",
        "qty",
        "value",
        "val",
        "quantity",
        "quant",  # wrapped QUANT(ITY)
        # Second line under Opening/Purchase/Sale/Total/Closing:
        # Stock, Quantity, Return, Receipt, Cost, Value.
        "return",
        "receipt",
        "receive",
        "cost",
        "others",
    }
)


def _is_qualifier_text(text: Any) -> bool:
    tokens = [t for t in normalize_header(text).split() if t]
    return bool(tokens) and all(t in _QUALIFIER_WORDS for t in tokens)


_HEADER_LEXICON = frozenset(
    {
        "product",
        "item",
        "name",
        "particular",
        "particulars",
        "pack",
        "packing",
        "opening",
        "open",
        "receipt",
        "issue",
        "free",
        "i",
        "sales",
        "sale",
        "closing",
        "close",
        "amount",
        "amt",
        "qty",
        "quantity",
        "quant",
        "value",
        "val",
        "stock",
        "stoc",
        "rate",
        "division",
        "div",
        "description",
        "receive",
        "others",
        "month",
        "last",
        "expiry",
        "purchase",
        "unit",
        "replace",
        "total",
        "return",
    }
) | _QUALIFIER_WORDS

# Mid-word wrap fragments from narrow PDF columns (OPENI/NG, RECEIV/E, QUANT/ITY).
_WRAP_FRAGMENTS = frozenset(
    {
        "ng",
        "g",
        "e",
        "i",
        "ity",
        "quant",
        "stoc",
        "openi",
        "openin",
        "receiv",
        "closi",
        "closin",
    }
)
_HEADER_WRAP_COMPLETIONS = frozenset(
    {
        "opening",
        "closing",
        "receive",
        "received",
        "receipt",
        "quantity",
        "stock",
        "value",
        "issue",
        "sales",
        "purchase",
        "description",
        "product",
        "amount",
    }
)
_QTY_CHILD_WORDS = frozenset({"qty", "quantity", "qnty", "quant"})
_VALUE_CHILD_WORDS = frozenset({"value", "val", "amt", "amount"})


def _cell_is_header_lexicon(text: Any) -> bool:
    tokens = [t for t in normalize_header(text).split() if t]
    return bool(tokens) and all(t in _HEADER_LEXICON for t in tokens)


def _should_glue_header_parts(left: str, right: str) -> bool:
    """True when right continues a wrapped word in left (OPENI+NG, QUANT+ITY)."""
    if not left or not right:
        return False
    if not re.fullmatch(r"[A-Za-z]+", right):
        return False
    last = left.split()[-1]
    if not re.fullmatch(r"[A-Za-z]+", last):
        return False
    compact = (last + right).lower()
    if compact in _HEADER_WRAP_COMPLETIONS:
        return True
    if 1 <= len(right) <= 3 and len(last) >= 4:
        return True
    return False


def _glue_header_text(host: str, word: str, *, prepend: bool) -> str:
    host = str(host or "").strip()
    word = str(word or "").strip()
    if not word:
        return host
    if not host:
        return word
    host_parts = host.lower().split()
    if word.lower() in host_parts or word.lower() == host.lower():
        return host
    left, right = (word, host) if prepend else (host, word)
    if _should_glue_header_parts(left, right):
        return (left + right).strip()
    return (left + " " + right).strip()


def _row_is_alpha_header_child(cells: List[Dict[str, Any]]) -> bool:
    """Second header line of stacked labels (RECEIVE / QUANTITY / OTHERS / STOCK)."""
    if not cells or len(cells) < 2:
        return False
    for cell in cells:
        text = str(cell.get("text") or "").strip()
        if not text or len(text) > 16:
            return False
        if parse_number(text) is not None:
            return False
        if not re.search(r"[A-Za-z]", text):
            return False
    return True


def _row_is_header_wrap_continuation(cells: List[Dict[str, Any]]) -> bool:
    """Continuation of a mid-word wrapped header (NG / STOCK / QUANT / ITY)."""
    if not cells:
        return False
    wrap_hits = 0
    for cell in cells:
        text = normalize_header(cell.get("text"))
        parts = [p for p in text.split() if p]
        if not parts:
            return False
        for part in parts:
            if part in _WRAP_FRAGMENTS:
                wrap_hits += 1
            elif part in _HEADER_LEXICON or part in _QUALIFIER_WORDS:
                continue
            else:
                return False
    return wrap_hits >= 1


_QTY_VALUE_CHILD_EXTRAS = frozenset({"dump", "scrap", "free"})


def _qty_value_child_conflict(prev_text: Any, text: Any) -> bool:
    prev = normalize_header(prev_text)
    nxt = normalize_header(text)
    if (prev in _QTY_CHILD_WORDS and nxt in _VALUE_CHILD_WORDS) or (
        prev in _VALUE_CHILD_WORDS and nxt in _QTY_CHILD_WORDS
    ):
        return True
    # DUMP QTY | SCRAP must stay two columns (gap is often under the cluster threshold).
    if (prev in _QTY_CHILD_WORDS or prev in _VALUE_CHILD_WORDS) and nxt in _QTY_VALUE_CHILD_EXTRAS:
        return True
    if (nxt in _QTY_CHILD_WORDS or nxt in _VALUE_CHILD_WORDS) and prev in _QTY_VALUE_CHILD_EXTRAS:
        return True
    return False


def _place_header_word(
    header: List[Dict[str, Any]], cell: Dict[str, Any], *, prepend: bool
) -> None:
    """Overlap an existing header cell, or insert a column that sits in a gap."""
    x0 = float(cell.get("x0") or 0)
    x1 = float(cell.get("x1") or x0)
    word = str(cell.get("text") or "").strip()
    if not word:
        return

    def _overlapping_hosts(lo: float, hi: float) -> List[Dict[str, Any]]:
        hits: List[Dict[str, Any]] = []
        for host in header:
            h0 = float(host.get("x0") or 0)
            h1 = float(host.get("x1") or h0)
            if min(h1, hi) < max(h0, lo) - 2:
                continue
            hits.append(host)
        return hits

    # Clustered second-line labels like "Out Stock" can span Misc.+Cls. If the
    # glued cell is nearest only to Cls., Misc. Out is lost and the columns
    # overlap. Place each word on its own x-slice when 2+ hosts overlap.
    parts = [p for p in word.split() if p]
    if len(parts) >= 2 and len(_overlapping_hosts(x0, x1)) >= 2:
        span = max(x1 - x0, 1.0)
        for i, part in enumerate(parts):
            left = x0 + span * i / len(parts)
            right = x0 + span * (i + 1) / len(parts)
            frag = {
                "text": part,
                "x0": left,
                "x1": right,
            }
            _place_header_word(header, frag, prepend=prepend)
        logger.info(
            "STOCK_PDF_WORDS_HEADER_SPLIT_MULTIWORD text=%r parts=%s",
            word,
            parts,
        )
        return

    xc = (x0 + x1) / 2.0
    best: Optional[Dict[str, Any]] = None
    best_dist: Optional[float] = None
    for host in _overlapping_hosts(x0, x1):
        h0 = float(host.get("x0") or 0)
        h1 = float(host.get("x1") or h0)
        hc = (h0 + h1) / 2.0
        dist = abs(hc - xc)
        if best_dist is None or dist < best_dist:
            best = host
            best_dist = dist
    if best is not None:
        h0 = float(best.get("x0") or 0)
        h1 = float(best.get("x1") or h0)
        best["text"] = _glue_header_text(
            str(best.get("text") or ""), word, prepend=prepend
        )
        best["x0"] = min(h0, x0)
        best["x1"] = max(h1, x1)
        return
    header.append(
        {
            "text": word,
            "col_index": len(header),
            "x_center": None,
            "subheader_text": None,
            "x0": x0,
            "x1": x1,
        }
    )


_SAME_ROW_QUALIFIERS = frozenset(
    {
        "return",
        "others",
        "receive",
        "receipt",
        "quantity",
        "quant",
        "qty",
        "stock",
        "name",
        # TOTAL SALES header: "SALES" after "TOTAL" must merge (Lucky Pharma style).
        "sale",
        "sales",
    }
)
_HEADER_QUALS = frozenset(
    {
        "qty",
        "qnty",
        "quantity",
        "quant",
        "free",
        "val",
        "value",
        "amt",
        "amount",
        "name",
    }
)


def _is_same_row_qualifier(text: Any) -> bool:
    tokens = [t for t in normalize_header(text).split() if t]
    return bool(tokens) and all(t in _SAME_ROW_QUALIFIERS for t in tokens)


def _unglue_header_enabled() -> bool:
    """STOCK_PDF_UNGLUE_HEADER_TOKENS — split QtyLM / FreeSales / QtyCl.Stock.

    Default ON. Custom-encoded PDFs omit the space between adjacent headers.
    """
    return os.getenv("STOCK_PDF_UNGLUE_HEADER_TOKENS", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _right_align_qty_enabled() -> bool:
    """STOCK_PDF_RIGHT_ALIGN_QTY — right-aligned qtys under left-aligned headers.

    Default ON. Kill switch STOCK_PDF_RIGHT_ALIGN_QTY=false.
    A qty printed at the right edge of its column sits closer to the next
    header centre. Snap it back when it is still left of that next header.
    Also keeps a following expiry date, and a pack size, as their own cells.
    """
    return os.getenv("STOCK_PDF_RIGHT_ALIGN_QTY", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _looks_like_unit_pack(text: str) -> bool:
    from services.stock_header_resolver import _unit_pack_token

    token = str(text or "").replace("`", "'").replace("’", "'").replace("´", "'")
    token = re.sub(r"(?<=\d);(?=[sS]\b)", "'", token)
    return _unit_pack_token(token)


_EXPIRY_DATE_TOKEN_RE = re.compile(r"^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$")


def _snap_right_aligned_qty_tokens(
    header_cells: List[Dict[str, Any]],
    rows: List[List[Dict[str, Any]]],
) -> int:
    """Move a right-aligned qty onto its header centre.

    Owner is the header whose text starts at or before the number's right
    edge and before the next header. Snap only when that number sits past
    the header glyph and nearest-centre would pick a different column.
    """
    if not _right_align_qty_enabled():
        return 0
    spans = [
        h
        for h in header_cells or []
        if isinstance(h, dict)
        and h.get("x0") is not None
        and h.get("x_center") is not None
    ]
    spans.sort(key=lambda h: float(h["x0"]))
    if len(spans) < 3:
        return 0
    snapped = 0
    for row in rows or []:
        for tok in row:
            if not isinstance(tok, dict):
                continue
            raw = str(tok.get("text") or "").strip()
            # Plain qtys only. Parenthetical codes such as (078) are not amounts.
            if not re.fullmatch(r"-?\d+(?:\.\d+)?", raw.replace(",", "")):
                continue
            if parse_number(raw) is None:
                continue
            if tok.get("x0") is None or tok.get("x1") is None:
                continue
            right = float(tok["x1"])
            center = (float(tok["x0"]) + right) / 2.0
            owner = None
            for i, header in enumerate(spans):
                nxt = (
                    float(spans[i + 1]["x0"]) if i + 1 < len(spans) else 1e12
                )
                if float(header["x0"]) - 1.0 <= right < nxt - 0.5:
                    owner = header
                    break
            if owner is None:
                continue
            owner_right = float(owner.get("x1") or owner["x0"])
            if center <= owner_right + 2.0:
                continue
            nearest = min(
                spans,
                key=lambda h: abs(
                    (
                        (float(h["x0"]) + float(h.get("x1") or h["x0"]))
                        / 2.0
                    )
                    - center
                ),
            )
            if int(nearest.get("col_index") or -1) == int(
                owner.get("col_index") or -2
            ):
                continue
            tok["x"] = float(owner["x_center"])
            snapped += 1
            logger.info(
                "STOCK_PDF_RIGHT_ALIGN_QTY token=%s header=%s",
                raw,
                owner.get("text"),
            )
    if snapped:
        logger.info("STOCK_PDF_RIGHT_ALIGN_QTY snapped=%s", snapped)
    return snapped


def _split_qty_pack_cluster_enabled() -> bool:
    """STOCK_PDF_SPLIT_QTY_PACK_CLUSTER — keep Cl.Stock qty off Box Pack.

    Default ON. Kill switch STOCK_PDF_SPLIT_QTY_PACK_CLUSTER=false.
    Right-aligned closing qty sits a few px left of Box Pack (100x60'S /
    1x30 ML); clustering them as one token parks the qty in the pack band.
    """
    return os.getenv("STOCK_PDF_SPLIT_QTY_PACK_CLUSTER", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# Box-pack cells start with a digit and contain a letter (100x60'S / 1x30 / 56x100ml).
_BOX_PACK_TOKEN_RE = re.compile(r"(?i)^\d[\w.'/-]*[A-Za-z][\w.'/-]*$")


def _pure_qty_token(text: str) -> bool:
    return parse_number(text) is not None and not re.search(r"[A-Za-z]", text or "")


def _is_box_pack_token(text: str) -> bool:
    token = str(text or "").strip()
    if not token:
        return False
    if _BOX_PACK_TOKEN_RE.match(token):
        return True
    from services.stock_header_resolver import _unit_pack_token

    return bool(_unit_pack_token(token))


def _qty_and_pack_cluster_split(prev_text: str, text: str) -> bool:
    """True when a qty cell and a box-pack cell must not merge."""
    if not _split_qty_pack_cluster_enabled():
        return False
    if _pure_qty_token(prev_text) and _is_box_pack_token(text):
        return True
    if _pure_qty_token(text) and _is_box_pack_token(prev_text):
        return True
    return False


def _split_rate_column_garbage_enabled() -> bool:
    """STOCK_PDF_SPLIT_RATE_COLUMN_GARBAGE — keep Rate OCR mash off product_name.

    Product|Rate|Opening Qty/value layouts sometimes print a non-numeric Rate
    glyph mash (e.g. 3109M5L.80) a few px right of the product. Clustering
    glues it into product_name. Default ON.
    Kill switch: STOCK_PDF_SPLIT_RATE_COLUMN_GARBAGE=false.
    """
    return os.getenv(
        "STOCK_PDF_SPLIT_RATE_COLUMN_GARBAGE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _looks_like_rate_column_garbage(text: str) -> bool:
    """Digit-led OCR mash mixing letters — not a pack and not a parseable rate.

    Examples: 3109M5L.80 (Rate glyph mash). Excludes 75GM / 60'S / 100x60'S
    and Tally pack+code tails (200ML-HIHIM07 / 60'S-HIGUD01 / 20NX8S-HIQDC).
    Requires a decimal money tail — a bare digit+letter token is a SKU/pack.
    """
    token = str(text or "").strip()
    if len(token) < 4:
        return False
    if parse_number(token) is not None:
        return False
    if _looks_like_unit_pack(token):
        return False
    # Real box-pack cells (100x60'S / 1x30ML), not Rate OCR mash.
    if re.search(r"(?i)\d\s*[xX×]\s*\d", token):
        return False
    # Pack / SKU code glued after size (200ML-HIHIM07, 60'S-HIGUD01).
    if re.search(
        r"(?i)\d+(?:\.\d+)?\s*(?:ML|MG|GM|GRM|KG|G|TAB|TABS|CAP|CAPS|SYP|'S|S)\b",
        token,
    ):
        return False
    if not re.match(r"^\d", token):
        return False
    if not re.search(r"[A-Za-z]", token):
        return False
    # Rate OCR almost always keeps a decimal money tail (.80 / .00).
    return bool(re.search(r"\.\d{1,3}$", token))


def _product_and_rate_garbage_cluster_split(prev_text: str, text: str) -> bool:
    """True when a product name must not absorb a Rate-column OCR mash."""
    if not _split_rate_column_garbage_enabled():
        return False
    if not re.search(r"[A-Za-z]", prev_text or ""):
        return False
    if _looks_like_unit_pack(prev_text):
        return False
    return _looks_like_rate_column_garbage(text)


# Cleared at the start of each _extract_pdf_page_rows call. Unglue probes the
# same short prefixes thousands of times per page; caching keeps behaviour
# identical while avoiding repeated _pick_group scans.
_HEADER_FRAGMENT_KIND_CACHE: Dict[str, Optional[str]] = {}
_ALIAS_HIT_CACHE: Dict[str, bool] = {}


def _clear_pdf_page_header_caches() -> None:
    _HEADER_FRAGMENT_KIND_CACHE.clear()
    _ALIAS_HIT_CACHE.clear()


def _header_fragment_kind(text: str) -> Optional[str]:
    """'qual' for Qty/Free/Val, 'primary' for a movement/name alias, else None."""
    key = str(text or "")
    if key in _HEADER_FRAGMENT_KIND_CACHE:
        return _HEADER_FRAGMENT_KIND_CACHE[key]
    norm = normalize_header(text)
    compact = re.sub(r"\s+", "", norm).rstrip(".")
    if not compact:
        _HEADER_FRAGMENT_KIND_CACHE[key] = None
        return None
    if compact in _HEADER_QUALS:
        _HEADER_FRAGMENT_KIND_CACHE[key] = "qual"
        return "qual"
    if not _alias_hit(text):
        _HEADER_FRAGMENT_KIND_CACHE[key] = None
        return None
    from services.stock_header_resolver import _pick_group

    group, conf, _reason = _pick_group(norm)
    if conf <= 0 or group is None:
        _HEADER_FRAGMENT_KIND_CACHE[key] = None
        return None
    if group in {"free", "value_marker"}:
        _HEADER_FRAGMENT_KIND_CACHE[key] = "qual"
        return "qual"
    _HEADER_FRAGMENT_KIND_CACHE[key] = "primary"
    return "primary"


def _build_all_alias_norm_compact() -> Tuple[Tuple[str, str], ...]:
    pairs: List[Tuple[str, str]] = []
    seen: set = set()
    for aliases in ALIASES.values():
        for alias in aliases:
            a_norm = normalize_header(alias)
            if not a_norm:
                continue
            a_compact = re.sub(r"\s+", "", a_norm)
            key = (a_norm, a_compact)
            if key not in seen:
                seen.add(key)
                pairs.append(key)
    return tuple(pairs)


_ALL_ALIAS_NORM_COMPACT = _build_all_alias_norm_compact()


def _exact_header_alias(text: Any) -> bool:
    """True when the whole token is already one printed header alias."""
    if _header_fragment_kind(text) != "primary":
        return False
    norm = normalize_header(text)
    compact = re.sub(r"\s+", "", norm)
    from services.stock_header_resolver import _direct_value_field

    if _direct_value_field(norm):
        return True
    for a_norm, a_compact in _ALL_ALIAS_NORM_COMPACT:
        if a_norm == norm or a_compact == compact:
            return True
    return False


def _prefix_of_longer_exact_alias(text: str) -> bool:
    """True when *text* is a proper prefix of a longer exact primary alias.

    Three-line wrapped headers print OPENIN / RECEIV / CLOSI on the parent
    row; wrap-glue then appends G / E / NG. Unglue must not split OPENIN into
    OPEN|IN just because IN is also a short purchase alias — that leaves a
    stray ignore column and OPENG VALUE instead of OPENING VALUE.
    """
    norm = normalize_header(text)
    compact = re.sub(r"\s+", "", norm)
    # Tiny stems ("op", "in") are real aliases or too ambiguous to protect.
    if len(compact) < 4:
        return False
    for _a_norm, a_compact in _ALL_ALIAS_NORM_COMPACT:
        if len(a_compact) > len(compact) and a_compact.startswith(compact):
            return True
    return False


def _keep_delimited_movement_headers_enabled() -> bool:
    """STOCK_PDF_KEEP_DELIMITED_MOVEMENT_HEADERS — keep OP_QNTY / OP-AMT whole.

    Default ON. Kill switch STOCK_PDF_KEEP_DELIMITED_MOVEMENT_HEADERS=false.
    COMPANY STOCK STATEMENT (SR) prints OP_QNTY / OP-AMT / ISSUE-AMT / BAL-AMT
    as single headers. Unglue was splitting them into OP|_QNTY and ISS|UE-AMT,
    which dropped RCV/ISUUE bands and forced the OCR fallback.
    """
    return os.getenv(
        "STOCK_PDF_KEEP_DELIMITED_MOVEMENT_HEADERS", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_DELIMITED_MOVEMENT_HEADER_RE = re.compile(
    r"(?i)^[A-Za-z]{2,10}[-_](?:QNTY|QNT|QTY|AMT|VAL|VALUE|Q)$"
)
# Op.Value / Pur.Qnt. / Sl.Value / Rec.Qty / Rec.Free / Issue Free — single header.
_DOTTED_MOVEMENT_HEADER_RE = re.compile(
    r"(?i)^(?:Op|Opn|Open|Pur|Purc|Purch|Sl|Sale|Sales|Cl|Cls|Clos|Bal|Rcv|Rec|Recd|Rcpt|Iss|Issue)"
    r"\.?\s*(?:Qnt|Qty|Qnty|Value|Val|Amt|Free|Fr)\.?$"
)
# <==OPENING==><==PRIMARY==> / <===SALE===><==CLOSING==> — glued band labels.
_DECORATED_HEADER_JOIN_RE = re.compile(r"(={2,}>)(<={2,})")



# A split OCR decimal ("9322." then "38") sits in the same column.
_SPLIT_DECIMAL_MAX_GAP = 8.0


def _token_x_span(token: Dict[str, Any]):
    x0 = token.get("x0")
    x1 = token.get("x1")
    if x0 is not None and x1 is not None:
        try:
            left, right = float(x0), float(x1)
        except (TypeError, ValueError):
            return None
        if right >= left:
            return left, right
    centre = token.get("x")
    if centre is None:
        centre = token.get("x_center")
    if centre is None:
        return None
    try:
        mid = float(centre)
    except (TypeError, ValueError):
        return None
    half = max(3.0, 2.4 * max(len(str(token.get("text") or "")), 1))
    return mid - half, mid + half


def _join_split_decimal_tokens(tokens: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Join 9322. + 38 only when the fraction sits within one column gap."""
    if not tokens:
        return []
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not isinstance(tok, dict):
            i += 1
            continue
        text = str(tok.get("text") or "").strip()
        if i + 1 < len(tokens) and re.fullmatch(r"-?\d+\.", text):
            nxt = tokens[i + 1]
            ntext = str(nxt.get("text") or "").strip() if isinstance(nxt, dict) else ""
            if isinstance(nxt, dict) and re.fullmatch(r"\d{1,2}", ntext):
                left = _token_x_span(tok)
                right = _token_x_span(nxt)
                if left is not None and right is not None:
                    gap = right[0] - left[1]
                    if 0.0 <= gap <= _SPLIT_DECIMAL_MAX_GAP:
                        merged = dict(tok)
                        merged["text"] = f"{text}{ntext}"
                        if nxt.get("x1") is not None:
                            merged["x1"] = nxt.get("x1")
                        out.append(merged)
                        i += 2
                        continue
        out.append(dict(tok))
        i += 1
    return out


def _split_decorated_glued_headers(text: str) -> Optional[Tuple[str, str]]:
    """Split adjacent <=> movement bands that PDF fonts emit as one token."""
    raw = str(text or "").strip()
    if not raw or ("<==" not in raw and "==>" not in raw):
        return None
    match = _DECORATED_HEADER_JOIN_RE.search(raw)
    if not match:
        return None
    left = raw[: match.end(1)]
    right = raw[match.start(2) :]
    if (
        _header_fragment_kind(left) == "primary"
        and _header_fragment_kind(right) == "primary"
    ):
        logger.info(
            "STOCK_PDF_HEADER_UNGLUE_DECORATED token=%r left=%r right=%r",
            raw,
            left,
            right,
        )
        return left, right
    return None


def _split_glued_header_text(text: str) -> Optional[Tuple[str, str]]:
    """Split QtyLM / FreeSales / QtyCl.Stock into two header fragments."""
    if not text or " " in text or "|" in text:
        return None
    if parse_number(text) is not None:
        return None
    if _exact_header_alias(text):
        return None
    # Whole qty/value words — never VAL|UE via pack "UE" or QTY|LM splits.
    if normalize_header(text) in {
        "value",
        "val",
        "qty",
        "qnty",
        "qnt",
        "quantity",
        "amount",
        "amt",
        "stock",
        "stk",
    }:
        return None
    # Truncated wrap fragment (OPENIN ⊂ OPENING): leave for wrap-glue, do not
    # split on a short secondary alias such as purchase "IN".
    if _prefix_of_longer_exact_alias(text):
        logger.info(
            "STOCK_PDF_KEEP_WRAP_PREFIX_ALIAS token=%r", text.strip()
        )
        return None
    # OP_QNTY / RCV-QNT / ISSUE-AMT / BAL-AMT — already one printed header.
    if _keep_delimited_movement_headers_enabled() and _DELIMITED_MOVEMENT_HEADER_RE.fullmatch(
        text.strip()
    ):
        logger.info(
            "STOCK_PDF_KEEP_DELIMITED_MOVEMENT_HEADERS token=%r", text.strip()
        )
        return None
    if _DOTTED_MOVEMENT_HEADER_RE.fullmatch(text.strip()):
        logger.info(
            "STOCK_PDF_KEEP_DOTTED_MOVEMENT_HEADERS token=%r", text.strip()
        )
        return None
    # Prefer <=> band joins before the char walk — mid-token OPEN|IN|G splits
    # collapse OPENING+PRIMARY into one purchase column and drop opening_qty.
    decorated = _split_decorated_glued_headers(text)
    if decorated:
        return decorated
    if "<==" in text or "==>" in text:
        # Do not mid-mangle remaining decorated chrome.
        return None
    best: Optional[Tuple[int, str, str]] = None
    for i in range(1, len(text)):
        left, right = text[:i], text[i:]
        lk = _header_fragment_kind(left)
        rk = _header_fragment_kind(right)
        if not lk or not rk:
            continue
        score = len(right)
        if lk == "qual" and rk == "primary":
            score += 100
        elif lk == "primary" and rk == "primary":
            score += 60
        elif lk == "primary" and rk == "qual":
            score += 40
        else:
            score += 10
        if _exact_header_alias(right):
            score += 50
        if best is None or score > best[0]:
            best = (score, left, right)
    if not best:
        return None
    return best[1], best[2]


_UNGLUE_SEQ = 0


def _unglue_header_parts(text: str, x0: float, x1: float) -> List[Dict[str, Any]]:
    """Yield one or two word boxes after splitting a glued header token."""
    base = {"text": text, "x0": x0, "x1": x1, "pipe_split": False}
    if not _unglue_header_enabled():
        return [base]
    split = _split_glued_header_text(text)
    if not split:
        return [base]
    left, right = split
    span = max(x1 - x0, 1.0)
    frac = max(0.15, min(0.85, len(left) / max(len(text), 1)))
    mid = x0 + span * frac
    logger.info(
        "STOCK_PDF_HEADER_UNGLUE token=%r left=%r right=%r", text, left, right
    )
    global _UNGLUE_SEQ
    _UNGLUE_SEQ += 1
    uid = _UNGLUE_SEQ
    out: List[Dict[str, Any]] = []
    for part, px0, px1 in ((left, x0, mid), (right, mid, x1)):
        nested = _split_glued_header_text(part)
        if nested:
            out.extend(_unglue_header_parts(part, px0, px1))
        else:
            out.append(
                {
                    "text": part,
                    "x0": px0,
                    "x1": px1,
                    "pipe_split": False,
                    "unglue_id": uid,
                }
            )
    return out


def _glue_adjacent_qualifier_cells(cells: List[Dict[str, Any]]) -> None:
    """Join SALE+RETURN / REPLACE++OTHERS that sat just apart in the header row.

    Does not glue RATE/AMT/VALUE — those are their own columns.
    Does not glue FREE+OTHERS — on OPENING/PURCHASE/FREE/P.RETURN/…/FREE/OTHERS
    /CLOSING grids those are separate qty columns (OTHERS is not a FREE qualifier).
    Does not glue OPENING+RECEIPT — CODE|ITEM|OPENING|RECEIPT|ISSUE|CLOSING
    qty-only sheets print RECEIPT as its own movement column (not a qualifier).
    """
    from services.stock_header_resolver import _pick_group

    i = 1
    while i < len(cells):
        right = cells[i]
        if not _is_same_row_qualifier(right.get("text")):
            i += 1
            continue
        left = cells[i - 1]
        left_g, _, _ = _pick_group(normalize_header(str(left.get("text") or "")))
        right_norm = normalize_header(str(right.get("text") or ""))
        # FREE | OTHERS stay two columns on FREE/P.RETURN qty-only sheets.
        if left_g == "free" and right_norm == "others":
            logger.info(
                "STOCK_PDF_HEADER_KEEP_FREE_OTHERS left=%r right=%r",
                left.get("text"),
                right.get("text"),
            )
            i += 1
            continue
        # OPENING | RECEIPT stay two columns on ORIC qty-only sheets.
        if left_g == "opening" and right_norm in {"receipt", "receipts", "receive", "received"}:
            logger.info(
                "STOCK_PDF_HEADER_KEEP_OPENING_RECEIPT left=%r right=%r",
                left.get("text"),
                right.get("text"),
            )
            i += 1
            continue
        # PRIMARY|SALE / OPENING|SALE stay two columns (SALE is only a
        # qualifier for TOTAL+SALES, not for movement|SALE bands).
        if left_g in {
            "opening",
            "purchase",
            "closing",
            "sales_return",
            "purchase_return",
        } and right_norm in {"sale", "sales"}:
            logger.info(
                "STOCK_PDF_HEADER_KEEP_MOVEMENT_SALE left=%r right=%r",
                left.get("text"),
                right.get("text"),
            )
            i += 1
            continue
        gap = float(right.get("x0") or 0) - float(left.get("x1") or 0)
        left_w = max(1.0, float(left.get("x1") or 0) - float(left.get("x0") or 0))
        if gap > max(14.0, 0.55 * left_w):
            i += 1
            continue
        width = None
        xc = left.get("x_center")
        mid = (float(left.get("x0") or 0) + float(left.get("x1") or 0)) / 2.0
        if xc and mid:
            width = mid / float(xc)
        left["text"] = _glue_header_text(
            str(left.get("text") or ""),
            str(right.get("text") or ""),
            prepend=False,
        )
        left["x1"] = max(float(left.get("x1") or 0), float(right.get("x1") or 0))
        new_mid = (float(left["x0"]) + float(left["x1"])) / 2.0
        if width:
            left["x_center"] = new_mid / width
        cells.pop(i)
        for idx, cell in enumerate(cells):
            cell["col_index"] = idx


def _wrap_header_enabled() -> bool:
    """STOCK_PDF_WORDS_WRAP_HEADER — absorb OPENI/NG/STOCK stacked labels.

    Default ON. Set false to keep only the original ±1 lexicon absorb.
    """
    return os.getenv("STOCK_PDF_WORDS_WRAP_HEADER", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _split_column_pages_enabled() -> bool:
    """STOCK_PDF_SPLIT_COLUMN_PAGES — stitch left-name + right-qty page halves.

    Default ON. Wide STOCK & SALES sheets print product/opening on one page
    and sales/closing on the next; concatenating those pages duplicates rows.
    """
    return os.getenv("STOCK_PDF_SPLIT_COLUMN_PAGES", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _footer_totals_enabled() -> bool:
    """STOCK_PDF_WORDS_FOOTER_TOTALS — keep printed TOTAL QUANTITY/VALUE rows.

    Default ON. Sheet footers are skipped as products; the numbers are copied
    into statement totals. Never invented from row arithmetic.
    """
    return os.getenv("STOCK_PDF_WORDS_FOOTER_TOTALS", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sheet_total_row_kind(tokens: List[Dict[str, Any]]) -> Optional[str]:
    """'quantity' or 'value' when the row is a printed sheet TOTAL footer."""
    texts = [str(t.get("text") or "").strip() for t in tokens if isinstance(t, dict)]
    texts = [t for t in texts if t]
    if not texts:
        return None
    joined = " ".join(texts)
    if is_software_price_ad_name(joined):
        return None
    numeric = sum(1 for t in texts if parse_number(t) is not None)
    has_grand_total = bool(re.search(r"(?i)\bgrand\s+total\b", joined))
    has_group_total = bool(re.search(r"(?i)\bgroup\s*totals?\b", joined))
    # Labeled Grand/Group Total may print only 1–2 movement numbers (sparse
    # In/Out) — still a sheet footer, not a product row.
    if numeric < 3 and not (has_grand_total or has_group_total):
        return None
    if numeric < 1:
        return None
    # GroupTotal under Opening/Received/Issued/Closing prints money, not qty.
    if has_group_total:
        return "value"
    if has_grand_total:
        # Qty+Value under Opening/Inwards/Outwards/Closing (Tally category).
        # Money-looking .xx strips under qty headers are still value totals.
        if _is_nameless_money_footer_tokens(tokens) or sum(
            1
            for t in texts
            if parse_number(t) is not None
            and re.search(r"\.\d{2,}$", str(t).replace(",", ""))
            and not re.search(r"\.0+$", str(t).replace(",", ""))
        ) >= 1:
            return "value"
        return "quantity"
    if re.search(
        r"(?i)(?:^|\b)(?:grand\s+|page\s+|sub\s+|company\s+|division\s+)?"
        r"total\s+(?:quantity|qty|qnt)\b",
        joined,
    ):
        return "quantity"
    # Busy / Marg STOCK & SALES ANALYSIS division subtotals (HHH-style).
    name_texts = [t for t in texts if parse_number(t) is None]
    label_joined = " ".join(name_texts).strip()
    if re.search(r"(?i)^value\s+in\s+rs\.?$", label_joined):
        return "value"
    if re.search(r"(?i)^(?:total\s+)?quantity$", label_joined):
        return "quantity"
    # Saleable Stock Report: "Company Total" is the qty band; "Amt=>" is the
    # money band under the same Opn / N.T.Pur / N.T.Sale / Bal headers.
    if re.fullmatch(r"(?i)company\s+total", label_joined):
        logger.info("STOCK_PDF_WORDS_FOOTER_TOTALS kind=quantity company_total")
        return "quantity"
    if re.fullmatch(r"(?i)amt\s*=>?", label_joined) or re.fullmatch(
        r"(?i)amount", label_joined
    ):
        logger.info("STOCK_PDF_WORDS_FOOTER_TOTALS kind=value amt_band")
        return "value"
    # "Total For: All Items" — qty under the movement columns, money under value.
    if re.search(r"(?i)total\s+for\b", joined):
        return "quantity"
    if re.search(
        r"(?i)(?:^|\b)(?:grand\s+|page\s+|sub\s+|company\s+|division\s+)?"
        r"total\s+value\b",
        joined,
    ):
        return "value"
    # Months SS Report: "Total Count: 22 Total:- 4708 … 784354.04"
    if re.search(r"(?i)\btotal\s*count\b|\btotal\s*:-", joined):
        return "quantity"
    if re.match(r"(?i)^(?:grand\s+|page\s+|sub\s+)?total$", texts[0]):
        second = texts[1] if len(texts) > 1 else ""
        if re.match(r"(?i)^(quantity|qty|qnt)$", second):
            return "quantity"
        if re.match(r"(?i)^value$", second):
            return "value"
    # Bare TOTAL: / TOTAL with several .xx amounts under qty-only
    # OPENING|…|CLOSING grids — printed value footer, not a product lot total.
    if re.match(r"(?i)^(?:grand\s+|page\s+|sub\s+)?totals?\s*:?\s*$", texts[0]):
        moneyish = sum(
            1
            for t in texts
            if parse_number(t) is not None
            and re.search(r"\.\d{2}$", str(t).replace(",", ""))
        )
        if moneyish >= 2:
            logger.info(
                "STOCK_PDF_WORDS_FOOTER_TOTALS kind=value bare_total_colon "
                "moneyish=%s",
                moneyish,
            )
            return "value"
        # Bare TOTAL + integer OPENING|RECEIPT|ISSUE|CLOSING digits are a
        # printed qty footer (multi-section rollup). Keep as quantity — never
        # drop the row, never promote those digits to sales_value.
        if numeric >= 3:
            logger.info(
                "STOCK_PDF_WORDS_FOOTER_TOTALS kind=quantity bare_total "
                "numeric=%s",
                numeric,
            )
            return "quantity"
    # Nameless .xx strip under Op/Pur/Sale/Bal qty headers is printed money.
    if _is_nameless_money_footer_tokens(tokens):
        return "value"
    return None


def _header_has_group(header_cells: List[Dict[str, Any]], group_name: str) -> bool:
    from services.stock_header_resolver import _pick_group

    for cell in header_cells or []:
        text = str(cell.get("text") or "")
        sub = str(cell.get("subheader_text") or "")
        combined = f"{text} {sub}".strip()
        group, _conf, _reason = _pick_group(normalize_header(combined or text))
        if group == group_name:
            return True
    return False


def _page_header_canons(header_cells: List[Dict[str, Any]]) -> set:
    resolved = resolve_columns(header_cells or [])
    return {
        str(c.get("canonical") or "")
        for c in (resolved.get("columns") or [])
        if isinstance(c, dict) and c.get("canonical") not in (None, "ignore")
    }


def _is_left_split_header(canons: set) -> bool:
    return (
        "product_name" in canons
        and "opening_qty" in canons
        and "closing_qty" not in canons
    )


def _is_right_split_header(canons: set) -> bool:
    return (
        "closing_qty" in canons
        and "product_name" not in canons
        and ("sales_qty" in canons or "total_qty" in canons)
    )


def _split_right_row_numeric_count(row: List[Dict[str, Any]]) -> int:
    texts = [str(t.get("text") or "") for t in row if isinstance(t, dict)]
    return sum(1 for t in texts if parse_number(t) is not None)


def _split_page_product_rows(
    rows: List[List[Dict[str, Any]]], *, named: bool
) -> List[List[Dict[str, Any]]]:
    out: List[List[Dict[str, Any]]] = []
    keep_totals = _footer_totals_enabled()
    for row in rows or []:
        if not row:
            continue
        kind = _sheet_total_row_kind(row) if keep_totals else None
        if _is_footer_or_total_tokens(row) and not kind:
            continue
        texts = [str(t.get("text") or "") for t in row if isinstance(t, dict)]
        texts = [t for t in texts if t]
        has_num = any(
            parse_number(t) is not None
            or re.match(r"^-?\d[\d,]*(?:\.\d+)?\b", t)
            for t in texts
        )
        blob = " ".join(texts)
        has_name = bool(re.search(r"[A-Za-z]{3,}", blob))
        if named:
            if has_num and has_name:
                out.append(row)
        elif has_num and not has_name:
            out.append(row)
        elif (
            not named
            and has_num
            and _split_right_row_numeric_count(row) >= 4
        ):
            out.append(row)
        elif has_num and has_name:
            first = texts[0]
            if parse_number(first) is not None or re.match(
                r"^-?\d[\d,]*(?:\.\d+)?\b", first
            ):
                out.append(row)
    return out


def _merge_one_split_page_pair(
    left: Dict[str, Any], right: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    left_header = (left or {}).get("header_cells") or []
    right_header = (right or {}).get("header_cells") or []
    if not (
        left_header
        and right_header
        and _is_left_split_header(_page_header_canons(left_header))
        and _is_right_split_header(_page_header_canons(right_header))
    ):
        return None
    left_rows = _split_page_product_rows(left.get("data_rows") or [], named=True)
    right_rows = _split_page_product_rows(right.get("data_rows") or [], named=False)
    n_left = len(left_rows)
    n_right = len(right_rows)
    slack = max(2, int(0.15 * max(n_left, n_right, 1)))
    if n_left < 3 or n_right < 3 or abs(n_left - n_right) > slack:
        return None
    n = min(n_left, n_right)
    left_width = len(left_header)
    right_width = len(right_header)
    merged_rows = [
        _merge_split_row(
            left_rows[i],
            right_rows[i],
            left_width=left_width,
            right_width=right_width,
        )
        for i in range(n)
    ]
    return {
        "page_index": left.get("page_index"),
        "header_cells": _merge_split_headers(left_header, right_header),
        "data_rows": merged_rows,
        "resolved": True,
        "structural": False,
        "group_qty_value_header": bool(
            left.get("group_qty_value_header") or right.get("group_qty_value_header")
        ),
        "split_column_pages": [left.get("page_index"), right.get("page_index")],
    }


def _stitch_split_column_page_blocks(
    page_results: List[Dict[str, Any]],
) -> Optional[List[Dict[str, Any]]]:
    """Zip a run of left-half pages with a following run of right-half pages.

    Some printers emit all product/opening pages first, then all sales/closing
    pages (1..N left, N+1..2N right) instead of interleaved pairs.
    """
    if len(page_results) < 4:
        return None
    roles: List[str] = []
    for page in page_results:
        canons = _page_header_canons((page or {}).get("header_cells") or [])
        if _is_left_split_header(canons):
            roles.append("left")
        elif _is_right_split_header(canons):
            roles.append("right")
        else:
            roles.append("other")
    if "other" in roles:
        return None
    if not roles or roles[0] != "left" or roles[-1] != "right":
        return None
    # Must be one contiguous left block then one contiguous right block.
    first_right = next((i for i, r in enumerate(roles) if r == "right"), -1)
    if first_right <= 0:
        return None
    if any(r != "left" for r in roles[:first_right]):
        return None
    if any(r != "right" for r in roles[first_right:]):
        return None
    lefts = page_results[:first_right]
    rights = page_results[first_right:]
    if len(lefts) < 2 or len(lefts) != len(rights):
        return None
    merged: List[Dict[str, Any]] = []
    for left, right in zip(lefts, rights):
        pair = _merge_one_split_page_pair(left, right)
        if pair is None:
            return None
        merged.append(pair)
        logger.info(
            "STOCK_PDF_SPLIT_COLUMN_PAGES mode=block left=%s right=%s rows=%s",
            left.get("page_index"),
            right.get("page_index"),
            len(pair.get("data_rows") or []),
        )
    return merged


def _merge_split_headers(
    left: List[Dict[str, Any]], right: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    for cell in left or []:
        entry = dict(cell)
        entry["col_index"] = len(merged)
        # Drop page-local geometry: left/right halves share no common x scale
        # after stitch, so assign_cells must use renumbered col_index.
        entry.pop("x_center", None)
        entry.pop("x0", None)
        entry.pop("x1", None)
        merged.append(entry)
    for cell in right or []:
        entry = dict(cell)
        entry["col_index"] = len(merged)
        entry.pop("x_center", None)
        entry.pop("x0", None)
        entry.pop("x1", None)
        merged.append(entry)
    return merged


def _peel_glued_amount_manufacturer(
    token: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Split '1087.52 THE HIMALAYA…' into amount + trailing manufacturer text."""
    text = str(token.get("text") or "").strip()
    match = re.match(r"^(-?\d[\d,]*(?:\.\d+)?)\s+([A-Za-z].+)$", text)
    if not match:
        return [token]
    amount = dict(token)
    amount["text"] = match.group(1)
    trail = dict(token)
    trail["text"] = match.group(2)
    if token.get("x") is not None:
        x = float(token["x"])
        amount["x"] = x - 0.15
        trail["x"] = x + 0.02
    logger.info(
        "STOCK_PDF_SPLIT_COLUMN_PAGES peel_glued_amount text=%r",
        text[:60],
    )
    return [amount, trail]


def _peel_leading_product_code_token(
    tokens: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Split '664903 AACTARIL SOAP' into PCode + Product Name tokens."""
    if not tokens:
        return tokens
    first = tokens[0]
    if not isinstance(first, dict):
        return tokens
    text = str(first.get("text") or "").strip()
    match = re.match(r"^(\d{4,})\s+(.+)$", text)
    if not match:
        return tokens
    code_tok = dict(first)
    code_tok["text"] = match.group(1)
    name_tok = dict(first)
    name_tok["text"] = match.group(2).strip()
    if name_tok.get("x") is not None:
        name_tok["x"] = float(name_tok["x"]) + 0.03
    return [code_tok, name_tok, *[dict(t) for t in tokens[1:] if isinstance(t, dict)]]


def _peel_trailing_manufacturer_token(
    tokens: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Split '1087.52 THE HIMALAYA DRUG - OTX' into STOCKV + Manufacturer."""
    if not tokens:
        return tokens
    last = tokens[-1]
    if not isinstance(last, dict):
        return tokens
    text = str(last.get("text") or "").strip()
    match = re.match(r"^([0-9][0-9,]*(?:\.[0-9]+)?)\s+(.+)$", text)
    if not match:
        return tokens
    trail = match.group(2).strip()
    if not re.search(
        r"(?i)\b(?:drug|pvt\.?\s*ltd|ltd|division|manufacturer|company)\b",
        trail,
    ):
        return tokens
    value_tok = dict(last)
    value_tok["text"] = match.group(1)
    mfr_tok = dict(last)
    mfr_tok["text"] = trail
    if mfr_tok.get("x") is not None:
        mfr_tok["x"] = float(mfr_tok["x"]) + 0.03
    body = [dict(t) for t in tokens[:-1] if isinstance(t, dict)]
    return body + [value_tok, mfr_tok]


# Size units only — bare SYR/TAB/CAP are product-form words (LIV 52 SYR),
# not packing, and must not steal the "52" into the pack column.
_SPLIT_SIZE_UNIT_RE = re.compile(r"(?i)^(ml|mg|gm|grm|gr|g)$")


def _split_pack_fragment(text: Any) -> bool:
    """True when a split-half word belongs to packing (75GM / 200ML / ML)."""
    raw = str(text or "").strip().rstrip(".,-_")
    if not raw:
        return False
    if _SPLIT_SIZE_UNIT_RE.fullmatch(raw):
        return True
    if re.fullmatch(r"\d+(?:\.\d+)?\s*[xX*]\s*\S+", raw):
        return True
    if re.fullmatch(
        r"\(?\d+(?:\.\d+)?\s*(?:\*\s*\d+(?:\.\d+)?)?\s*"
        r"(?:TAB|TABS|ML|MG|CAP|CAPS|SYP|SYR|INJ|DS|S|'S|GR|GM|GRM|G|UNT)\)?",
        raw,
        re.I,
    ):
        return True
    return bool(re.fullmatch(r"\d+\s*['’`;]?S\b", raw, re.I))


def _join_token_texts(tokens: Sequence[Dict[str, Any]]) -> str:
    return " ".join(
        str(t.get("text") or "").strip()
        for t in tokens
        if isinstance(t, dict) and str(t.get("text") or "").strip()
    ).strip()


def _collapse_split_half_tokens(
    tokens: List[Dict[str, Any]],
    width: int,
    *,
    trailing_numeric: int,
) -> List[Dict[str, Any]]:
    """Fit overflow words into ``width`` slots so BOX/pack cannot shift opening.

    Multi-word product/packing rows emit more tokens than header cells. Naive
    col_index then maps pack size (200) onto OPV. Keep the trailing numeric
    movement cells, peel BOX + pack fragments, collapse the rest into name.
    """
    toks = [dict(t) for t in tokens if isinstance(t, dict)]
    if width <= 0 or len(toks) <= width:
        return toks
    trail_n = max(0, min(int(trailing_numeric), width, len(toks)))
    trail = [dict(t) for t in toks[-trail_n:]] if trail_n else []
    head = [dict(t) for t in toks[:-trail_n]] if trail_n else [dict(t) for t in toks]
    head_slots = width - trail_n
    if head_slots <= 0:
        return [dict(t) for t in toks[-width:]]
    if len(head) <= head_slots:
        return head + trail

    box: Optional[Dict[str, Any]] = None
    # BOX sits just before opening qty/value — usually a bare integer.
    if head_slots >= 2 and head:
        box_text = str(head[-1].get("text") or "").strip()
        if re.fullmatch(r"\d{1,6}", box_text):
            box = dict(head[-1])
            head = head[:-1]

    code: Optional[Dict[str, Any]] = None
    if head_slots >= 2 and head:
        code_text = str(head[0].get("text") or "").strip()
        if re.fullmatch(r"\d{4,}", code_text):
            code = dict(head[0])
            head = head[1:]

    pack_parts: List[Dict[str, Any]] = []
    while head:
        cur = str(head[-1].get("text") or "").strip()
        if _split_pack_fragment(cur):
            pack_parts.insert(0, dict(head.pop()))
            continue
        # "200" + "ML" — keep the bare size with its size unit only.
        if (
            pack_parts
            and _SPLIT_SIZE_UNIT_RE.fullmatch(
                str(pack_parts[0].get("text") or "").strip()
            )
            and re.fullmatch(r"\d+(?:\.\d+)?", cur)
        ):
            pack_parts.insert(0, dict(head.pop()))
            continue
        break

    name_text = _join_token_texts(head)
    pack_text = _join_token_texts(pack_parts)

    # Emit exactly head_slots cells: [code] [name] [pack] [box…] so a missing
    # pack cannot slide BOX into OPSTK/OPV.
    template = dict(toks[0]) if toks else {}
    for key in ("text", "col_index", "x"):
        template.pop(key, None)

    def _empty(text: str = "") -> Dict[str, Any]:
        tok = dict(template)
        tok["text"] = text
        return tok

    # Prefer a stable product block: code | name | pack | box.
    filled = [
        code if code is not None else _empty(),
        _empty(name_text),
        _empty(pack_text),
        box if box is not None else _empty(),
    ]
    if len(filled) > head_slots:
        # Narrow left header: glue pack onto name, drop empty code if needed.
        name_bit = name_text
        if pack_text:
            name_bit = f"{name_text} {pack_text}".strip()
        narrow = []
        if code is not None and head_slots >= 3:
            narrow.append(code)
        narrow.append(_empty(name_bit))
        if box is not None and len(narrow) < head_slots:
            narrow.append(box)
        filled = narrow
    while len(filled) < head_slots:
        filled.insert(-1 if box is not None else len(filled), _empty())
    filled = filled[:head_slots]

    out = filled + trail
    logger.info(
        "STOCK_PDF_SPLIT_COLUMN_PAGES collapse width=%s in=%s out=%s name=%r pack=%r",
        width,
        len(toks),
        len(out),
        name_text[:40],
        pack_text[:20],
    )
    return out


def _merge_split_row(
    left: List[Dict[str, Any]],
    right: List[Dict[str, Any]],
    *,
    left_width: Optional[int] = None,
    right_width: Optional[int] = None,
) -> List[Dict[str, Any]]:
    left_tokens = _peel_leading_product_code_token(
        [dict(t) for t in left if isinstance(t, dict)]
    )
    right_tokens = _peel_trailing_manufacturer_token(
        [dict(t) for t in right if isinstance(t, dict)]
    )
    if left_width and left_width > 0:
        # Left half ends with OPSTK + OPV.
        left_tokens = _collapse_split_half_tokens(
            left_tokens, int(left_width), trailing_numeric=2
        )
    if right_width and right_width > 0 and len(right_tokens) > int(right_width):
        has_mfr = bool(
            re.search(
                r"(?i)\b(?:drug|pvt\.?\s*ltd|ltd|division|manufacturer|company)\b",
                str(right_tokens[-1].get("text") or ""),
            )
        )
        # Keep STOCK…STOCKV (+ mfr) intact; collapse any overflow on the left.
        trailing = int(right_width) - 1 if has_mfr else int(right_width)
        right_tokens = _collapse_split_half_tokens(
            right_tokens,
            int(right_width),
            trailing_numeric=max(2, trailing),
        )
    out: List[Dict[str, Any]] = []
    for tok in left_tokens:
        out.append(tok)
    for tok in right_tokens:
        if tok.get("x") is not None:
            tok["x"] = float(tok["x"]) + 1.0
        for piece in _peel_glued_amount_manufacturer(tok):
            out.append(piece)
    for idx, tok in enumerate(out):
        tok["col_index"] = idx
        tok.pop("x", None)
    return out


def _try_merge_split_page_pair(
    left_page: Dict[str, Any], right_page: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Merge one product/opening page with one sales/closing-only page."""
    left_header = (left_page or {}).get("header_cells") or []
    right_header = (right_page or {}).get("header_cells") or []
    if not (
        left_header
        and right_header
        and _is_left_split_header(_page_header_canons(left_header))
        and _is_right_split_header(_page_header_canons(right_header))
    ):
        return None
    left_rows = _split_page_product_rows(
        left_page.get("data_rows") or [], named=True
    )
    right_rows = _split_page_product_rows(
        right_page.get("data_rows") or [], named=False
    )
    n_left = len(left_rows)
    n_right = len(right_rows)
    slack = max(2, int(0.15 * max(n_left, n_right, 1)))
    if not (n_left >= 3 and n_right >= 3 and abs(n_left - n_right) <= slack):
        return None
    n = min(n_left, n_right)
    merged_rows = [
        _merge_split_row(left_rows[i], right_rows[i]) for i in range(n)
    ]
    return {
        "page_index": left_page.get("page_index"),
        "header_cells": _merge_split_headers(left_header, right_header),
        "data_rows": merged_rows,
        "resolved": True,
        "structural": False,
        "group_qty_value_header": bool(
            left_page.get("group_qty_value_header")
            or right_page.get("group_qty_value_header")
        ),
        "split_column_pages": [
            left_page.get("page_index"),
            right_page.get("page_index"),
        ],
    }


def _stitch_split_column_blocks(
    page_results: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Zip left-half pages with right-half pages when printed as L+ then R+.

    Wide STOCK & SALES sheets sometimes emit every product/opening page first,
    then every purchase/sales/closing page. Adjacent L/R pairing misses that.
    """
    if not _split_column_pages_enabled() or len(page_results) < 4:
        return page_results
    if any(
        isinstance(p, dict) and p.get("split_column_pages") for p in page_results
    ):
        return page_results

    kinds: List[str] = []
    for page in page_results:
        canons = _page_header_canons((page or {}).get("header_cells") or [])
        if _is_left_split_header(canons):
            kinds.append("L")
        elif _is_right_split_header(canons):
            kinds.append("R")
        else:
            kinds.append("O")

    try:
        first_l = kinds.index("L")
        first_r = kinds.index("R")
    except ValueError:
        return page_results
    if first_r <= first_l:
        return page_results
    if any(k != "L" for k in kinds[first_l:first_r]):
        return page_results
    last_r = first_r
    while last_r + 1 < len(kinds) and kinds[last_r + 1] == "R":
        last_r += 1
    left_pages = page_results[first_l:first_r]
    right_pages = page_results[first_r : last_r + 1]
    if len(left_pages) < 2 or len(left_pages) != len(right_pages):
        return page_results

    merged_pages: List[Dict[str, Any]] = []
    for left_page, right_page in zip(left_pages, right_pages):
        merged = _try_merge_split_page_pair(left_page, right_page)
        if merged is None:
            return page_results
        merged_pages.append(merged)
        logger.info(
            "STOCK_PDF_SPLIT_COLUMN_PAGES block left=%s right=%s rows=%s",
            left_page.get("page_index"),
            right_page.get("page_index"),
            len(merged.get("data_rows") or []),
        )
    return (
        list(page_results[:first_l])
        + merged_pages
        + list(page_results[last_r + 1 :])
    )


def _stitch_split_column_pages(
    page_results: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Zip a product/opening page with the following sales/closing-only page."""
    if not _split_column_pages_enabled() or len(page_results) < 2:
        return page_results
    # Prefer block pairing (all lefts then all rights) when that layout fits.
    blocked = _stitch_split_column_page_blocks(page_results)
    if blocked:
        return blocked
    out: List[Dict[str, Any]] = []
    index = 0
    while index < len(page_results):
        current = page_results[index]
        nxt = page_results[index + 1] if index + 1 < len(page_results) else None
        merged = (
            _try_merge_split_page_pair(current, nxt) if nxt is not None else None
        )
        if merged is None and nxt is not None:
            merged = _merge_one_split_page_pair(current, nxt)
        if merged is not None:
            out.append(merged)
            logger.info(
                "STOCK_PDF_SPLIT_COLUMN_PAGES left=%s right=%s rows=%s",
                current.get("page_index"),
                nxt.get("page_index"),
                len(merged.get("data_rows") or []),
            )
            index += 2
            continue
        out.append(current)
        index += 1
    return _stitch_split_column_blocks(out)


def _absorb_nearby_header_rows(
    header: List[Dict[str, Any]],
    clustered: List[List[Dict[str, Any]]],
    rows: List[List[Dict[str, Any]]],
    best_i: int,
    med_h: float,
) -> List[int]:
    """Pull Sales/Amount/Closing words on the lines just above and below the header.

    A word that overlaps a header cell is glued onto it. A word that sits in
    the gap between cells becomes its own column (Sales Amount, Closing Amount).
    Wrapped OPENI/NG/STOCK stacks are absorbed when STOCK_PDF_WORDS_WRAP_HEADER
    is on (default).
    """
    if best_i < 0 or not header or best_i >= len(rows):
        return []
    header_top = float((rows[best_i][0] or {}).get("top") or 0)
    limit = max(8.0, 1.25 * float(med_h or 8.0))
    wrap_limit = max(limit, 2.75 * float(med_h or 8.0))
    wrap_on = _wrap_header_enabled()
    consumed: List[int] = []
    candidates: List[Tuple[int, int, List[Dict[str, Any]]]] = []
    scan_lo = best_i - (2 if wrap_on else 1)
    scan_hi = best_i + (2 if wrap_on else 1)
    lex_limit = max(limit, 2.0 * float(med_h or 8.0))
    for idx in range(scan_lo, scan_hi + 1):
        if idx == best_i:
            continue
        if idx < 0 or idx >= len(clustered) or idx >= len(rows) or not rows[idx]:
            continue
        top = float((rows[idx][0] or {}).get("top") or 0)
        dist = abs(top - header_top)
        cells = clustered[idx]
        if not cells:
            continue
        # Qty|Value under OPENING/RECEIPT/ISSUE must stay separate columns.
        # Absorbing them glues "OPENING QTY. VALUE" into one cell so pairing
        # never runs and qty numbers land in value fields.
        if (
            _group_qty_value_header_enabled()
            and _row_is_group_labels(header)
            and _row_is_qty_value_children(cells)
        ):
            logger.info(
                "STOCK_PDF_GROUP_QTY_VALUE skip_absorb row=%s cols=%s",
                idx,
                [c.get("text") for c in cells],
            )
            continue
        is_lex = all(_cell_is_header_lexicon(c.get("text")) for c in cells)
        is_wrap = wrap_on and _row_is_header_wrap_continuation(cells)
        is_alpha_child = abs(idx - best_i) == 1 and _row_is_alpha_header_child(cells)
        if is_lex and dist <= lex_limit and abs(idx - best_i) == 1:
            candidates.append((abs(idx - best_i), idx, cells))
        elif is_wrap and dist <= wrap_limit:
            candidates.append((abs(idx - best_i), idx, cells))
        elif is_alpha_child and dist <= lex_limit:
            candidates.append((abs(idx - best_i), idx, cells))
    candidates.sort(key=lambda item: (item[0], item[1]))
    for _rank, idx, cells in candidates:
        for cell in cells:
            _place_header_word(header, cell, prepend=idx < best_i)
        consumed.append(idx)
        logger.info(
            "STOCK_PDF_WORDS_WRAP_HEADER row=%s cols=%s",
            idx,
            [c.get("text") for c in cells],
        )
    if not consumed:
        return []
    width = None
    for host in header:
        xc = host.get("x_center")
        if xc:
            mid = (float(host.get("x0") or 0) + float(host.get("x1") or 0)) / 2.0
            if mid:
                width = mid / float(xc)
                break
    header.sort(key=lambda c: float(c.get("x0") or 0))
    for idx, host in enumerate(header):
        host["col_index"] = idx
        mid = (float(host.get("x0") or 0) + float(host.get("x1") or 0)) / 2.0
        if width:
            host["x_center"] = mid / width
    logger.info(
        "STOCK_PDF_WORDS_HEADER_ABSORB cols=%s",
        [c.get("text") for c in header],
    )
    return consumed


def _merge_split_stock_headers_enabled() -> bool:
    """STOCK_PDF_WORDS_MERGE_SPLIT_STOCK_HEADERS — join Op.+Stock / Stock+Value.

    pdfplumber often emits Op. and Stock as separate words with a 2–4pt gap.
    Bare Stock then maps to closing_qty (medica_stock) and steals Cl.Stock.
    Default ON — only glues adjacent printed fragments (gap ≤ 8pt).
    """
    return os.getenv(
        "STOCK_PDF_WORDS_MERGE_SPLIT_STOCK_HEADERS", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _sale_star_free_return_headers_enabled() -> bool:
    """STOCK_PDF_SALE_STAR_FREE_RETURN_HEADERS — coalesce Sale*|Free|Retu|Others.

    Default ON. Tight SALE AND STOCK ANALYSIS headers glue App→Sale and
    Retu→Others, so Sale* money collides, Sale Return is ignored, and
    recovery can park Return/Others as sales_value. Kill switch:
    STOCK_PDF_SALE_STAR_FREE_RETURN_HEADERS=false.
    """
    return os.getenv(
        "STOCK_PDF_SALE_STAR_FREE_RETURN_HEADERS", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_SALE_STAR_APP_FRAG_RE = re.compile(r"(?i)^(?:approx(?:imate)?|app\.?|ap)$")
_SALE_RET_FRAG_RE = re.compile(
    r"(?i)^(?:retu|retr|rtn|ret\.?|return|retrn)$"
)
_APP_SALE_CLUSTER_RE = re.compile(
    r"(?i)^(approx(?:imate)?|app\.?|ap)\s+(sale|sales)$"
)
_RETU_OTHERS_CLUSTER_RE = re.compile(
    r"(?i)^(retu|retr|rtn|ret\.?|return|retrn)\s+(others?)$"
)


def _join_header_cell_pair(
    left: Dict[str, Any], right: Dict[str, Any]
) -> Dict[str, Any]:
    """Merge two adjacent header word boxes into one label cell."""
    out = dict(left)
    left_text = str(left.get("text") or "").strip()
    right_text = str(right.get("text") or "").strip()
    out["text"] = f"{left_text} {right_text}".strip()
    out["x0"] = min(float(left.get("x0") or 0), float(right.get("x0") or 0))
    out["x1"] = max(float(left.get("x1") or 0), float(right.get("x1") or 0))
    return out


def _split_misclustered_sale_analysis_cell(
    cell: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Undo App+Sale / Retu+Others clusters from tight inter-column gaps."""
    text = str(cell.get("text") or "").strip()
    if not text:
        return [cell]
    x0 = float(cell.get("x0") or 0)
    x1 = float(cell.get("x1") or x0)
    span = max(x1 - x0, 1.0)

    def _bisect(left_text: str, right_text: str) -> List[Dict[str, Any]]:
        left_w = max(len(left_text), 1)
        right_w = max(len(right_text), 1)
        mid = x0 + span * left_w / (left_w + right_w)
        left = dict(cell)
        right = dict(cell)
        left["text"] = left_text
        right["text"] = right_text
        left["x0"] = x0
        left["x1"] = mid
        right["x0"] = mid
        right["x1"] = x1
        return [left, right]

    m = _APP_SALE_CLUSTER_RE.match(text)
    if m:
        return _bisect(m.group(1), m.group(2))
    m = _RETU_OTHERS_CLUSTER_RE.match(text)
    if m:
        return _bisect(m.group(1), m.group(2))
    return [cell]


def _coalesce_sale_star_free_return_headers(
    header: List[Dict[str, Any]],
    page_width: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Sale|*|App|Sale|Free|Sale|Retu|Others → Sale*App|Sale Free|Sale Retu|Others.

    Only fires when Free + Return-fragment + Others all print beside Sale, so
    other Sale/Free grids stay unchanged.
    """
    if not _sale_star_free_return_headers_enabled() or len(header) < 5:
        return header

    expanded: List[Dict[str, Any]] = []
    for cell in header:
        if not isinstance(cell, dict):
            continue
        expanded.extend(_split_misclustered_sale_analysis_cell(dict(cell)))

    norms = [normalize_header(c.get("text")) for c in expanded]
    has_sale = any(
        n == "sale"
        or n == "sales"
        or n.startswith("sale ")
        or n.startswith("sales ")
        for n in norms
    )
    has_free = any(
        n == "free"
        or n.endswith(" free")
        or n == "sale free"
        or n == "sales free"
        for n in norms
    )
    has_ret = any(
        _SALE_RET_FRAG_RE.match(n or "")
        or bool(re.search(r"(?i)\bsale(?:s)?\s*ret", n or ""))
        for n in norms
    )
    has_others = any(n in {"other", "others"} for n in norms)
    if not (has_sale and has_free and has_ret and has_others):
        return header

    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(expanded):
        cur = dict(expanded[i])
        t = normalize_header(cur.get("text"))
        if t in {"sale", "sales"} and i + 1 < len(expanded):
            nxt = normalize_header(expanded[i + 1].get("text"))
            if nxt in {"*", "∗", "x"}:
                cur = _join_header_cell_pair(cur, expanded[i + 1])
                i += 2
                if i < len(expanded) and _SALE_STAR_APP_FRAG_RE.match(
                    normalize_header(expanded[i].get("text"))
                ):
                    cur = _join_header_cell_pair(cur, expanded[i])
                    i += 1
                out.append(cur)
                continue
            if _SALE_STAR_APP_FRAG_RE.match(nxt or ""):
                cur = _join_header_cell_pair(cur, expanded[i + 1])
                i += 2
                out.append(cur)
                continue
            if nxt in {"free", "fre"}:
                cur = _join_header_cell_pair(cur, expanded[i + 1])
                i += 2
                out.append(cur)
                continue
            if _SALE_RET_FRAG_RE.match(nxt or ""):
                cur = _join_header_cell_pair(cur, expanded[i + 1])
                i += 2
                out.append(cur)
                continue
        out.append(cur)
        i += 1

    width = float(page_width or 0) or None
    if width is None:
        for cell in out:
            xc = cell.get("x_center")
            if xc not in (None, 0, 0.0):
                mid = (float(cell.get("x0") or 0) + float(cell.get("x1") or 0)) / 2.0
                if mid and float(xc):
                    width = mid / float(xc)
                    break
    if not width or width <= 0:
        width = 1.0
    for idx, cell in enumerate(out):
        cell["col_index"] = idx
        mid = (float(cell.get("x0") or 0) + float(cell.get("x1") or 0)) / 2.0
        cell["x_center"] = mid / width

    before = [str(c.get("text") or "") for c in header]
    after = [str(c.get("text") or "") for c in out]
    if before != after:
        logger.info(
            "STOCK_PDF_SALE_STAR_FREE_RETURN_HEADERS before=%s after=%s",
            before,
            after,
        )
    return out


def _merge_split_stock_header_cells(
    header: List[Dict[str, Any]],
    page_width: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Join adjacent Op.+Stock and Stock+Value fragments into one header cell.

    Does not invent columns — only glues printed fragments that belong to one
    label so alias resolution sees Op.Stock / Stock Value.
    """
    if not _merge_split_stock_headers_enabled() or len(header) < 2:
        return header

    def _norm(cell: Dict[str, Any]) -> str:
        return normalize_header(cell.get("text"))

    def _is_op_frag(norm: str) -> bool:
        return norm in {"op", "op."} or bool(re.fullmatch(r"op\.?", norm or ""))

    def _is_stock_frag(norm: str) -> bool:
        return norm == "stock"

    def _is_stk_frag(norm: str) -> bool:
        # Cl Stk / Op Stk — abbreviated stock (not bare "stock").
        return norm in {"stk", "st", "s"}

    def _is_value_frag(norm: str) -> bool:
        return norm in {"value", "val"}

    def _is_product_frag(norm: str) -> bool:
        return norm in {"product", "product name", "item"}

    def _is_name_frag(norm: str) -> bool:
        return norm == "name"

    def _is_cl_frag(norm: str) -> bool:
        return norm in {"cl", "cl.", "cls", "clos"}

    def _is_sal_frag(norm: str) -> bool:
        return norm in {"sal", "sale", "sales"}

    def _is_opening_balance_pair(n0: str, n1: str) -> bool:
        return n0 in {"opening", "open", "opn"} and n1 in {"balance", "bal"}

    def _is_closing_balance_pair(n0: str, n1: str) -> bool:
        return n0 in {"closing", "close", "clos", "cls"} and n1 in {
            "balance",
            "bal",
        }

    # Opening/Balance can sit farther apart than Op.+Stock; still one label.
    max_gap = 8.0
    balance_gap = 48.0
    merged: List[Dict[str, Any]] = []
    i = 0
    while i < len(header):
        cur = dict(header[i])
        if i + 1 < len(header):
            nxt = header[i + 1]
            gap = float(nxt.get("x0") or 0) - float(cur.get("x1") or 0)
            n0 = _norm(cur)
            n1 = _norm(nxt)
            join = False
            label = ""
            if gap <= max_gap and _is_op_frag(n0) and _is_stock_frag(n1):
                join = True
                label = "op_stock"
            # Period Stock and Sale Report: Op|S, Cl|Stk, Sal|Val as two words.
            elif gap <= max_gap and _is_op_frag(n0) and n1 == "s":
                join = True
                label = "op_s"
            elif gap <= max_gap and _is_cl_frag(n0) and _is_stk_frag(n1):
                join = True
                label = "cl_stk"
            elif gap <= max_gap and _is_sal_frag(n0) and _is_value_frag(n1):
                join = True
                label = "sal_val"
            elif gap <= max_gap and _is_stock_frag(n0) and _is_value_frag(n1):
                join = True
                label = "stock_value"
            elif gap <= max_gap and _is_product_frag(n0) and _is_name_frag(n1):
                join = True
                label = "product_name"
            # Tally Stock Category Summary: "Opening" + "Balance" / "Closing" +
            # "Balance" print as two words. Bare "Balance" aliases to closing and
            # steals Opening's Value column.
            elif gap <= balance_gap and _is_opening_balance_pair(n0, n1):
                join = True
                label = "opening_balance"
            elif gap <= balance_gap and _is_closing_balance_pair(n0, n1):
                join = True
                label = "closing_balance"
            if join:
                cur["text"] = (
                    str(cur.get("text") or "").strip()
                    + " "
                    + str(nxt.get("text") or "").strip()
                ).strip()
                cur["x1"] = max(float(cur.get("x1") or 0), float(nxt.get("x1") or 0))
                cur["x0"] = min(
                    float(cur.get("x0") or 0), float(nxt.get("x0") or 0)
                )
                logger.info(
                    "STOCK_PDF_WORDS_MERGE_SPLIT_STOCK pair=%s text=%r",
                    label,
                    cur["text"],
                )
                i += 2
                merged.append(cur)
                continue
        merged.append(cur)
        i += 1

    width = float(page_width or 0) or None
    if width is None:
        for cell in merged:
            xc = cell.get("x_center")
            if xc not in (None, 0, 0.0):
                mid = (float(cell.get("x0") or 0) + float(cell.get("x1") or 0)) / 2.0
                if mid and float(xc):
                    width = mid / float(xc)
                    break
    if not width or width <= 0:
        width = 1.0
    for idx, cell in enumerate(merged):
        cell["col_index"] = idx
        mid = (float(cell.get("x0") or 0) + float(cell.get("x1") or 0)) / 2.0
        cell["x_center"] = mid / width
    return merged


def _merge_qualifier_subheader(
    header: List[Dict[str, Any]], next_cells: List[Dict[str, Any]]
) -> bool:
    """Glue a second header line (Free / Stock / Rate / Amt) onto the parent column.

    Only when every word on that line is a qualifier. Does not invent columns.
    """
    if not header or not next_cells or len(next_cells) > len(header):
        return False
    if not all(_is_qualifier_text(c.get("text")) for c in next_cells):
        return False
    assignments: List[Tuple[Dict[str, Any], str]] = []
    for cell in next_cells:
        x0 = float(cell.get("x0") or 0)
        x1 = float(cell.get("x1") or x0)
        xc = (x0 + x1) / 2.0
        chosen: Optional[Dict[str, Any]] = None
        for h in header:
            h0 = float(h.get("x0") or 0)
            h1 = float(h.get("x1") or h0)
            if h0 - 2 <= xc <= h1 + 2:
                chosen = h
                break
        if chosen is None:
            best_d: Optional[float] = None
            for h in header:
                h0 = float(h.get("x0") or 0)
                h1 = float(h.get("x1") or h0)
                dist = abs(xc - ((h0 + h1) / 2.0))
                if best_d is None or dist < best_d:
                    best_d = dist
                    chosen = h
            if chosen is None or best_d is None or best_d > 36:
                return False
        assignments.append((chosen, str(cell.get("text") or "").strip()))
    for host, word in assignments:
        if word and word.lower() not in str(host.get("text") or "").lower():
            host["text"] = (str(host.get("text") or "") + " " + word).strip()
    logger.info(
        "STOCK_PDF_WORDS_SUBHEADER merged=%s",
        [c.get("text") for c in header],
    )
    return True


# Billing-software ads printed under the grid (ERP package + price / chemist slogan).
# Never a SKU. Generic: does not key off a stockist or filename.
_SOFTWARE_PRICE_AD_NAME = re.compile(
    r"(?ix)"
    r"\bERP\b.{0,80}(?:Rs\.?\s*\d{3,}|\bfor\s+Chemist\b)"
    r"|(?:Rs\.?\s*\d{3,}|\bfor\s+Chemist\b).{0,80}\bERP\b"
    # "Our Software … Erp" + phone strip under OPENING|PRIMARY|SALE|CLOSING.
    r"|\bour\s+software\b.{0,80}\berp\b"
    r"|\bsoftware\b.{0,40}\berp\b.{0,80}\d{8,}"
    # "UP Govt Pharmacy Website Order! Get Your OWM Website @4,999 ..." — the
    # @price must never become qty 4999.
    r"|\bwebsite\b.{0,80}@\s*(?:Rs\.?\s*)?\d[\d,]{2,}"
    r"|\bgo\s+digital\s+with\s+marg\b"
)


def is_software_price_ad_name(name: Any) -> bool:
    """True for ERP/software price-tag rows that must not become line items."""
    text = str(name or "").strip()
    if not text:
        return False
    return bool(_SOFTWARE_PRICE_AD_NAME.search(text))


def _looks_like_legend_or_footer_header(cells: List[Dict[str, Any]]) -> bool:
    """True for DSTK legends / PURC: n SALE: n summaries that must not be headers."""
    texts = [
        str(c.get("text") or "").strip()
        for c in (cells or [])
        if isinstance(c, dict)
    ]
    texts = [t for t in texts if t]
    if not texts:
        return False
    blob = " ".join(texts)
    if re.search(
        r"Prepared\s+by|Computer\s+Generated|Does\s+Not\s+Require\s+Stamp|"
        r"Days\s+Stock\s+on|No\s+Sale\s+No\s+Stock|\bDSTK\b|"
        r"Report\s*Date\b|Page\s+\d+\s+of\s+\d+",
        blob,
        re.I,
    ):
        return True
    # Sheet summary strip: "PURC : 331488 SALE : 316204 STOCK : 486430".
    if len(re.findall(r"[A-Za-z]{2,}\s*:\s*-?\d", blob)) >= 2:
        return True
    return False


def _looks_like_near_expiry_detail_header(cells: List[Dict[str, Any]]) -> bool:
    """BATCH/MRP/EXPIRY detail tables must not beat OPENING/PURCHASE/LMS grids."""
    texts = [
        str(c.get("text") or "").strip()
        for c in (cells or [])
        if isinstance(c, dict)
    ]
    texts = [t for t in texts if t]
    if not texts:
        return False
    blob = " ".join(texts)
    has_batch = bool(re.search(r"(?i)\bbatch\b", blob))
    has_mrp_or_rate = bool(re.search(r"(?i)\bmrp\b|\bp\.?\s*rate\b|\brate\b", blob))
    has_expiry = bool(re.search(r"(?i)\bexpir", blob))
    has_opening = bool(re.search(r"(?i)\bopening\b|\bop\.?\s*qnt|\bop\.?\s*stk", blob))
    has_lms = bool(re.search(r"(?i)\blms\b", blob))
    if has_opening or has_lms:
        return False
    return has_batch and has_mrp_or_rate and has_expiry


def _header_layout_bonus(cells: List[Dict[str, Any]]) -> int:
    """Prefer movement qty grids (OPENING/PURCHASE/LMS/SALES) over batch detail."""
    texts = [
        str(c.get("text") or "").strip()
        for c in (cells or [])
        if isinstance(c, dict)
    ]
    blob = " ".join(texts)
    bonus = 0
    if re.search(r"(?i)\bopening\b", blob) and re.search(
        r"(?i)\bpurchase\b|\bpur\b|\breceipt", blob
    ):
        bonus += 3
    if re.search(r"(?i)\blms\b", blob):
        bonus += 4
    if re.search(r"(?i)\bsales?\b", blob) and re.search(r"(?i)\bclosing\b", blob):
        bonus += 2
    if _looks_like_near_expiry_detail_header(cells):
        bonus -= 10
    return bonus


def _is_nameless_money_footer_tokens(tokens: List[Dict[str, Any]]) -> bool:
    """All-numeric strip with several .xx amounts — sheet money totals, not a lot.

    Op Qty|Pur Qty|Sale Qty|Bal Qty grids print a nameless value band under the
    last SKU (e.g. ``0 57166.34 19995.03 …``). That must never LOT_CONTINUATION
    into the prior product.

    Also catches sparse Opening|In|Out|Balance|Value Grand Total continuations
    like ``1.000 7265.000 851944.720`` (3 tokens, one real money amount).
    """
    texts = [
        str(t.get("text") or "").strip()
        for t in (tokens or [])
        if isinstance(t, dict)
    ]
    texts = [t for t in texts if t]
    if len(texts) < 3:
        return False
    if any(re.search(r"[A-Za-z]", t) for t in texts):
        return False
    from services.stock_header_resolver import parse_number

    numeric = 0
    moneyish = 0
    for text in texts:
        raw = text.replace(",", "")
        if parse_number(text) is None:
            return False
        numeric += 1
        # Money footers use .xx / .xxx that are not pure qty .000 pads.
        if re.search(r"\.\d{2,}$", raw) and not re.search(r"\.0+$", raw):
            moneyish += 1
        elif re.search(r"\.\d{2}$", raw):
            moneyish += 1
    if numeric >= 4 and moneyish >= 2:
        return True
    # Grand Total value line under Balance/Value: 3 numbers, ≥1 money cell.
    return numeric >= 3 and moneyish >= 1


def _is_footer_or_total_tokens(tokens: List[Dict[str, Any]]) -> bool:
    texts = [str(t.get("text") or "").strip() for t in tokens if isinstance(t, dict)]
    if not texts:
        return True
    joined = " ".join(texts)
    if is_software_price_ad_name(joined):
        logger.info("STOCK_SOFTWARE_AD_SKIP blob=%s", joined[:80])
        return True
    if _looks_like_legend_or_footer_header(
        [{"text": t} for t in texts]
    ):
        return True
    if _is_nameless_money_footer_tokens(tokens):
        logger.info(
            "STOCK_PDF_WORDS_MONEY_FOOTER_SKIP blob=%s", joined[:60]
        )
        return True
    # Company / page / grand / group footers only. Product "Total :" rows with
    # movement numbers must stay so multi-lot sheets can fold printed totals.
    if re.search(
        r"GRAND\s+TOTAL|GROUP\s*TOTAL|PAGE\s*TOTAL|COMPANY\s*Total|Firm\s*Total|"
        r"CONTINUED|Page\s*No|"
        r"Carried\s+Over|Brought\s+Forward|"
        r"Report\s*Date\b|Page\s+\d+\s+of\s+\d+",
        joined,
        re.I,
    ):
        return True
    from services.stock_header_resolver import parse_number

    numeric = sum(1 for t in texts if parse_number(t) is not None)
    first = texts[0]
    # Bare TOTAL / GRAND TOTAL / GroupTotal is a sheet footer even when qty
    # columns are filled. Product lot totals print "Total :" (colon) and must
    # remain — except GroupTotal, which is always a money footer.
    if re.match(r"(?i)^group\s*totals?\b", first):
        logger.info("STOCK_PDF_WORDS_TOTAL_SKIP footer blob=%s", joined[:60])
        return True
    if re.match(r"^(?:GRAND\s+)?TOTAL\b", first, re.I) and ":" not in first:
        logger.info("STOCK_PDF_WORDS_TOTAL_SKIP footer blob=%s", joined[:60])
        return True
    if re.match(r"^(?:GRAND\s+)?TOTAL\b", first, re.I) and numeric < 3:
        return True
    alpha = next((t for t in texts if re.search(r"[A-Za-z]", t)), "")
    if re.match(r"(?i)^group\s*totals?\b", alpha):
        logger.info("STOCK_PDF_WORDS_TOTAL_SKIP footer blob=%s", joined[:60])
        return True
    if (
        re.match(r"^(?:GRAND\s+|PAGE\s+|SUB\s+)?TOTAL\b", alpha, re.I)
        and ":" not in alpha
    ):
        logger.info("STOCK_PDF_WORDS_TOTAL_SKIP footer blob=%s", joined[:60])
        return True
    if (
        re.match(r"^(?:GRAND\s+|PAGE\s+|SUB\s+)?TOTAL\b", alpha, re.I)
        and numeric < 3
    ):
        return True
    return False


def _is_repeated_header_tokens(
    tokens: List[Dict[str, Any]], header_cells: List[Dict[str, Any]]
) -> bool:
    """True when a data row looks like a reprinted column header."""
    if not tokens or not header_cells:
        return False
    # A printed amount means this is a value footer, not a reprinted header.
    if any(parse_number(t.get("text")) is not None for t in tokens):
        return False
    hits = sum(1 for t in tokens if _alias_hit(t.get("text")))
    has_closing = any(_is_closing_alias(t.get("text")) for t in tokens)
    return hits >= 3 and has_closing


def _header_x_centres(header_cells: List[Dict[str, Any]]) -> List[float]:
    return [
        float(c["x_center"])
        for c in header_cells
        if isinstance(c, dict) and c.get("x_center") is not None
    ]


def _headers_align(
    header_a: List[Dict[str, Any]], header_b: List[Dict[str, Any]]
) -> bool:
    """True when header B's x-centres line up with A within 0.65 × median pitch."""
    xs_a = _header_x_centres(header_a)
    xs_b = _header_x_centres(header_b)
    if len(xs_a) < 2 or len(xs_b) < 2:
        return False
    gaps = [xs_a[i + 1] - xs_a[i] for i in range(len(xs_a) - 1)]
    pitch = float(median(gaps)) if gaps else 0.1
    if pitch <= 0:
        pitch = 0.1
    tol = 0.65 * pitch
    # Compare overlapping prefix of centres (same column count preferred).
    n = min(len(xs_a), len(xs_b))
    matched = 0
    for i in range(n):
        if abs(xs_a[i] - xs_b[i]) <= tol:
            matched += 1
    return matched >= max(3, int(0.7 * n))


def _tokens_align_to_header(
    tokens: List[Dict[str, Any]], header_cells: List[Dict[str, Any]]
) -> bool:
    """True when token x's line up with header centres within 0.65 × median pitch."""
    xs_h = _header_x_centres(header_cells)
    xs_t = [
        float(t["x"])
        for t in tokens
        if isinstance(t, dict) and t.get("x") is not None
    ]
    if len(xs_h) < 2 or len(xs_t) < 2:
        return False
    gaps = [xs_h[i + 1] - xs_h[i] for i in range(len(xs_h) - 1)]
    pitch = float(median(gaps)) if gaps else 0.1
    if pitch <= 0:
        pitch = 0.1
    tol = 0.65 * pitch
    matched = 0
    for tx in xs_t:
        if any(abs(tx - hx) <= tol for hx in xs_h):
            matched += 1
    return matched >= max(2, int(0.6 * len(xs_t)))


_QTY_VALUE_CHILD_WORDS = frozenset(
    {"qty", "quantity", "qnty", "quant", "value", "val", "amt", "amount"}
)
_GROUP_LABELS = frozenset(
    {
        "opening",
        "purchase",
        "sales",
        "closing",
        "free",
        "sales_return",
        "purchase_return",
    }
)


def _group_qty_value_header_enabled() -> bool:
    """STOCK_PDF_GROUP_QTY_VALUE — pair Opening/Purchase/… with Qty/value children.

    Default ON. Set false to keep the group-label row as the only header.
    """
    return os.getenv("STOCK_PDF_GROUP_QTY_VALUE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _header_group_name(text: Any) -> Optional[str]:
    from services.stock_header_resolver import _pick_group

    norm = normalize_header(text)
    # DUMP/SCRAP sit above a QTY child and must cover that column, even when
    # the non_stock_qty alias table is flagged off.
    if norm in {"dump", "scrap", "dump qty", "scrap qty"}:
        return "non_stock_qty"
    group, _conf, _reason = _pick_group(norm)
    if group in _GROUP_LABELS or group == "non_stock_qty":
        return group
    if isinstance(group, str) and group.startswith("direct:"):
        field = group.split(":", 1)[1]
        if field.startswith("opening"):
            return "opening"
        if field.startswith("purchase"):
            return "purchase"
        if field.startswith("sales"):
            return "sales"
        if field.startswith("closing"):
            return "closing"
    return None


def _row_is_qty_value_children(cells: List[Dict[str, Any]]) -> bool:
    """Product/Rate plus repeated Qty/value, with no data numbers.

    Trailing DUMP/SCRAP labels sit on the child row of OPENING/RECEIPT/ISSUE
    grids and are not movement groups. A glued "QTY. SCRAP" cell still counts.
    """
    if not cells or len(cells) < 4:
        return False
    qty_value = 0
    for cell in cells:
        text = cell.get("text")
        if parse_number(text) is not None:
            return False
        tokens = [t for t in normalize_header(text).split() if t]
        if not tokens:
            return False
        if any(t in _QTY_VALUE_CHILD_WORDS for t in tokens):
            qty_value += 1
            leftover = [t for t in tokens if t not in _QTY_VALUE_CHILD_WORDS]
            if leftover and not all(
                t in _QTY_VALUE_CHILD_EXTRAS or t in _HEADER_LEXICON for t in leftover
            ):
                return False
            continue
        if all(t in _HEADER_LEXICON or t in _QTY_VALUE_CHILD_EXTRAS for t in tokens):
            continue
        return False
    return qty_value >= 4


def _row_is_group_labels(cells: List[Dict[str, Any]]) -> bool:
    if not cells:
        return False
    groups = 0
    for cell in cells:
        if _header_group_name(cell.get("text")):
            groups += 1
    return groups >= 2


def _parent_covering_x(
    x_center: float, parents: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Parent whose midpoint band contains this child column."""
    if not parents:
        return None
    centers = [
        (float(p.get("x0") or 0) + float(p.get("x1") or 0)) / 2.0 for p in parents
    ]
    for index, parent in enumerate(parents):
        left = float("-inf") if index == 0 else (centers[index - 1] + centers[index]) / 2.0
        right = (
            float("inf")
            if index == len(parents) - 1
            else (centers[index] + centers[index + 1]) / 2.0
        )
        if left <= x_center < right or (
            index == len(parents) - 1 and x_center >= left
        ):
            return parent
    return parents[-1]


def _left_align_text_column_centers(cells: List[Dict[str, Any]]) -> None:
    """Product is printed at the left of a wide column, not on the word centre.

    Qty/value headers sit on their numbers. A short left-aligned Product label
    would otherwise steal only the first word and drop the rest into Rate.
    """
    for index, cell in enumerate(cells[:-1]):
        if cell.get("subheader_text"):
            continue
        if normalize_header(cell.get("text")) not in {
            "product",
            "product name",
            "item",
            "item name",
            "item description",
            "description",
            "particular",
            "particulars",
        }:
            continue
        nxt = cells[index + 1]
        x0 = float(cell.get("x0") or 0)
        word_mid = (x0 + float(cell.get("x1") or x0)) / 2.0
        nxt_x0 = float(nxt.get("x0") or 0)
        if nxt_x0 <= x0 or word_mid <= 0:
            continue
        gap_mid = (x0 + nxt_x0) / 2.0
        if word_mid + 1 >= gap_mid:
            continue
        old = float(cell.get("x_center") or 0)
        if old <= 0:
            continue
        cell["x_center"] = old * (gap_mid / word_mid)


def _merge_balance_group_parents(
    parents: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Glue Opening+Balance / Closing+Balance before Qty/Rate/Value fan-out.

    Tally prints those as two words; bare Balance aliases to closing and the
    Opening Value child binds to the wrong parent.
    """
    if len(parents) < 2:
        return parents
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(parents):
        cur = dict(parents[i])
        if i + 1 < len(parents):
            nxt = parents[i + 1]
            n0 = normalize_header(cur.get("text"))
            n1 = normalize_header(nxt.get("text"))
            gap = float(nxt.get("x0") or 0) - float(cur.get("x1") or 0)
            join = False
            if gap <= 48.0 and n0 in {"opening", "open", "opn"} and n1 in {
                "balance",
                "bal",
            }:
                join = True
            elif gap <= 48.0 and n0 in {
                "closing",
                "close",
                "clos",
                "cls",
            } and n1 in {"balance", "bal"}:
                join = True
            if join:
                cur["text"] = (
                    str(cur.get("text") or "").strip()
                    + " "
                    + str(nxt.get("text") or "").strip()
                ).strip()
                cur["x0"] = min(
                    float(cur.get("x0") or 0), float(nxt.get("x0") or 0)
                )
                cur["x1"] = max(
                    float(cur.get("x1") or 0), float(nxt.get("x1") or 0)
                )
                xc0 = float(cur.get("x_center") or 0)
                xc1 = float(nxt.get("x_center") or 0)
                if xc0 or xc1:
                    cur["x_center"] = (xc0 + xc1) / 2.0
                logger.info(
                    "STOCK_PDF_GROUP_QTY_VALUE merge_balance text=%r",
                    cur["text"],
                )
                out.append(cur)
                i += 2
                continue
        out.append(cur)
        i += 1
    return out


def _pair_group_labels_with_children(
    parents: List[Dict[str, Any]], children: List[Dict[str, Any]]
) -> Optional[List[Dict[str, Any]]]:
    """One header cell per child column, labelled by the group above it."""
    parents = _merge_balance_group_parents(parents)
    group_parents = [
        p for p in parents if _header_group_name(p.get("text"))
    ]
    group_parents.sort(
        key=lambda p: (float(p.get("x0") or 0) + float(p.get("x1") or 0)) / 2.0
    )
    if len(group_parents) < 2 or not _row_is_qty_value_children(children):
        return None
    first_group_x0 = min(float(p.get("x0") or 0) for p in group_parents)
    paired: List[Dict[str, Any]] = []
    # ITEM DESCRIPTION / RATE / PACK sit on the parent row, not the QTY/VALUE row.
    for parent in sorted(parents, key=lambda c: float(c.get("x0") or 0)):
        if _header_group_name(parent.get("text")):
            continue
        if float(parent.get("x0") or 0) >= first_group_x0 - 2:
            continue
        pc = (float(parent.get("x0") or 0) + float(parent.get("x1") or 0)) / 2.0
        if any(
            abs(
                (
                    (float(c.get("x0") or 0) + float(c.get("x1") or 0)) / 2.0
                )
                - pc
            )
            < 12
            for c in children
        ):
            continue
        entry = dict(parent)
        entry["subheader_text"] = None
        entry["_group_qty_value"] = True
        paired.append(entry)
    for cell in sorted(children, key=lambda c: float(c.get("x0") or 0)):
        entry = dict(cell)
        tokens = [t for t in normalize_header(cell.get("text")).split() if t]
        qty_value_tok = next((t for t in tokens if t in _QTY_VALUE_CHILD_WORDS), None)
        if qty_value_tok:
            xc = (float(cell.get("x0") or 0) + float(cell.get("x1") or 0)) / 2.0
            parent = _parent_covering_x(xc, group_parents)
            if parent is None:
                continue
            entry["text"] = str(parent.get("text") or "")
            entry["subheader_text"] = str(cell.get("text") or "")
        else:
            entry["subheader_text"] = None
        entry["_group_qty_value"] = True
        paired.append(entry)
    if len(paired) < 4:
        return None
    for index, cell in enumerate(paired):
        cell["col_index"] = index
    _left_align_text_column_centers(paired)
    logger.info(
        "STOCK_PDF_GROUP_QTY_VALUE cols=%s",
        [
            (
                (str(c.get("text") or "") + " " + str(c.get("subheader_text") or "")).strip()
            )
            for c in paired
        ],
    )
    return paired


def _expand_group_qty_value_header(
    header: List[Dict[str, Any]],
    clustered: List[List[Dict[str, Any]]],
    best_i: int,
    already_skipped: Sequence[int],
) -> Optional[Tuple[List[Dict[str, Any]], List[int]]]:
    """Opening | Purchase | Sales above Qty | value is not one column per group."""
    if not _group_qty_value_header_enabled():
        return None
    if best_i < 0 or not header or best_i >= len(clustered):
        return None
    skipped = {int(i) for i in already_skipped}
    # Group words on this row, Qty/value on the next row.
    if best_i + 1 < len(clustered) and (best_i + 1) not in skipped:
        paired = _pair_group_labels_with_children(header, clustered[best_i + 1])
        if paired:
            return paired, [best_i + 1]
    # Qty/value won header scoring; group words are the row above.
    if best_i - 1 >= 0 and (best_i - 1) not in skipped:
        paired = _pair_group_labels_with_children(clustered[best_i - 1], header)
        if paired:
            return paired, [best_i - 1]
    return None


def _absorb_numeric_orphans_enabled() -> bool:
    """STOCK_PDF_WORDS_ABSORB_NUMERIC_ORPHANS — merge off-baseline money rows.

    Months SS Report (and similar) prints Closing Amt / Sale Value slightly
    above the Item-code baseline; 0.5*med_h y clustering leaves those numbers
    as orphan rows and drops purchase/sales/closing values. Default ON.
    Kill switch STOCK_PDF_WORDS_ABSORB_NUMERIC_ORPHANS=false.
    """
    return os.getenv(
        "STOCK_PDF_WORDS_ABSORB_NUMERIC_ORPHANS", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_NUMERIC_ORPHAN_TOKEN_RE = re.compile(
    r"^[+-]?\d{1,3}(?:,\d{2,3})*(?:\.\d+)?$|^[+-]?\d+(?:\.\d+)?$|^[+-]?\d+,\d{2}$"
)
# Catalogue-style codes only — bare 4–8 digit amounts are money, not SKUs.
_PRODUCT_CODEISH_RE = re.compile(
    r"^(?:S[O0]\d{4,}|PROD\d+|[A-Z]{2,4}\d{4,})$", re.I
)


def _row_anchor_top(row: Sequence[Dict[str, Any]]) -> float:
    tops = [float(w.get("top") or 0) for w in row if isinstance(w, dict)]
    return float(median(tops)) if tops else 0.0


def _row_is_numeric_orphan(row: Sequence[Dict[str, Any]]) -> bool:
    """True when a y-cluster is mostly money/qty with no product code/name."""
    texts = [
        decode_pdf_pseudo_digits(str(w.get("text") or "")).strip()
        for w in row
        if isinstance(w, dict)
    ]
    texts = [t for t in texts if t]
    if not texts:
        return False
    if any(_PRODUCT_CODEISH_RE.fullmatch(t) for t in texts):
        return False
    alpha = [t for t in texts if re.search(r"[A-Za-z]{3,}", t)]
    if alpha:
        return False
    nums = [t for t in texts if _NUMERIC_ORPHAN_TOKEN_RE.fullmatch(t)]
    return len(nums) >= 1 and len(nums) >= max(1, len(texts) - 1)


def _row_has_product_anchor(row: Sequence[Dict[str, Any]]) -> bool:
    texts = [
        decode_pdf_pseudo_digits(str(w.get("text") or "")).strip()
        for w in row
        if isinstance(w, dict)
    ]
    if any(_PRODUCT_CODEISH_RE.fullmatch(t) for t in texts if t):
        return True
    return any(re.search(r"[A-Za-z]{3,}", t) for t in texts if t)


def _rows_x_overlap(a: Sequence[Dict[str, Any]], b: Sequence[Dict[str, Any]]) -> bool:
    """True if any pair of tokens shares a horizontal centre band."""
    for wa in a:
        if not isinstance(wa, dict):
            continue
        a0 = float(wa.get("x0") or 0)
        a1 = float(wa.get("x1") or a0)
        if a1 <= a0:
            a1 = a0 + 1.0
        for wb in b:
            if not isinstance(wb, dict):
                continue
            b0 = float(wb.get("x0") or 0)
            b1 = float(wb.get("x1") or b0)
            if b1 <= b0:
                b1 = b0 + 1.0
            # Overlap if intervals intersect by more than a thin edge.
            overlap = min(a1, b1) - max(a0, b0)
            if overlap > 2.0:
                return True
    return False


def _absorb_numeric_orphan_rows(
    rows: List[List[Dict[str, Any]]],
    *,
    med_h: float,
) -> List[List[Dict[str, Any]]]:
    """Fold pure-number y-fragments into the nearest product row."""
    if not _absorb_numeric_orphans_enabled() or len(rows) < 2:
        return rows
    limit = max(float(med_h or 8.0) * 1.25, 4.0)
    out: List[List[Dict[str, Any]]] = []
    i = 0
    absorbed = 0
    while i < len(rows):
        row = rows[i]
        if not _row_is_numeric_orphan(row):
            out.append(row)
            i += 1
            continue
        # Prefer the next product row (money often prints slightly above codes),
        # else the previous one.
        target_idx: Optional[int] = None
        target_dist = limit + 1.0
        orphan_top = _row_anchor_top(row)
        # Look ahead in remaining source rows / already-emitted out.
        if i + 1 < len(rows) and _row_has_product_anchor(rows[i + 1]):
            dist = abs(_row_anchor_top(rows[i + 1]) - orphan_top)
            if dist <= limit and not _rows_x_overlap(row, rows[i + 1]):
                target_idx = -1  # merge into next when we reach it
                target_dist = dist
        if out and _row_has_product_anchor(out[-1]):
            dist = abs(_row_anchor_top(out[-1]) - orphan_top)
            if dist <= limit and dist < target_dist and not _rows_x_overlap(
                row, out[-1]
            ):
                out[-1].extend(row)
                absorbed += 1
                logger.info(
                    "STOCK_PDF_WORDS_ABSORB_NUMERIC_ORPHANS into=prev n=%s dist=%.2f",
                    len(row),
                    dist,
                )
                i += 1
                continue
        if target_idx == -1:
            # Defer: prepend orphan into the next product row.
            nxt = list(rows[i + 1])
            nxt = list(row) + nxt
            rows[i + 1] = nxt
            absorbed += 1
            logger.info(
                "STOCK_PDF_WORDS_ABSORB_NUMERIC_ORPHANS into=next n=%s dist=%.2f",
                len(row),
                target_dist,
            )
            i += 1
            continue
        out.append(row)
        i += 1
    if absorbed:
        logger.info(
            "STOCK_PDF_WORDS_ABSORB_NUMERIC_ORPHANS merged=%s rows_in=%s rows_out=%s",
            absorbed,
            len(rows),
            len(out),
        )
    return out


def _extract_pdf_page_rows(
    page: Any,
    *,
    page_width: Optional[float] = None,
) -> Dict[str, Any]:
    """Single-page words → optional header_cells + raw row token lists."""
    _clear_pdf_page_header_caches()
    try:
        words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
    except Exception:
        words = []
    if not words:
        return {"header_cells": [], "all_rows": [], "header_row_index": -1}

    width = float(page_width or getattr(page, "width", None) or 1.0)
    if width <= 0:
        width = 1.0

    heights = [float(w.get("bottom", 0) - w.get("top", 0)) for w in words]
    med_h = float(median(heights)) if heights else 8.0
    y_tol = 0.5 * med_h

    ordered = sorted(
        words, key=lambda w: (float(w.get("top") or 0), float(w.get("x0") or 0))
    )
    rows: List[List[Dict[str, Any]]] = []
    for w in ordered:
        top = float(w.get("top") or 0)
        if rows:
            prev_top = float(rows[-1][0].get("top") or 0)
            if abs(top - prev_top) <= y_tol:
                rows[-1].append(w)
                continue
        rows.append([w])

    rows = _absorb_numeric_orphan_rows(rows, med_h=med_h)

    def _cluster_row(row_words: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        row_words = sorted(row_words, key=lambda w: float(w.get("x0") or 0))
        # Expand pipe-ruled fragments so "1884.14|05/2029|" becomes two cells.
        _num_or_date = re.compile(r"^[\d.,/\-]+$")
        expanded: List[Dict[str, Any]] = []
        for w in row_words:
            text = decode_pdf_pseudo_digits(str(w.get("text") or "")).strip()
            if not text:
                continue
            x0 = float(w.get("x0") or 0)
            x1 = float(w.get("x1") or x0)
            if "|" not in text:
                expanded.extend(_unglue_header_parts(text, x0, x1))
                continue
            parts = [p.strip() for p in text.split("|")]
            parts = [p for p in parts if p]
            if not parts:
                continue
            span = max(x1 - x0, 1.0)
            for i, part in enumerate(parts):
                left = x0 + span * i / len(parts)
                right = x0 + span * (i + 1) / len(parts)
                expanded.append(
                    {
                        "text": part,
                        "x0": left,
                        "x1": right,
                        "pipe_split": True,
                    }
                )
        row_words = expanded
        inter: List[float] = []
        for i in range(1, len(row_words)):
            g = float(row_words[i].get("x0") or 0) - float(
                row_words[i - 1].get("x1") or 0
            )
            if g >= 0:
                inter.append(g)
        med_gap = float(median(inter)) if inter else med_h
        gap = max(1.0, 0.35 * med_gap)
        cells: List[Dict[str, Any]] = []
        for w in row_words:
            x0 = float(w.get("x0") or 0)
            x1 = float(w.get("x1") or x0)
            text = str(w.get("text") or "").strip()
            pipe_split = bool(w.get("pipe_split"))
            if not text or text == "|":
                continue
            uid = w.get("unglue_id")
            if cells and x0 - float(cells[-1]["x1"]) <= gap:
                prev_text = cells[-1]["text"]
                # Split QtyLM/FreeSales pieces share a boundary; do not rejoin them.
                if uid and cells[-1].get("unglue_id") == uid:
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                            "unglue_id": uid,
                        }
                    )
                    continue
                # Keep distinct header aliases apart (Op.Value vs Expiry).
                # SALE+RETURN stays one column: RETURN is a qualifier of SALE.
                if _alias_hit(prev_text) and _alias_hit(text):
                    from services.stock_header_resolver import (
                        _direct_value_field,
                        _pick_group,
                    )

                    g_prev, _, _ = _pick_group(normalize_header(prev_text))
                    g_new, _, _ = _pick_group(normalize_header(text))
                    combined_value = _direct_value_field(
                        normalize_header(f"{prev_text} {text}")
                    )
                    if combined_value:
                        logger.info(
                            "STOCK_PDF_HEADER_VALUE_LABEL glued %r + %r -> %s",
                            prev_text,
                            text,
                            combined_value,
                        )
                    # FREE|OTHERS are distinct movement columns; OTHERS is a
                    # qualifier of REPLACE, never of FREE.
                    keep_free_others = (
                        g_prev == "free"
                        and g_new == "others"
                        and normalize_header(text) == "others"
                    )
                    # SALE is a same-row qualifier only for TOTAL+SALES merges.
                    # OPENING|PRIMARY|SALE|CLOSING qty bands must stay apart.
                    keep_movement_sale = g_prev in {
                        "opening",
                        "purchase",
                        "closing",
                        "sales_return",
                        "purchase_return",
                    } and g_new == "sales"
                    if (
                        g_prev
                        and g_new
                        and g_prev != g_new
                        and (
                            not _is_same_row_qualifier(text)
                            or keep_free_others
                            or keep_movement_sale
                        )
                        and not combined_value
                    ):
                        if keep_free_others:
                            logger.info(
                                "STOCK_PDF_HEADER_KEEP_FREE_OTHERS left=%r right=%r",
                                prev_text,
                                text,
                            )
                        if keep_movement_sale:
                            logger.info(
                                "STOCK_PDF_HEADER_KEEP_MOVEMENT_SALE left=%r right=%r",
                                prev_text,
                                text,
                            )
                        cells.append(
                            {
                                "text": text,
                                "x0": x0,
                                "x1": x1,
                                "pipe_split": pipe_split,
                            }
                        )
                        continue
                # Keep QUANT vs VALUE (and qty vs amount) as separate columns.
                if _qty_value_child_conflict(prev_text, text):
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                        }
                    )
                    continue
                # Qty and its neighbouring value are two cells, not "51 10689.52".
                if (
                    parse_number(prev_text) is not None
                    and parse_number(text) is not None
                ):
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                        }
                    )
                    continue
                # Closing qty and the expiry date beside it are two cells.
                if (
                    _right_align_qty_enabled()
                    and parse_number(prev_text) is not None
                    and _EXPIRY_DATE_TOKEN_RE.fullmatch(text)
                ):
                    logger.info(
                        "STOCK_PDF_RIGHT_ALIGN_QTY split_date left=%r right=%r",
                        prev_text,
                        text,
                    )
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                        }
                    )
                    continue
                # Pack size after the product name is the packing column.
                if (
                    _right_align_qty_enabled()
                    and _looks_like_unit_pack(text)
                    and re.search(r"[A-Za-z]", prev_text)
                    and not _looks_like_unit_pack(prev_text)
                ):
                    logger.debug(
                        "STOCK_PDF_RIGHT_ALIGN_QTY split_pack left=%r right=%r",
                        prev_text,
                        text,
                    )
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                        }
                    )
                    continue
                # Qty and neighbouring box-pack are two cells, not "89 100x60'S".
                if _qty_and_pack_cluster_split(prev_text, text):
                    logger.info(
                        "STOCK_PDF_SPLIT_QTY_PACK_CLUSTER left=%r right=%r",
                        prev_text,
                        text,
                    )
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                        }
                    )
                    continue
                # Rate-column OCR mash (3109M5L.80) must not glue onto product.
                if _product_and_rate_garbage_cluster_split(prev_text, text):
                    logger.info(
                        "STOCK_PDF_SPLIT_RATE_COLUMN_GARBAGE left=%r right=%r",
                        prev_text,
                        text,
                    )
                    cells.append(
                        {
                            "text": text,
                            "x0": x0,
                            "x1": x1,
                            "pipe_split": pipe_split,
                        }
                    )
                    continue
                # Do not re-glue value|expiry fragments from a pipe-ruled cell.
                if cells[-1].get("pipe_split") or pipe_split:
                    if _num_or_date.match(prev_text) and _num_or_date.match(text):
                        cells.append(
                            {
                                "text": text,
                                "x0": x0,
                                "x1": x1,
                                "pipe_split": pipe_split,
                            }
                        )
                        continue
                cells[-1]["text"] = (prev_text + " " + text).strip()
                cells[-1]["x1"] = max(float(cells[-1]["x1"]), x1)
                cells[-1]["pipe_split"] = cells[-1].get("pipe_split") or pipe_split
            else:
                cells.append(
                    {
                        "text": text,
                        "x0": x0,
                        "x1": x1,
                        "pipe_split": pipe_split,
                        "unglue_id": uid,
                    }
                )
        out: List[Dict[str, Any]] = []
        for idx, c in enumerate(cells):
            xc = (float(c["x0"]) + float(c["x1"])) / 2.0
            out.append(
                {
                    "text": c["text"],
                    "col_index": idx,
                    "x_center": xc / width,
                    "subheader_text": None,
                    "x0": c["x0"],
                    "x1": c["x1"],
                }
            )
        return out

    def _looks_like_value_summary_header(cells: List[Dict[str, Any]]) -> bool:
        """Footer 'Value-> OB :… Purchase :…' must not beat the real column header."""
        blob = " ".join(str(c.get("text") or "") for c in cells)
        if re.search(r"Value\s*->|Qnt\s*->", blob, re.I):
            return True
        # Days-stock legend / prepared-by footer: "Sale"/"Stock" words score as
        # qty headers and steal the real table header on continuation pages.
        if re.search(
            r"(?i)\bDSTK\b|Days\s+Stock\s+on|No\s+Sale\s+No\s+Stock|"
            r"Prepared\s+by|Computer\s+Generated\s+Report",
            blob,
        ):
            return True
        # Totals strip "PURC : 331488 SALE : 316204 STOCK : …" is not a header.
        if (
            re.search(r"(?i)\bPURC\s*:", blob)
            and re.search(r"(?i)\bSALE\s*:", blob)
            and re.search(r"(?i)\bSTOCK\s*:", blob)
        ):
            return True
        colon_amts = sum(
            1
            for c in cells
            if re.match(r"^:\s*\d", str(c.get("text") or "").strip())
        )
        return colon_amts >= 2

    clustered = [_cluster_row(rw) for rw in rows]
    best_i = -1
    best_hits = 0
    best_header: List[Dict[str, Any]] = []
    # Scan the whole page — continuation pages put the only false "header"
    # (Value-> OB/Purchase/Sale) after the product rows.
    for i, cells in enumerate(clustered):
        if _looks_like_value_summary_header(cells):
            continue
        if _looks_like_legend_or_footer_header(cells):
            continue
        # Near-expiry BATCH/MRP/EXPIRY detail is a secondary table — never the
        # primary header when an OPENING/PURCHASE/LMS movement grid is present.
        if _looks_like_near_expiry_detail_header(cells):
            logger.info(
                "STOCK_PDF_SKIP_NEAR_EXPIRY_DETAIL_HEADER row=%s blob=%s",
                i,
                " ".join(str(c.get("text") or "") for c in cells)[:80],
            )
            continue
        hits, has_closing = _score_header_cells(cells)
        hits = hits + _header_layout_bonus(cells)
        left_half = (
            _split_column_pages_enabled()
            and hits >= 3
            and _header_has_group(cells, "product_name")
            and _header_has_group(cells, "opening")
        )
        if hits >= 3 and (has_closing or left_half) and hits > best_hits:
            best_hits = hits
            best_i = i
            best_header = cells

    if best_header:
        _glue_adjacent_qualifier_cells(best_header)

    skip_row_indexes: List[int] = []
    absorbed = _absorb_nearby_header_rows(
        best_header, clustered, rows, best_i, med_h
    )
    skip_row_indexes.extend(absorbed)
    if (
        not absorbed
        and best_i >= 0
        and best_i + 1 < len(clustered)
        and _merge_qualifier_subheader(best_header, clustered[best_i + 1])
    ):
        skip_row_indexes.append(best_i + 1)

    if best_header:
        best_header = _merge_split_stock_header_cells(best_header, width)
        best_header = _coalesce_sale_star_free_return_headers(
            best_header, width
        )

    group_qty_value = False
    expanded = _expand_group_qty_value_header(
        best_header, clustered, best_i, skip_row_indexes
    )
    if expanded:
        best_header, extra_skips = expanded
        skip_row_indexes.extend(extra_skips)
        group_qty_value = True

    all_token_rows: List[List[Dict[str, Any]]] = []
    for cells in clustered:
        tokens = [
            {
                "text": c["text"],
                "col_index": c["col_index"],
                "x": c["x_center"],
                "x0": c.get("x0"),
                "x1": c.get("x1"),
            }
            for c in cells
        ]
        if tokens:
            all_token_rows.append(tokens)

    return {
        "header_cells": best_header,
        "header_row_index": best_i,
        "all_rows": all_token_rows,
        "skip_row_indexes": skip_row_indexes,
        "clustered_headers": clustered,
        "group_qty_value_header": group_qty_value,
    }


_UNLABELLED_TRAIL_NUM_RE = re.compile(
    r"^-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$"
)


def _append_unlabelled_closing_value_header(
    header_cells: Sequence[Dict[str, Any]],
    candidate_rows: Sequence[Sequence[Dict[str, Any]]],
    *,
    page: Any,
    page_width: Optional[float],
) -> List[Dict[str, Any]]:
    """Infer an unlabelled trailing Closing Value column right of Sales Amount.

    Some ERP PDFs (e.g. Himalaya/Zandra stock statements) draw the table grid
    and values for Closing Value immediately right of Sales Amount while leaving
    its column header box blank. When Sales Amount already receives its own
    values and a single tightly aligned numeric column appears strictly to its
    right across the body rows, append a synthetic Closing Value header cell so
    both Sales Amount and Closing Value map cleanly.
    """
    hdrs = [dict(h) for h in header_cells if isinstance(h, dict)]
    if len(hdrs) < 5 or len(candidate_rows) < 4:
        return hdrs
    last_hdr = hdrs[-1]
    try:
        last_x0 = float(last_hdr.get("x0"))
        last_x1 = float(last_hdr.get("x1"))
        last_xc = float(last_hdr.get("x_center"))
    except (TypeError, ValueError):
        return hdrs
    if last_x1 <= last_x0:
        return hdrs

    ready = resolver_ready(hdrs)
    cols = ready.get("columns") or []
    if len(cols) != len(hdrs):
        return hdrs
    canons = {str(c.get("canonical") or "") for c in cols}
    last_canon = str((cols[-1] or {}).get("canonical") or "")
    if (
        "closing_qty" not in canons
        or "sales_value" not in canons
        or "closing_value" in canons
        or last_canon != "sales_value"
    ):
        return hdrs

    pw = float(page_width or getattr(page, "width", 0.0) or 0.0)
    if pw <= 0.0 and last_xc > 0.0:
        pw = ((last_x0 + last_x1) * 0.5) / last_xc
    if pw <= 0.0:
        return hdrs

    body_rows = [
        [t for t in row if isinstance(t, dict)]
        for row in candidate_rows
        if len(row) >= 4
    ]
    if len(body_rows) < 4:
        return hdrs

    left_hits = 0
    right_tokens: List[Dict[str, Any]] = []
    non_num_right = 0
    for row in body_rows:
        has_left = False
        row_right: List[Dict[str, Any]] = []
        for tok in row:
            txt = str(tok.get("text") or "").strip()
            try:
                tx0 = float(tok.get("x0"))
                tx1 = float(tok.get("x1"))
            except (TypeError, ValueError):
                continue
            is_num = bool(_UNLABELLED_TRAIL_NUM_RE.fullmatch(txt))
            if is_num and tx0 <= last_x1 + 12.0 and tx1 >= last_x0 - 12.0:
                has_left = True
            elif tx0 > last_x1 + 15.0:
                if is_num:
                    row_right.append(tok)
                elif txt:
                    non_num_right += 1
        if has_left:
            left_hits += 1
        if len(row_right) == 1:
            right_tokens.append(row_right[0])
        elif len(row_right) > 1:
            return hdrs

    min_rows = max(4, int(len(body_rows) * 0.5))
    if (
        left_hits < min_rows
        or len(right_tokens) < min_rows
        or non_num_right > max(1, int(len(right_tokens) * 0.1))
    ):
        return hdrs

    x0s = [float(t["x0"]) for t in right_tokens]
    x1s = [float(t["x1"]) for t in right_tokens]
    xs = [float(t.get("x", ((float(t["x0"]) + float(t["x1"])) * 0.5) / pw)) for t in right_tokens]
    if (
        (max(x1s) - min(x1s) > 15.0)
        and (max(x0s) - min(x0s) > 15.0)
        and (max(xs) - min(xs) > 0.04)
    ):
        return hdrs

    hdr_x0 = min(x0s)
    hdr_x1 = max(x1s)
    hdr_xc = ((hdr_x0 + hdr_x1) * 0.5) / pw
    hdrs.append(
        {
            "text": "Closing Value",
            "col_index": len(hdrs),
            "x_center": hdr_xc,
            "subheader_text": None,
            "x0": hdr_x0,
            "x1": hdr_x1,
        }
    )
    logger.info(
        "STOCK_PDF_INFER_TRAILING_CLOSING_VALUE x0=%.1f x1=%.1f x_center=%.3f rows=%d",
        hdr_x0,
        hdr_x1,
        hdr_xc,
        len(right_tokens),
    )
    return hdrs


# Lines above a repeated header that are never product rows: dates (ledger /
# invoice lines), letterhead (phone, GST, DL, PIN), carried-forward balances.
_PRE_HEADER_NON_PRODUCT = re.compile(
    r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}"
    r"|\b(?:GSTIN|GST\s*No|D\.?\s*L\.?\s*No|Ph(?:one)?|Mob(?:ile)?|Tel|E-?mail|PIN)\b"
    r"|-\s*\d{6}\b"
    r"|^\s*(?:B\s*/\s*F|C\s*/\s*F|Bal\.?\s*b/?f|Brought\s+Forward|Carried\s+Forward)\b"
    r"|\b(?:INVOICE|SUPPLIER|PURCHASE\s+DETAIL)\b",
    re.I,
)


def from_pdf_words(
    page_or_pdf: Any,
    *,
    page_width: Optional[float] = None,
) -> Dict[str, Any]:
    """pdfplumber words → header_cells + data row tokens.

    Accepts a single page or a pdf-like object with ``.pages``. Multi-page:
    resolve header on the first page that has one; later pages without a
    header reuse it when column x-centres line up within 0.65 × median pitch.
    A page whose header differs is resolved on its own. A page with no header
    and no match yields STRUCTURAL_ERROR-tagged rows.
    """
    pages: List[Any]
    if hasattr(page_or_pdf, "pages"):
        pages = list(page_or_pdf.pages or [])
    elif isinstance(page_or_pdf, (list, tuple)):
        pages = list(page_or_pdf)
    else:
        pages = [page_or_pdf]

    if not pages:
        return {
            "header_cells": [],
            "data_rows": [],
            "pages_total": 0,
            "pages_resolved": 0,
            "page_results": [],
        }

    carried_header: Optional[List[Dict[str, Any]]] = None
    primary_header: List[Dict[str, Any]] = []
    combined_rows: List[List[Dict[str, Any]]] = []
    page_results: List[Dict[str, Any]] = []
    pages_resolved = 0

    import time as _time

    _words_t0 = _time.monotonic()
    for page_index, page in enumerate(pages):
        _page_t0 = _time.monotonic()
        extracted = _extract_pdf_page_rows(page, page_width=page_width)
        local_header = extracted.get("header_cells") or []
        local_group_header = bool(extracted.get("group_qty_value_header"))
        header_idx = int(extracted.get("header_row_index") or -1)
        all_rows = list(extracted.get("all_rows") or [])
        logger.info(
            "STOCK_PDF_WORDS_PAGE_EXTRACT page=%s header_cells=%s "
            "rows=%s header_row=%s elapsed_ms=%s",
            page_index,
            len(local_header),
            len(all_rows),
            header_idx,
            int((_time.monotonic() - _page_t0) * 1000),
        )
        data_start = header_idx + 1 if header_idx >= 0 else 0
        skip_rows = {
            int(i) for i in (extracted.get("skip_row_indexes") or [])
        }
        candidate_rows = [
            row
            for i, row in enumerate(all_rows)
            if i not in skip_rows and (header_idx < 0 or i >= data_start)
        ]
        # Continuation rows printed ABOVE a repeated header (previous section
        # runs onto the next page, then the header repeats for the next block).
        # Keep them when this page's header matches the carried one and each row
        # lines up with that header's columns; otherwise they were dropped as
        # preamble (page-2 PILEX rows above the ZEAL block header).
        if (
            header_idx > 0
            and carried_header
            and local_header
            and _headers_align(carried_header, local_header)
        ):
            lead = [
                row
                for i, row in enumerate(all_rows[:header_idx])
                if i not in skip_rows
                and row
                and not _is_footer_or_total_tokens(row)
                and not _is_repeated_header_tokens(row, carried_header)
                and _tokens_align_to_header(row, carried_header)
                # Starts with a product-like name (letters), and is not a
                # letterhead / ledger / carried-forward line.
                and re.match(r"[A-Za-z]", str(row[0].get("text") or "").strip())
                and not _PRE_HEADER_NON_PRODUCT.search(
                    " ".join(str(t.get("text") or "") for t in row)
                )
                # Product rows print >=2 qty cells (numbers or dashes);
                # letterhead / report-title lines do not.
                and sum(
                    1
                    for t in row
                    if re.fullmatch(
                        r"-+|-?[\d,]+(?:\.\d+)?",
                        str(t.get("text") or "").strip(),
                    )
                )
                >= 2
            ]
            if lead:
                logger.info(
                    "STOCK_PDF_WORDS_PRE_HEADER_CONTINUATION page=%s rows=%s",
                    page_index,
                    len(lead),
                )
                candidate_rows = lead + candidate_rows

        page_header: List[Dict[str, Any]] = []
        resolved = False
        structural = False

        if local_header and carried_header and _looks_like_legend_or_footer_header(
            local_header
        ):
            # DSTK / PURC:n SALE:n legends must not replace a carried stock header.
            local_header = []
            logger.info(
                "STOCK_PDF_WORDS_SKIP_LEGEND_HEADER page=%s",
                page_index,
            )

        if local_header:
            local_header = _append_unlabelled_closing_value_header(
                local_header,
                candidate_rows,
                page=page,
                page_width=page_width,
            )

        if local_header:
            if carried_header and _headers_align(carried_header, local_header):
                page_header = carried_header
                resolved = True
            elif carried_header and not _headers_align(carried_header, local_header):
                # Different header → resolve on its own.
                page_header = local_header
                carried_header = local_header
                resolved = True
            else:
                page_header = local_header
                carried_header = local_header
                resolved = True
            if not primary_header:
                primary_header = page_header
        elif carried_header:
            # No header on this page — carry over when columns line up.
            probe = next(
                (
                    r
                    for r in candidate_rows
                    if r
                    and not _is_footer_or_total_tokens(r)
                    and not _is_repeated_header_tokens(r, carried_header)
                ),
                None,
            )
            if probe is not None and _tokens_align_to_header(probe, carried_header):
                page_header = carried_header
                resolved = True
            else:
                structural = True
        else:
            structural = True

        page_data: List[List[Dict[str, Any]]] = []
        for tokens in candidate_rows:
            if not tokens:
                continue
            if page_header and _is_repeated_header_tokens(tokens, page_header):
                continue
            if _is_footer_or_total_tokens(tokens):
                if not (
                    _footer_totals_enabled() and _sheet_total_row_kind(tokens)
                ):
                    continue
            if structural:
                # Tag so the resolver path can mark STRUCTURAL_ERROR.
                tagged = [dict(t) for t in tokens]
                if tagged:
                    tagged[0] = dict(tagged[0])
                    tagged[0]["_structural"] = True
                page_data.append(tagged)
            else:
                page_data.append(tokens)

        if page_header and page_data:
            _snap_right_aligned_qty_tokens(page_header, page_data)
        if resolved:
            pages_resolved += 1
        combined_rows.extend(page_data)
        page_results.append(
            {
                "page_index": page_index,
                "header_cells": page_header,
                "data_rows": page_data,
                "resolved": resolved,
                "structural": structural,
                "group_qty_value_header": bool(
                    local_group_header
                    or any(
                        isinstance(c, dict) and c.get("_group_qty_value")
                        for c in page_header
                    )
                ),
            }
        )
        # pdfplumber sometimes replays page-0 words onto later pages. Stop
        # early so the caller can fall back to fitz without paying for every
        # cloned page extract.
        if (
            page_index >= 1
            and _plumber_drop_clone_pages_enabled()
            and pdf_built_has_clone_pages({"page_results": page_results})
        ):
            logger.info(
                "STOCK_PDF_WORDS_ABORT_CLONE at_page=%s pages_total=%s",
                page_index,
                len(pages),
            )
            break

    if _split_column_pages_enabled():
        page_results = _stitch_split_column_pages(page_results)
        combined_rows = []
        pages_resolved = 0
        primary_header = []
        for page in page_results:
            combined_rows.extend(page.get("data_rows") or [])
            if page.get("resolved"):
                pages_resolved += 1
            if not primary_header and page.get("header_cells"):
                primary_header = list(page.get("header_cells") or [])

    logger.info(
        "STOCK_PDF_WORDS_FROM_PDF pages=%s resolved=%s data_rows=%s "
        "elapsed_ms=%s",
        len(pages),
        pages_resolved,
        len(combined_rows),
        int((_time.monotonic() - _words_t0) * 1000),
    )
    return {
        "header_cells": primary_header,
        "data_rows": combined_rows,
        "pages_total": len(pages),
        "pages_resolved": pages_resolved,
        "page_results": page_results,
    }


def from_docx_table(table: Any) -> Dict[str, Any]:
    """DOCX table → header_cells + data rows, honouring gridSpan / vMerge."""
    rows_raw: List[List[Any]] = []
    try:
        for row in table.rows:
            cells_out: List[Any] = []
            seen_tc = set()
            for cell in row.cells:
                # python-docx: merged cells repeat the same _tc for each grid slot.
                # Prefer gridSpan expansion; skip repeats so columns do not double.
                tc_id = id(getattr(cell, "_tc", cell))
                if tc_id in seen_tc:
                    continue
                seen_tc.add(tc_id)
                text = (cell.text or "").replace("\n", " ").strip()
                span = 1
                try:
                    tc = cell._tc
                    tcPr = getattr(tc, "tcPr", None)
                    gridSpan = getattr(tcPr, "gridSpan", None) if tcPr is not None else None
                    if gridSpan is not None and getattr(gridSpan, "val", None):
                        span = int(gridSpan.val)
                except Exception:
                    span = 1
                cells_out.append(text)
                for _ in range(max(span, 1) - 1):
                    cells_out.append("")  # expand span so columns don't shift
            rows_raw.append(cells_out)
    except Exception:
        return {"header_cells": [], "data_rows": []}

    blocks = from_sheet(rows_raw)
    if not blocks:
        return {"header_cells": [], "data_rows": []}
    block = blocks[0]
    # Convert data_rows (list of cell values) to token lists by col_index.
    token_rows: List[List[Dict[str, Any]]] = []
    for row in block.get("data_rows") or []:
        tokens: List[Dict[str, Any]] = []
        for idx, cell in enumerate(row):
            text = _cell_text(cell)
            if text == "":
                continue
            tokens.append({"text": text, "col_index": idx, "x": float(idx)})
        if tokens:
            token_rows.append(tokens)
    return {
        "header_cells": block.get("header_cells") or [],
        "data_rows": token_rows,
        "header_row_index": block.get("header_row_index"),
    }


def sheet_data_rows_to_tokens(
    data_rows: List[List[Any]],
) -> List[List[Dict[str, Any]]]:
    """Convert raw sheet value rows into assign_cells token lists."""
    out: List[List[Dict[str, Any]]] = []
    for row in data_rows:
        tokens: List[Dict[str, Any]] = []
        for idx, cell in enumerate(row if isinstance(row, list) else []):
            # Preserve formula strings (openpyxl cell objects may arrive as dict).
            if isinstance(cell, dict) and "formula" in cell:
                text = cell.get("value")
                tok: Dict[str, Any] = {
                    "text": "" if text is None else str(text),
                    "col_index": idx,
                    "x": float(idx),
                }
                if text is None and cell.get("formula"):
                    tok["formula"] = cell["formula"]
                    tok["text"] = None
                tokens.append(tok)
                continue
            if cell is None or cell == "":
                continue
            tokens.append({"text": str(cell), "col_index": idx, "x": float(idx)})
        if tokens:
            out.append(tokens)
    return out


def resolver_ready(header_cells: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Run resolve_columns; return {resolved, columns, errors}."""
    if not header_cells:
        return {"resolved": False, "columns": [], "errors": ["NO_HEADER"]}
    # Merge SL+/Iss before resolve so col_index geometry stays aligned.
    merged_headers = _merge_sl_iss_header_cells(header_cells)
    resolved = resolve_columns(merged_headers)
    columns = list(resolved.get("columns") or [])
    # Preserve geometry from the (merged) builder so assign_cells can use x centres.
    by_idx = {
        int(h.get("col_index") or 0): h
        for h in merged_headers
        if isinstance(h, dict)
    }
    for col in columns:
        if not isinstance(col, dict):
            continue
        src = by_idx.get(int(col.get("col_index") or 0))
        if src is not None and src.get("x_center") is not None and col.get("x_center") is None:
            col["x_center"] = src["x_center"]
    # Position-aware AMOUNT-I / AMOUNT-II correction.
    # Alias table maps AMOUNT-I→sales_value, AMOUNT-II→closing_value assuming
    # SALE|AMOUNT-I|CL.STOCK|AMOUNT-II layout.  When the PDF prints them in
    # the reversed order (SALE|AMOUNT-II|CL.STOCK|AMOUNT-I), swap the
    # canonicals so the rate-swap heuristic sees correct values.
    _sale_idx = _cls_idx = _sv_idx = _cv_idx = None
    _sv_col = _cv_col = None
    for _c in columns:
        _cn = str(_c.get("canonical") or "")
        _ci = int(_c.get("col_index", -1))
        if _cn == "sales_qty":
            _sale_idx = _ci
        elif _cn == "closing_qty":
            _cls_idx = _ci
        elif _cn == "sales_value":
            _sv_idx = _ci
            _sv_col = _c
        elif _cn == "closing_value":
            _cv_idx = _ci
            _cv_col = _c
    if (
        _sale_idx is not None
        and _cls_idx is not None
        and _sv_idx is not None
        and _cv_idx is not None
        and _sv_col is not None
        and _cv_col is not None
        and _sale_idx < _cls_idx
    ):
        sv_between_sale_cls = _sale_idx < _sv_idx < _cls_idx
        cv_between_sale_cls = _sale_idx < _cv_idx < _cls_idx
        sv_after_cls = _sv_idx > _cls_idx
        cv_after_cls = _cv_idx > _cls_idx

        def _amount_pair_kind(col: Dict[str, Any]) -> str:
            norm = normalize_header(col.get("header_text"))
            compact = re.sub(r"\s+", "", norm)
            if norm in {"amount i", "amount 1"} or compact in {"amounti", "amount1"}:
                return "i"
            if norm in {"amount ii", "amount 2"} or compact in {"amountii", "amount2"}:
                return "ii"
            return ""

        if (
            cv_between_sale_cls
            and sv_after_cls
            and _amount_pair_kind(_cv_col) == "ii"
            and _amount_pair_kind(_sv_col) == "i"
        ):
            _cv_col["canonical"] = "sales_value"
            _sv_col["canonical"] = "closing_value"
            logger.info(
                "STOCK_AMOUNT_I_II_POSITION_SWAP closing_value(col=%s)→sales_value "
                "sales_value(col=%s)→closing_value",
                _cv_idx,
                _sv_idx,
            )

    errors = resolved.get("errors") or []
    usable = [
        c
        for c in columns
        if c.get("canonical") not in (None, "ignore") and float(c.get("confidence") or 0) > 0
    ]
    has_closing = any(
        str(c.get("canonical") or "").startswith("closing") for c in usable
    )
    ok = len(usable) >= 3 and has_closing and not any(
        str(e.get("code") if isinstance(e, dict) else e) == "STRUCTURAL_ERROR"
        for e in errors
    )
    return {
        "resolved": bool(ok),
        "columns": columns,
        "errors": errors,
        "raw": resolved,
    }


class _FitzWordPage:
    """pdfplumber-shaped page so from_pdf_words can consume PyMuPDF words."""

    def __init__(self, words: List[Dict[str, Any]], width: float, height: float):
        self._words = words
        self.width = width
        self.height = height

    def extract_words(self, **_kwargs: Any) -> List[Dict[str, Any]]:
        return list(self._words)


def pdf_built_table_empty(built: Optional[Dict[str, Any]]) -> bool:
    """True when plumber/fitz built no header band and no data rows.

    Some text PDFs (OPENING|PURCHASE|LMS|SALES|CLOSING) yield an empty
    pdfplumber word table; without a fitz fallback the extract falls through
    to Vision and packing slides into opening_qty.
    """
    if not built:
        return True
    headers = built.get("header_cells") or []
    rows = built.get("data_rows") or []
    if headers and rows:
        return False
    # page_results may still carry a usable page when top-level merge is empty
    for page in built.get("page_results") or []:
        if not isinstance(page, dict):
            continue
        if (page.get("header_cells") or []) and (page.get("data_rows") or []):
            return False
    return True


def pdf_built_has_nul_digits(built: Dict[str, Any]) -> bool:
    """True when plumber dropped custom-encoded digits to NUL."""
    for page in (built or {}).get("page_results") or []:
        for row in page.get("data_rows") or []:
            for token in row or []:
                if not isinstance(token, dict):
                    continue
                if "\x00" in str(token.get("text") or ""):
                    return True
    return False


def _plumber_drop_clone_pages_enabled() -> bool:
    """STOCK_PDF_PLUMBER_DROP_CLONE_PAGES — identical plumber pages → fitz.

    Default ON. Some text PDFs make pdfplumber replay page-1 words on later
    pages, tripling extract cost and product rows. Kill switch:
    STOCK_PDF_PLUMBER_DROP_CLONE_PAGES=false.
    """
    return os.getenv(
        "STOCK_PDF_PLUMBER_DROP_CLONE_PAGES", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _page_lead_row_names(
    rows: List[List[Dict[str, Any]]], *, limit: int = 5
) -> Tuple[str, ...]:
    """First product-looking row blobs — used to spot plumber page clones."""
    names: List[str] = []
    for row in rows or []:
        texts = [
            str(tok.get("text") or "").strip()
            for tok in (row or [])
            if isinstance(tok, dict)
        ]
        texts = [t for t in texts if t]
        if not texts:
            continue
        blob = " ".join(texts[:4])
        if not re.search(r"[A-Za-z]{3,}", blob):
            continue
        if re.fullmatch(r"[\-\s]+", blob):
            continue
        names.append(blob[:80])
        if len(names) >= limit:
            break
    return tuple(names)


def pdf_built_has_clone_pages(built: Dict[str, Any]) -> bool:
    """True when two pages share the same non-empty data-row text fingerprint.

    Also treats matching lead product-row names across pages as a clone
    (pdfplumber often replays page-1 words on later pages with tiny diffs).
    """
    if not _plumber_drop_clone_pages_enabled():
        return False
    seen: List[Tuple[Tuple[str, ...], ...]] = []
    seen_leads: List[Tuple[str, ...]] = []
    for page in (built or {}).get("page_results") or []:
        rows = page.get("data_rows") or []
        leads = _page_lead_row_names(rows)
        if len(leads) >= 3:
            if leads in seen_leads:
                logger.info(
                    "STOCK_PDF_PLUMBER_DROP_CLONE_PAGES detected clone_leads "
                    "leads=%s",
                    list(leads)[:3],
                )
                return True
            seen_leads.append(leads)
        if not rows:
            continue
        sig = tuple(
            tuple(str(tok.get("text") or "") for tok in (row or []) if isinstance(tok, dict))
            for row in rows
        )
        if not any(sig):
            continue
        if sig in seen:
            logger.info(
                "STOCK_PDF_PLUMBER_DROP_CLONE_PAGES detected clone rows=%s",
                len(rows),
            )
            return True
        seen.append(sig)
    return False


_MASHED_HEADER = re.compile(r"[a-z][A-Z]")


def pdf_built_has_mashed_headers(built: Dict[str, Any]) -> bool:
    """True when adjacent header glyphs collapsed (StocPkur / FreSealesQty)."""
    for page in (built or {}).get("page_results") or []:
        for cell in page.get("header_cells") or []:
            if not isinstance(cell, dict):
                continue
            text = str(cell.get("text") or "")
            if _MASHED_HEADER.search(text) and not _alias_hit(text):
                return True
    return False


def from_fitz_pdf_bytes(file_bytes: bytes) -> Dict[str, Any]:
    """Rebuild native word tables from PyMuPDF, decoding pseudo-digit fonts."""
    try:
        import fitz
    except Exception:
        return {
            "header_cells": [],
            "data_rows": [],
            "pages_total": 0,
            "pages_resolved": 0,
            "page_results": [],
        }
    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception:
        return {
            "header_cells": [],
            "data_rows": [],
            "pages_total": 0,
            "pages_resolved": 0,
            "page_results": [],
        }
    try:
        shims: List[_FitzWordPage] = []
        for page in doc:
            rect = page.rect
            words: List[Dict[str, Any]] = []
            for raw in page.get_text("words") or []:
                if not isinstance(raw, (list, tuple)) or len(raw) < 5:
                    continue
                words.append(
                    {
                        "x0": float(raw[0]),
                        "top": float(raw[1]),
                        "x1": float(raw[2]),
                        "bottom": float(raw[3]),
                        "text": decode_pdf_pseudo_digits(raw[4]),
                    }
                )
            shims.append(
                _FitzWordPage(words, float(rect.width), float(rect.height))
            )
        built = from_pdf_words(shims)
        logger.info(
            "STOCK_PDF_PSEUDO_DIGITS source=fitz pages=%s resolved=%s",
            built.get("pages_total"),
            built.get("pages_resolved"),
        )
        return built
    finally:
        doc.close()
