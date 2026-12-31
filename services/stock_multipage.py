"""Cross-page stock-statement row resolution (camera-merged multi-page PDFs).

Runs AFTER per-page extraction and BEFORE final Laravel payload assembly.
Does not invent or overwrite printed quantities. Single-page statements are
unchanged (this module is a no-op when page_count < 2).
"""

from __future__ import annotations

import io
import logging
import os
import re
import time
from collections import defaultdict
from copy import deepcopy
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

STOCK_MULTI_PAGE_FLAG = "STOCK_MULTI_PAGE_CAMERA_PDF_ENABLED"
# When on: exact_duplicate requires a full row fingerprint (name+pack+qty+value),
# not product name alone. Same name with different stock/sales figures stays.
STOCK_MULTIPAGE_ROW_FINGERPRINT_FLAG = "STOCK_MULTIPAGE_ROW_FINGERPRINT_DEDUP"
# When on: drop OCR junk packs (1X00 / 0) when the same product name already has a
# real pack on an earlier/better row. Camera dual-panel re-reads only.
STOCK_MULTIPAGE_DROP_GARBAGE_PACK_FLAG = "STOCK_MULTIPAGE_DROP_GARBAGE_PACK"
# When on: two self-contained pages with different printed company/division
# (e.g. ZANDRA vs ZENITH) become separate statements even if stockist+month match.
# Kill-switch only — default ON. True multipage continuations stay merged.
STOCK_MULTIPAGE_SELF_CONTAINED_SPLIT_FLAG = "STOCK_MULTIPAGE_SELF_CONTAINED_SPLIT"

# Top-level qty fields + extra aliases used for conflict / continuation checks.
_TOP_QTY = (
    "opening_qty",
    "receipts_qty",
    "sales_qty",
    "closing_qty",
)
_EXTRA_QTY = (
    ("sale_return", "sales_return_qty"),
    ("purchase_return", "purchase_return_qty"),
    ("total_stock", "total_qty"),
    ("lms", "lms"),
)
_TOP_VALUE = (
    "opening_value",
    "sales_value",
    "closing_value",
)
_EXTRA_VALUE = (
    ("opening_value", "opening_value"),
    ("receipts_value", "receipts_value"),
    ("purchase_value", "purchase_value"),
    ("exp_damage", "expiry_damage_qty"),
    ("expiry_damage", "expiry_damage_qty"),
)


def is_multipage_camera_pdf_enabled() -> bool:
    return os.getenv(STOCK_MULTI_PAGE_FLAG, "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def is_row_fingerprint_dedup_enabled() -> bool:
    """Full-row fingerprint dedupe (default ON — name-alone collapse is unsafe)."""
    return os.getenv(STOCK_MULTIPAGE_ROW_FINGERPRINT_FLAG, "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def is_drop_garbage_pack_enabled() -> bool:
    """Drop same-name rows whose packing is OCR garbage when a real pack exists."""
    return os.getenv(STOCK_MULTIPAGE_DROP_GARBAGE_PACK_FLAG, "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def is_self_contained_statement_split_enabled() -> bool:
    """Split complete statements that share stockist+month but differ by company.

    Default ON. Set STOCK_MULTIPAGE_SELF_CONTAINED_SPLIT=0 to disable.
    """
    return os.getenv(
        STOCK_MULTIPAGE_SELF_CONTAINED_SPLIT_FLAG, "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def is_garbage_pack(pack: Any) -> bool:
    """True for OCR junk packs like 1X00 / 0 that are not real case sizes."""
    key = normalize_pack_key(pack)
    if not key:
        return True
    core = pack_numeric_core(key)
    if core in {"", "0", "00"}:
        return True
    if re.fullmatch(r"1?x?0+", key):
        return True
    return False


# Cyrillic lookalikes Vision sometimes emits instead of Latin (e.g. ТАВ → TAB).
_CYR_LAT_CONFUSABLES = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "Х": "X",
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "у": "y",
        "х": "x",
    }
)


def normalize_product_name_key(name: Any) -> str:
    """Alphanumeric product key; map common Cyrillic OCR confusables to Latin."""
    raw = str(name or "").translate(_CYR_LAT_CONFUSABLES).lower()
    return re.sub(r"[^a-z0-9]", "", raw)


def normalize_pack_key(pack: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(pack or "").lower())


def pack_numeric_core(pack: Any) -> str:
    """Leading numeric core of a pack string (100ml → 100, 10mi → 10)."""
    return re.sub(r"[^0-9.]", "", normalize_pack_key(pack))


def packs_compatible(pack_a: Any, pack_b: Any) -> bool:
    """True when packs are the same unit or OCR variants of one unit."""
    a, b = normalize_pack_key(pack_a), normalize_pack_key(pack_b)
    if not a or not b:
        return True
    if a == b:
        return True
    na, nb = pack_numeric_core(a), pack_numeric_core(b)
    if na and nb and na == nb:
        return True
    return False


def normalize_product_code_key(code: Any) -> str:
    raw = str(code or "").strip()
    if not raw:
        return ""
    return re.sub(r"[^a-z0-9]", "", raw.lower())


def _extra(item: Dict[str, Any]) -> Dict[str, Any]:
    ex = item.get("extra")
    if not isinstance(ex, dict):
        ex = {}
        item["extra"] = ex
    return ex


def _field_source(item: Dict[str, Any]) -> Dict[str, str]:
    ex = _extra(item)
    fs = ex.get("field_source")
    if not isinstance(fs, dict):
        fs = {}
        ex["field_source"] = fs
    return fs


def _as_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def printed_qty(item: Dict[str, Any], field: str) -> Optional[float]:
    """Return printed qty or None when missing / not readable.

    Never treats legacy API 0.0 as printed when field_source says missing.
    """
    fs = _field_source(item)
    ex = _extra(item)
    # Map logical field → storage
    if field in _TOP_QTY:
        if fs.get(field) == "missing":
            return None
        return _as_float(item.get(field))
    for ex_key, canon in _EXTRA_QTY:
        if field in (ex_key, canon):
            src_key = canon if canon in fs else field
            if fs.get(src_key) == "missing" or fs.get(ex_key) == "missing":
                return None
            if ex.get(ex_key) is not None:
                return _as_float(ex.get(ex_key))
            return _as_float(item.get(canon))
    return None


def printed_value(item: Dict[str, Any], field: str) -> Optional[float]:
    """Return printed money/value field or None when missing / not readable."""
    fs = _field_source(item)
    ex = _extra(item)
    if field in _TOP_VALUE:
        if fs.get(field) == "missing":
            return None
        top = _as_float(item.get(field))
        if top is not None:
            return top
        if fs.get(field) == "printed":
            return _as_float(ex.get(field))
        return None
    for ex_key, canon in _EXTRA_VALUE:
        if field in (ex_key, canon):
            if fs.get(canon) == "missing" or fs.get(ex_key) == "missing":
                return None
            if ex.get(ex_key) is not None:
                return _as_float(ex.get(ex_key))
            if item.get(canon) is not None:
                return _as_float(item.get(canon))
            return None
    return None


def _norm_fp_num(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    return round(float(val), 2)


def row_fingerprint(item: Dict[str, Any]) -> Tuple[Any, ...]:
    """Stable identity of an extracted statement row (not product name alone).

    Same product name + different qty/value figures → different fingerprints.
    Used only for genuine OCR/page-overlap duplicate collapse.
    """
    name = normalize_product_name_key(item.get("product_name"))
    pack = normalize_pack_key(item.get("packing"))
    parts: List[Any] = [name, pack]
    for field in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_return_qty",
        "purchase_return_qty",
    ):
        parts.append(_norm_fp_num(printed_qty(item, field)))
    for field in ("opening_value", "sales_value", "closing_value"):
        parts.append(_norm_fp_num(printed_value(item, field)))
    # Receipts/purchase value: prefer receipts_value, else purchase_value.
    rv = printed_value(item, "receipts_value")
    if rv is None:
        rv = printed_value(item, "purchase_value")
    parts.append(_norm_fp_num(rv))
    parts.append(_norm_fp_num(printed_value(item, "expiry_damage_qty")))
    return tuple(parts)


def _same_column_shape(
    qa: Dict[str, Optional[float]], qb: Dict[str, Optional[float]]
) -> bool:
    """True when both rows print overlapping core qty columns (not complementary halves)."""
    core = ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
    a_set = {f for f in core if qa.get(f) is not None}
    b_set = {f for f in core if qb.get(f) is not None}
    if len(a_set) < 2 or len(b_set) < 2:
        return False
    # Complementary page-split halves (disjoint columns) are not the same shape.
    if a_set.isdisjoint(b_set):
        return False
    return True


def _printed_number_bag(item: Dict[str, Any]) -> List[float]:
    """Printed qty/value numbers used to detect OCR page-overlap re-reads."""
    bag: List[float] = []
    for field in (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_return_qty",
        "purchase_return_qty",
    ):
        v = printed_qty(item, field)
        if v is not None:
            bag.append(round(float(v), 2))
    for field in ("opening_value", "sales_value", "closing_value"):
        v = printed_value(item, field)
        if v is not None:
            bag.append(round(float(v), 2))
    rv = printed_value(item, "receipts_value")
    if rv is None:
        rv = printed_value(item, "purchase_value")
    if rv is not None:
        bag.append(round(float(rv), 2))
    return bag


def _numbers_nearly_equal(a: float, b: float) -> bool:
    if abs(a - b) <= 0.51:
        return True
    scale = max(abs(a), abs(b), 1.0)
    return abs(a - b) / scale <= 0.02


def _core_movement_qtys_align(
    qa: Dict[str, Optional[float]], qb: Dict[str, Optional[float]]
) -> bool:
    """True when printed opening/receipts/sales match (same statement line).

    Used to allow pack OCR digit drift (1x60 vs 1x50) without merging true
    different packs (100ml vs 200ml) that only share a money field.
    """
    matched = 0
    compared = 0
    for field in ("opening_qty", "receipts_qty", "sales_qty"):
        a, b = qa.get(field), qb.get(field)
        if a is None or b is None:
            continue
        compared += 1
        if _numbers_nearly_equal(float(a), float(b)):
            matched += 1
        else:
            return False
    return compared >= 2 and matched == compared


def is_ocr_near_duplicate(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """True when two same-identity rows look like OCR re-reads of one statement line.

    Handles camera page-overlap where Vision remaps columns (e.g. sale/closing
    swap) or drifts a value slightly. Does NOT match complementary page-halves
    (disjoint columns) or truly different transaction figures.

    Pack OCR digit drift (1x60 vs 1x50) is allowed only when opening/receipts/
    sales movement quantities align on both rows.
    """
    pack_ok = packs_compatible(left.get("packing"), right.get("packing"))
    qa, qb = _printed_qty_map(left), _printed_qty_map(right)
    if not _same_column_shape(qa, qb):
        return False
    if not pack_ok and not _core_movement_qtys_align(qa, qb):
        return False
    bag_a = _printed_number_bag(left)
    bag_b = _printed_number_bag(right)
    if len(bag_a) < 2 or len(bag_b) < 2:
        return False

    # Multiset / column-swap: same numbers in different fields.
    sa, sb = sorted(bag_a), sorted(bag_b)
    if len(sa) == len(sb) and all(_numbers_nearly_equal(x, y) for x, y in zip(sa, sb)):
        return True

    # Shared printed numbers (Jaccard on rounded values with near-equality).
    used_b = [False] * len(bag_b)
    shared = 0
    for av in bag_a:
        for i, bv in enumerate(bag_b):
            if used_b[i]:
                continue
            if _numbers_nearly_equal(av, bv):
                used_b[i] = True
                shared += 1
                break
    need = min(2, min(len(bag_a), len(bag_b)))
    if shared >= need and shared >= 0.5 * min(len(bag_a), len(bag_b)):
        return True
    return False


def _row_print_richness(item: Dict[str, Any]) -> int:
    score = len(_printed_number_bag(item))
    if normalize_pack_key(item.get("packing")):
        score += 2
    return score


def _row_identity_balance_score(item: Dict[str, Any]) -> float:
    """Prefer the OCR re-read whose Op+Rc−Sa ≈ Closing (never invents values)."""
    op = printed_qty(item, "opening_qty")
    rc = printed_qty(item, "receipts_qty")
    sa = printed_qty(item, "sales_qty")
    cl = printed_qty(item, "closing_qty")
    if op is None or sa is None or cl is None:
        return -1e9
    rc_v = 0.0 if rc is None else float(rc)
    expected = float(op) + rc_v - float(sa)
    diff = abs(expected - float(cl))
    if diff <= 0.51:
        return 1000.0 - diff
    # Sale/closing qty swap still balances as Op+Rc−Cl ≈ Sa.
    alt = abs((float(op) + rc_v - float(cl)) - float(sa))
    if alt <= 0.51:
        return 500.0 - alt
    return -diff


def _exact_duplicate_rank(item: Dict[str, Any]) -> Tuple[float, int, int]:
    """Sort key for exact-duplicate collapse: balance → richness → earlier page."""
    page = int(item.get("page_number") or _extra(item).get("page_number") or 0)
    return (
        _row_identity_balance_score(item),
        _row_print_richness(item),
        -page,
    )


def _prefer_earlier_packing(
    merged: Dict[str, Any], rows: Sequence[Dict[str, Any]]
) -> None:
    """On pack-core OCR drift, keep the earliest page's packing (1x60 over 1x50)."""
    by_page = sorted(
        [r for r in rows if isinstance(r, dict)],
        key=lambda r: int(
            r.get("page_number") or _extra(r).get("page_number") or 0
        ),
    )
    if not by_page:
        return
    earliest_pack = next(
        (r.get("packing") for r in by_page if str(r.get("packing") or "").strip()),
        None,
    )
    if not earliest_pack:
        return
    base_core = pack_numeric_core(merged.get("packing"))
    early_core = pack_numeric_core(earliest_pack)
    if base_core and early_core and base_core != early_core:
        merged["packing"] = earliest_pack


def _drop_same_name_garbage_pack_rows(
    items: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Drop OCR junk-pack twins when the same product already has a real pack.

    Example: BRESOL TAB 1x60 (good) + BRESOL TAB 1X00 (dual-panel OCR junk).
    Does not touch same-name rows that all have real packs (e.g. 100ml vs 200ml
    only when the size lives in the product name — those have different name keys).
    """
    ordered = [
        deepcopy(it) for it in items if isinstance(it, dict)
    ]
    if len(ordered) < 2 or not is_drop_garbage_pack_enabled():
        return ordered, []

    by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in ordered:
        name = normalize_product_name_key(it.get("product_name"))
        if name:
            by_name[name].append(it)

    drop_ids: set = set()
    removed: List[Dict[str, Any]] = []
    for name, group in by_name.items():
        if len(group) < 2:
            continue
        real = [g for g in group if not is_garbage_pack(g.get("packing"))]
        junk = [g for g in group if is_garbage_pack(g.get("packing"))]
        if not real or not junk:
            continue
        # Prefer keeping the identity-balancing real row; drop every junk twin.
        keep = max(real, key=_exact_duplicate_rank)
        for bad in junk:
            drop_ids.add(id(bad))
            removed.append(
                {
                    "product_name": str(bad.get("product_name") or ""),
                    "kept_product_name": str(keep.get("product_name") or ""),
                    "reason": "garbage_pack_same_name",
                    "page": int(
                        bad.get("page_number")
                        or _extra(bad).get("page_number")
                        or 0
                    ),
                }
            )
            logger.info(
                "MULTIPAGE EXTRACTION duplicate_removed product=%s kept=%s "
                "reason=garbage_pack_same_name page=%s pack=%s",
                bad.get("product_name"),
                keep.get("product_name"),
                removed[-1]["page"],
                bad.get("packing"),
            )

    if not drop_ids:
        return ordered, []
    kept = [it for it in ordered if id(it) not in drop_ids]
    return kept, removed


def _pack_cores_look_like_ocr_drift(core_a: str, core_b: str) -> bool:
    """True for 60↔50 style digit drift; false for distinct packs (1 vs 734)."""
    a, b = str(core_a or ""), str(core_b or "")
    if not a or not b:
        return True
    if a == b:
        return True
    # Different magnitude / shape = real pack variants (1KG vs 7X34G).
    if abs(len(a) - len(b)) >= 2:
        return False
    if len(a) != len(b):
        return False
    diffs = sum(1 for x, y in zip(a, b) if x != y)
    return diffs == 1


def _collapse_cross_pack_core_near_dups(
    items: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Collapse same-name rows split only by pack-core OCR drift (60 vs 50).

    Pack-core buckets keep 100ml vs 200ml separate for continuation safety; this
    pass only merges when is_ocr_near_duplicate says the figures are one line
    AND pack cores look like OCR drift (never 1KG vs 7X34G).
    Prefers the identity-balancing / earlier-page row for printed values.
    """
    ordered = sorted(
        [deepcopy(it) for it in items if isinstance(it, dict)],
        key=lambda r: int(
            r.get("page_number") or _extra(r).get("page_number") or 0
        ),
    )
    if len(ordered) < 2:
        return ordered, []

    keep: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    for nxt in ordered:
        placed = False
        for idx, prev in enumerate(keep):
            ca = pack_numeric_core(prev.get("packing"))
            cb = pack_numeric_core(nxt.get("packing"))
            # Same pack core already reconciled inside the subgroup.
            if ca and cb and ca == cb:
                continue
            # Distinct real packs (1KG vs 7X34G) must never collapse.
            if ca and cb and not _pack_cores_look_like_ocr_drift(ca, cb):
                continue
            if not is_ocr_near_duplicate(prev, nxt):
                continue
            bucket = [prev, nxt]
            bucket.sort(key=_exact_duplicate_rank, reverse=True)
            keep[idx] = merge_line_items(
                bucket, identity_method="name", resolution="merged"
            )
            _prefer_earlier_packing(keep[idx], bucket)
            drop_name = str(nxt.get("product_name") or "")
            kept_name = str(keep[idx].get("product_name") or "")
            removed.append(
                {
                    "product_name": drop_name,
                    "kept_product_name": kept_name,
                    "reason": "cross_pack_core_ocr_near_duplicate",
                    "page": int(
                        nxt.get("page_number")
                        or _extra(nxt).get("page_number")
                        or 0
                    ),
                }
            )
            logger.info(
                "MULTIPAGE EXTRACTION duplicate_removed product=%s kept=%s "
                "reason=cross_pack_core_ocr_near_duplicate page=%s",
                drop_name,
                kept_name,
                removed[-1]["page"],
            )
            placed = True
            break
        if not placed:
            keep.append(nxt)
    return keep, removed


def is_weak_ocr_fragment(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """Pack-less OCR twin of a packed same-name row (Vision junk / page-overlap)."""
    qa, qb = _printed_qty_map(left), _printed_qty_map(right)
    if not _same_column_shape(qa, qb):
        return False
    pa = normalize_pack_key(left.get("packing"))
    pb = normalize_pack_key(right.get("packing"))
    if pa and pb:
        return False
    if not pa and not pb:
        return False
    # One side missing pack while the other has a pack → fragment of the packed row.
    return True


def stamp_page_number(item: Dict[str, Any], page_number: int) -> Dict[str, Any]:
    """Attach page provenance (1-based). Internal + extra; Laravel-safe."""
    out = item
    ex = _extra(out)
    out["page_number"] = int(page_number)
    ex["page_number"] = int(page_number)
    pages = ex.get("source_pages")
    if not isinstance(pages, list):
        pages = []
    if int(page_number) not in pages:
        pages.append(int(page_number))
    ex["source_pages"] = pages
    return out


def product_identity(
    item: Dict[str, Any],
) -> Tuple[str, Tuple[Any, ...]]:
    """Return (method, key_tuple) for grouping.

    Priority: product_code → name+pack → name → weak unique.
    """
    code = normalize_product_code_key(item.get("product_code"))
    if code:
        return "product_code", ("code", code)
    name = normalize_product_name_key(item.get("product_name"))
    pack = normalize_pack_key(item.get("packing"))
    if name and pack:
        return "name_pack", ("np", name, pack)
    if name:
        return "name", ("n", name)
    # No identity — never merge with others.
    return "none", ("id", id(item))


def _printed_qty_map(item: Dict[str, Any]) -> Dict[str, Optional[float]]:
    fields = (
        "opening_qty",
        "receipts_qty",
        "sales_qty",
        "closing_qty",
        "sales_return_qty",
        "purchase_return_qty",
        "total_qty",
        "lms",
    )
    return {f: printed_qty(item, f) for f in fields}


def _row_completeness(qty: Dict[str, Optional[float]]) -> int:
    return sum(
        1
        for f in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
        if qty.get(f) is not None
    )


def _values_conflict(a: Optional[float], b: Optional[float]) -> bool:
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) > 0.51


def classify_pair(
    left: Dict[str, Any], right: Dict[str, Any]
) -> str:
    """exact_duplicate | continuation | conflict | independent."""
    qa, qb = _printed_qty_map(left), _printed_qty_map(right)
    conflicts = [f for f in qa if _values_conflict(qa[f], qb[f])]
    # Money/value conflicts (same schema fields only).
    for field in _TOP_VALUE:
        if _values_conflict(printed_value(left, field), printed_value(right, field)):
            conflicts.append(field)
    rv_l = printed_value(left, "receipts_value")
    if rv_l is None:
        rv_l = printed_value(left, "purchase_value")
    rv_r = printed_value(right, "receipts_value")
    if rv_r is None:
        rv_r = printed_value(right, "purchase_value")
    if _values_conflict(rv_l, rv_r):
        conflicts.append("receipts_value")

    if is_row_fingerprint_dedup_enabled():
        # Genuine OCR/page-overlap duplicate: full row fingerprint match, or
        # near-duplicate when Vision re-reads the same line with drift/swap.
        if row_fingerprint(left) == row_fingerprint(right):
            return "exact_duplicate"
        if is_ocr_near_duplicate(left, right):
            return "exact_duplicate"
        if is_weak_ocr_fragment(left, right):
            return "exact_duplicate"
        if not packs_compatible(left.get("packing"), right.get("packing")):
            return "independent"
        if conflicts:
            return "conflict"
        # Two complete rows with the same column shape but unrelated figures
        # must both survive (name alone is not enough to collapse).
        if _same_column_shape(qa, qb):
            return "independent"
        a_only = [f for f in qa if qa[f] is not None and qb[f] is None]
        b_only = [f for f in qa if qb[f] is not None and qa[f] is None]
        overlap_equal = [
            f
            for f in qa
            if qa[f] is not None and qb[f] is not None and abs(qa[f] - qb[f]) <= 0.51
        ]
        if a_only and b_only and not conflicts:
            return "continuation"
        if overlap_equal and (a_only or b_only) and not conflicts:
            return "continuation"
        if a_only or b_only:
            return "continuation"
        return "independent"

    if conflicts:
        return "conflict"
    # Any overlapping printed equal values + no conflicts
    overlap_equal = [
        f
        for f in qa
        if qa[f] is not None and qb[f] is not None and abs(qa[f] - qb[f]) <= 0.51
    ]
    a_only = [f for f in qa if qa[f] is not None and qb[f] is None]
    b_only = [f for f in qa if qb[f] is not None and qa[f] is None]
    if a_only and b_only and not conflicts:
        return "continuation"
    if overlap_equal and not a_only and not b_only:
        return "exact_duplicate"
    if overlap_equal and (a_only or b_only) and not conflicts:
        return "continuation"
    # Both look like complete independent rows with no shared printed fields
    if _row_completeness(qa) >= 2 and _row_completeness(qb) >= 2 and not overlap_equal:
        return "independent"
    if a_only or b_only:
        return "continuation"
    if overlap_equal:
        return "exact_duplicate"
    return "independent"


def _merge_field_source(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    dfs = _field_source(dst)
    sfs = _field_source(src)
    for k, v in sfs.items():
        if dfs.get(k) == "printed":
            continue
        if v == "printed":
            dfs[k] = "printed"
        elif k not in dfs:
            dfs[k] = v


def merge_line_items(
    items: Sequence[Dict[str, Any]],
    *,
    identity_method: str,
    resolution: str,
) -> Dict[str, Any]:
    """Merge complementary / duplicate rows. Never invents values."""
    assert items
    base = deepcopy(items[0])
    ex = _extra(base)
    source_pages: List[int] = []
    for it in items:
        p = it.get("page_number")
        if p is None:
            p = (_extra(it).get("page_number"))
        if p is not None and int(p) not in source_pages:
            source_pages.append(int(p))
        for sp in _extra(it).get("source_pages") or []:
            if int(sp) not in source_pages:
                source_pages.append(int(sp))

    for other in items[1:]:
        oex = _extra(other)
        # Top-level qty: fill missing only.
        for field in _TOP_QTY:
            cur = printed_qty(base, field)
            nxt = printed_qty(other, field)
            if cur is None and nxt is not None:
                base[field] = float(nxt)
                _field_source(base)[field] = "printed"
            # conflict already prevented by classify_pair
        # Extra qty aliases
        for ex_key, canon in _EXTRA_QTY:
            cur = printed_qty(base, canon)
            nxt = printed_qty(other, canon)
            if cur is None and nxt is not None:
                ex[ex_key] = float(nxt)
                _field_source(base)[canon] = "printed"
                _field_source(base)[ex_key] = "printed"
        if not base.get("product_code") and other.get("product_code"):
            base["product_code"] = other.get("product_code")
        if not base.get("packing") and other.get("packing"):
            base["packing"] = other.get("packing")
        if not base.get("product_name") and other.get("product_name"):
            base["product_name"] = other.get("product_name")
        _merge_field_source(base, other)

    source_pages.sort()
    ex["source_pages"] = source_pages
    if source_pages:
        base["page_number"] = source_pages[0]
        ex["page_number"] = source_pages[0]
    ex["cross_page_resolution"] = resolution
    ex["identity_match_method"] = identity_method
    ex["cross_page_merged"] = resolution == "merged"
    return base


def resolve_cross_page_product_rows(
    line_items: Sequence[Dict[str, Any]],
    *,
    page_count: int = 1,
    _pack_split: bool = True,
    _log_pages: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Deduplicate / continue products across pages.

    Returns (resolved_items, diagnostics).

    Dedup is never keyed by product name alone. With
    STOCK_MULTIPAGE_ROW_FINGERPRINT_DEDUP (default on), exact_duplicate
    requires a full row fingerprint match (name+pack+qty+value).
    """
    fingerprint_on = is_row_fingerprint_dedup_enabled()
    diagnostics: Dict[str, Any] = {
        "multi_page": page_count > 1,
        "page_count": int(page_count),
        "input_rows": len(line_items or []),
        "dedup_candidates": 0,
        "merged_rows": 0,
        "ambiguous_rows": 0,
        "kept_separate": 0,
        "exact_duplicates_collapsed": 0,
        "continuations_merged": 0,
        "fingerprint_dedup": fingerprint_on,
        "duplicates_removed": 0,
        "removed_duplicates": [],
    }
    items = [deepcopy(it) for it in (line_items or []) if isinstance(it, dict)]
    if page_count <= 1 or len(items) < 2:
        diagnostics["output_rows"] = len(items)
        diagnostics["total_before_dedupe"] = len(items)
        diagnostics["total_after_dedupe"] = len(items)
        return items, diagnostics

    # Per-page counts for MULTIPAGE EXTRACTION debug.
    per_page_counts: Dict[int, int] = defaultdict(int)
    for it in items:
        p = int(it.get("page_number") or _extra(it).get("page_number") or 0)
        per_page_counts[p] += 1
    diagnostics["per_page_extracted_rows"] = dict(sorted(per_page_counts.items()))
    diagnostics["total_before_dedupe"] = len(items)
    if _log_pages:
        for pno, cnt in sorted(per_page_counts.items()):
            logger.info(
                "MULTIPAGE EXTRACTION page=%s extracted_rows=%s",
                pno,
                cnt,
            )
        logger.info(
            "MULTIPAGE EXTRACTION total_before_dedupe=%s fingerprint_dedup=%s",
            len(items),
            fingerprint_on,
        )

    # Group by identity. With fingerprint dedupe, prefer name-level groups so
    # OCR pack drift (100 vs 100ml, 10mi vs 10ml) can still near-match; pack
    # incompatibility is enforced inside classify_pair.
    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = defaultdict(list)
    methods: Dict[Tuple[Any, ...], str] = {}
    unmatched: List[Dict[str, Any]] = []
    for it in items:
        method, key = product_identity(it)
        if method == "none":
            unmatched.append(it)
            continue
        if fingerprint_on and method in ("name", "name_pack"):
            name = normalize_product_name_key(it.get("product_name"))
            if name:
                key = ("n", name)
                method = "name"
        groups[key].append(it)
        methods[key] = method

    resolved: List[Dict[str, Any]] = list(unmatched)
    removed_log: List[Dict[str, Any]] = []

    for key, group in groups.items():
        method = methods[key]
        if len(group) == 1:
            it = group[0]
            ex = _extra(it)
            ex.setdefault("cross_page_resolution", "single")
            ex.setdefault("identity_match_method", method)
            resolved.append(it)
            continue

        diagnostics["dedup_candidates"] += len(group)
        # Sort by page for stable continuation left→right.
        group_sorted = sorted(
            group,
            key=lambda r: int(
                r.get("page_number")
                or _extra(r).get("page_number")
                or 0
            ),
        )

        # Name-only: incompatible pack numeric cores stay separate
        # (e.g. 100ml vs 200ml), but OCR unit drift (100 vs 100ml) may merge.
        if method == "name":
            pack_cores = {
                pack_numeric_core(g.get("packing"))
                for g in group_sorted
                if pack_numeric_core(g.get("packing"))
            }
            if len(pack_cores) > 1:
                # Split into compatible pack buckets first.
                by_core: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
                no_core: List[Dict[str, Any]] = []
                for g in group_sorted:
                    core = pack_numeric_core(g.get("packing"))
                    if core:
                        by_core[core].append(g)
                    else:
                        no_core.append(g)
                # Attach pack-less rows to the largest core group (OCR fragment).
                if no_core and by_core:
                    primary = max(by_core.values(), key=len)
                    primary.extend(no_core)
                    no_core = []
                split_groups = list(by_core.values())
                if no_core:
                    split_groups.append(no_core)
                # Process each pack-core subgroup independently below via recursion
                # on a flat local list — fall through with group_sorted replaced
                # only when a single core remains; otherwise handle each subgroup.
                if len(split_groups) > 1 and _pack_split:
                    sub_resolved: List[Dict[str, Any]] = []
                    for sub in split_groups:
                        sub_out, sub_diag = resolve_cross_page_product_rows(
                            sub,
                            page_count=page_count,
                            _pack_split=False,
                            _log_pages=False,
                        )
                        sub_resolved.extend(sub_out)
                        for dk in (
                            "dedup_candidates",
                            "merged_rows",
                            "ambiguous_rows",
                            "kept_separate",
                            "exact_duplicates_collapsed",
                            "continuations_merged",
                            "duplicates_removed",
                        ):
                            diagnostics[dk] += int(sub_diag.get(dk) or 0)
                        removed_log.extend(sub_diag.get("removed_duplicates") or [])
                    # Pack-core split keeps 100ml vs 200ml apart, but camera
                    # overlap often re-reads the same line as 1x60 / 1x50.
                    collapsed, cross_removed = _collapse_cross_pack_core_near_dups(
                        sub_resolved
                    )
                    if cross_removed:
                        diagnostics["exact_duplicates_collapsed"] += len(
                            cross_removed
                        )
                        diagnostics["duplicates_removed"] += len(cross_removed)
                        diagnostics["merged_rows"] += len(cross_removed)
                        removed_log.extend(cross_removed)
                    resolved.extend(collapsed)
                    continue

        # Greedy merge chain: try to fold each next row into an accumulator bucket.
        buckets: List[List[Dict[str, Any]]] = [[group_sorted[0]]]
        for nxt in group_sorted[1:]:
            placed = False
            for bucket in buckets:
                kind = classify_pair(bucket[-1], nxt)
                # Also allow merge against merged view of bucket
                if kind in ("conflict", "independent"):
                    kind2 = classify_pair(
                        merge_line_items(
                            bucket, identity_method=method, resolution="probe"
                        ),
                        nxt,
                    )
                    if kind2 in ("continuation", "exact_duplicate"):
                        kind = kind2
                if kind == "exact_duplicate":
                    bucket.append(nxt)
                    # Prefer identity-balancing OCR row, then richer, then earlier page.
                    bucket.sort(key=_exact_duplicate_rank, reverse=True)
                    placed = True
                    diagnostics["exact_duplicates_collapsed"] += 1
                    diagnostics["duplicates_removed"] += 1
                    kept_name = str(bucket[0].get("product_name") or "")
                    drop_name = str(nxt.get("product_name") or "")
                    if not fingerprint_on:
                        reason = "qty_overlap_exact_duplicate"
                    elif any(
                        row_fingerprint(r) == row_fingerprint(nxt) for r in bucket
                    ):
                        reason = "row_fingerprint_match"
                    elif any(is_ocr_near_duplicate(r, nxt) for r in bucket):
                        reason = "ocr_near_duplicate"
                    elif any(is_weak_ocr_fragment(r, nxt) for r in bucket):
                        reason = "ocr_weak_fragment"
                    else:
                        reason = "ocr_near_duplicate"
                    removed_log.append(
                        {
                            "product_name": drop_name,
                            "kept_product_name": kept_name,
                            "reason": reason,
                            "page": int(
                                nxt.get("page_number")
                                or _extra(nxt).get("page_number")
                                or 0
                            ),
                        }
                    )
                    logger.info(
                        "MULTIPAGE EXTRACTION duplicate_removed product=%s "
                        "kept=%s reason=%s page=%s",
                        drop_name,
                        kept_name,
                        reason,
                        removed_log[-1]["page"],
                    )
                    break
                if kind == "continuation":
                    # Name-only continuation requires sparse complementary side
                    if method == "name":
                        qa = _printed_qty_map(
                            merge_line_items(
                                bucket, identity_method=method, resolution="probe"
                            )
                        )
                        qb = _printed_qty_map(nxt)
                        if _row_completeness(qa) >= 3 and _row_completeness(qb) >= 3:
                            # Two full rows, same name, no pack — keep separate.
                            continue
                    bucket.append(nxt)
                    placed = True
                    diagnostics["continuations_merged"] += 1
                    break
                if kind == "conflict":
                    continue
            if not placed:
                # Ambiguous or independent — keep separate.
                buckets.append([nxt])
                if method in ("name", "name_pack"):
                    diagnostics["ambiguous_rows"] += 1

        for bucket in buckets:
            if len(bucket) == 1:
                it = bucket[0]
                ex = _extra(it)
                ex["cross_page_resolution"] = "kept_separate" if len(group_sorted) > 1 else "single"
                ex["identity_match_method"] = method
                if ex.get("cross_page_resolution") == "kept_separate":
                    ex["duplicate_candidate"] = True
                    diagnostics["kept_separate"] += 1
                resolved.append(it)
            else:
                merged = merge_line_items(
                    bucket, identity_method=method, resolution="merged"
                )
                _prefer_earlier_packing(merged, bucket)
                diagnostics["merged_rows"] += 1
                resolved.append(merged)

    # Camera dual-panel OCR sometimes invents a junk pack (1X00) for a product
    # already kept with a real pack — drop the junk twin (earlier page wins).
    resolved, garbage_removed = _drop_same_name_garbage_pack_rows(resolved)
    if garbage_removed:
        diagnostics["exact_duplicates_collapsed"] += len(garbage_removed)
        diagnostics["duplicates_removed"] += len(garbage_removed)
        diagnostics["merged_rows"] += len(garbage_removed)
        removed_log.extend(garbage_removed)

    # Stable order: first page_number, then product name.
    def _sort_key(it: Dict[str, Any]) -> Tuple[int, str]:
        p = int(it.get("page_number") or _extra(it).get("page_number") or 0)
        return (p, str(it.get("product_name") or ""))

    resolved.sort(key=_sort_key)
    diagnostics["output_rows"] = len(resolved)
    diagnostics["total_after_dedupe"] = len(resolved)
    diagnostics["removed_duplicates"] = removed_log
    logger.info(
        "MULTIPAGE EXTRACTION total_before_dedupe=%s duplicates_removed=%s "
        "total_after_dedupe=%s final_persisted_rows=%s",
        diagnostics["total_before_dedupe"],
        diagnostics["duplicates_removed"],
        diagnostics["total_after_dedupe"],
        diagnostics["total_after_dedupe"],
    )
    logger.info(
        "STOCK_MULTIPAGE resolve input=%s output=%s candidates=%s merged=%s "
        "ambiguous=%s kept_separate=%s pages=%s fingerprint=%s",
        diagnostics["input_rows"],
        diagnostics["output_rows"],
        diagnostics["dedup_candidates"],
        diagnostics["merged_rows"],
        diagnostics["ambiguous_rows"],
        diagnostics["kept_separate"],
        page_count,
        fingerprint_on,
    )
    return resolved, diagnostics


def pdf_is_image_only_multipage(doc: Any, *, max_embedded_chars: int = 40) -> bool:
    """True when PDF has 2+ pages and almost no extractable text (camera merge)."""
    try:
        page_count = int(getattr(doc, "page_count", 0) or 0)
    except Exception:
        return False
    if page_count < 2:
        return False
    embedded = 0
    try:
        for i in range(page_count):
            embedded += len(re.sub(r"\s+", "", doc[i].get_text("text") or ""))
    except Exception:
        return False
    return embedded < max_embedded_chars


def render_pdf_page_png(doc: Any, page_index: int, *, zoom: float = 2.0) -> bytes:
    import fitz

    pix = doc[page_index].get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    return pix.tobytes("png")


class MultiPageImageExtractionError(Exception):
    """One page failed; caller must not return a completed statement."""

    def __init__(
        self,
        *,
        page_number: int,
        message: str,
        error: str = "page_processing_failed",
    ) -> None:
        super().__init__(message)
        self.page_number = int(page_number)
        self.message = message
        self.error = error


_MAX_MULTI_PAGE_IMAGES = 10

_REPEATED_HEADER_NAME = re.compile(
    r"^(product(\s*name)?|item(\s*name)?|particulars?|description|"
    r"opening|op\.?\s*stk|receipts?|receipt|sales?|closing|cl\.?\s*stk|"
    r"lms|pack(ing|g)?|code|qty|value)$",
    re.I,
)
# Banner / division lines Vision sometimes emits as product rows.
_BANNER_PRODUCT_NAME = re.compile(
    r"(wellness\s*com|stock\s*&\s*sales|item\s*description|reorder\s*:)",
    re.I,
)


def is_valid_stock_page_image(file_bytes: bytes) -> bool:
    """True when bytes look like a decodable raster image (JPEG/PNG/WebP/BMP/TIFF)."""
    if not file_bytes or len(file_bytes) < 24:
        return False
    head = file_bytes[:16]
    if head.startswith(b"\xff\xd8\xff"):
        return True
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if head[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
        return True
    if head[:2] == b"BM":
        return True
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return True
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(file_bytes))
        img.verify()
        return True
    except Exception:
        return False


def _looks_like_repeated_header_row(item: Dict[str, Any]) -> bool:
    name = str(item.get("product_name") or "").strip()
    if not name:
        return False
    if _REPEATED_HEADER_NAME.match(name):
        return True
    if _BANNER_PRODUCT_NAME.search(name):
        return True
    # Header rows rarely have any printed qty identity fields.
    qty_printed = any(
        printed_qty(item, f) is not None
        for f in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
    )
    if not qty_printed and name.lower() in {
        "product",
        "item",
        "particulars",
        "op.stk",
        "cl.stk",
    }:
        return True
    return False


def normalize_page_period_yyyy_mm(page: Dict[str, Any]) -> Optional[str]:
    """Canonical statement period key YYYY-MM from printed period_from/period_to.

    Exact day is ignored. Returns None when no usable printed date exists
    (continuation pages inherit the current group — never invent a month).
    """
    from services.sales_statement_extractor import _statement_month_key

    return _statement_month_key(page if isinstance(page, dict) else {})


def _page_column_header_norms(page: Dict[str, Any]) -> set:
    """Normalised Vision column headers on this page (empty when absent)."""
    from services.stock_header_resolver import normalize_header

    norms = set()
    rows = []
    if isinstance(page, dict):
        rows = page.get("rows") or page.get("line_items") or []
    for item in rows:
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        headers = extra.get("vision_column_headers") or []
        if not isinstance(headers, (list, tuple)):
            continue
        for h in headers:
            n = normalize_header(h)
            if n:
                norms.add(n)
        if norms:
            break
    return norms


def _page_stockist_group_key(page: Dict[str, Any]) -> str:
    from services.sales_statement_extractor import (
        _grouping_stockist_key,
        _is_statement_division_banner,
    )
    from services.stock_header_resolver import normalize_header

    key = _grouping_stockist_key(page if isinstance(page, dict) else {})
    # Himalaya division banners are not stockist boundaries — continuation.
    if key and _is_statement_division_banner(key):
        return ""
    raw_name = str((page or {}).get("stockist_name") or "")
    if raw_name and _is_statement_division_banner(raw_name):
        return ""
    # Vision sometimes copies a branch/column header (Pharmacy, Tot Sales)
    # into stockist_name. That is not a stockist boundary.
    if key:
        nk = normalize_header(key)
        if nk and nk in _page_column_header_norms(page if isinstance(page, dict) else {}):
            logger.info(
                "MULTI_PAGE_STOCKIST_SKIP_COLUMN_HEADER stockist=%s",
                key,
            )
            return ""
    return key


def _normalize_company_group_key(raw: Any) -> str:
    """Stable company/division key for multipage statement boundaries."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        from services.sales_statement_extractor import _detect_statement_division

        div = _detect_statement_division(text)
        if isinstance(div, dict):
            code = str(div.get("division_code") or "").strip().upper()
            if code:
                return code
    except Exception:
        pass
    key = re.sub(r"[^A-Z0-9]+", "", text.upper())
    key = re.sub(r"(?:DIVISION|DIVI|DIV)$", "", key)
    return key


def _page_company_group_key(page: Dict[str, Any]) -> str:
    """Printed company/division identity for a page extract (empty when absent)."""
    if not isinstance(page, dict):
        return ""
    raw = str(page.get("company_name") or "").strip()
    if not raw:
        totals = page.get("totals") if isinstance(page.get("totals"), dict) else {}
        extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
        raw = str(extra.get("company_name") or "").strip()
    return _normalize_company_group_key(raw)


def _page_has_money_footer(page: Dict[str, Any]) -> bool:
    """True when the page extract carries printed statement money totals."""
    if not isinstance(page, dict):
        return False
    totals = page.get("totals") if isinstance(page.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    for value in (
        totals.get("sales_value"),
        totals.get("closing_value"),
        totals.get("opening_value"),
    ):
        if value not in (None, ""):
            return True
    if extra.get("total_row_source"):
        return True
    for key in (
        "opening_value",
        "purchase_value",
        "receipts_value",
        "sales_value",
        "closing_value",
    ):
        if extra.get(key) not in (None, ""):
            return True
    return False


def _page_looks_self_contained(page: Dict[str, Any]) -> bool:
    """True when a page looks like a complete statement, not a bare continuation.

    Counts independent chrome signals (period, money footer, company, stockist).
    Continuation pages typically lack most of these and stay below the threshold.
    """
    if not isinstance(page, dict):
        return False
    signals = 0
    if normalize_page_period_yyyy_mm(page):
        signals += 1
    if _page_has_money_footer(page):
        signals += 1
    if _page_company_group_key(page):
        signals += 1
    if _page_stockist_group_key(page):
        signals += 1
    return signals >= 2


def _group_company_key(current: Dict[str, Any]) -> str:
    for page in reversed(list(current.get("pages") or [])):
        key = _page_company_group_key(page if isinstance(page, dict) else {})
        if key:
            return key
    return ""


def _should_split_self_contained_statement(
    current: Dict[str, Any],
    page: Dict[str, Any],
    *,
    request_id: str = "",
) -> bool:
    """Split when both pages are complete statements with different companies.

    Same stockist + same YYYY-MM alone is not enough to merge two division
    statements (e.g. ZANDRA vs ZENITH). Headerless continuations do not split.
    """
    if not is_self_contained_statement_split_enabled():
        return False
    pages = current.get("pages") or []
    prev = pages[-1] if pages else None
    if not isinstance(prev, dict) or not isinstance(page, dict):
        return False
    if not _page_looks_self_contained(prev) or not _page_looks_self_contained(page):
        return False
    prev_co = _group_company_key(current)
    new_co = _page_company_group_key(page)
    if not prev_co or not new_co or prev_co == new_co:
        return False
    logger.info(
        "MULTI_PAGE_SELF_CONTAINED_SPLIT request_id=%s page=%s "
        "prev_company=%s new_company=%s action=new_statement_group",
        request_id or "-",
        page.get("page_number"),
        prev_co,
        new_co,
    )
    return True


def group_pages_by_stockist_period(
    page_entries: Sequence[Dict[str, Any]],
    *,
    request_id: str = "",
) -> List[Dict[str, Any]]:
    """Group ordered page extract results by stockist identity + YYYY-MM.

    Same month/year (different days) stays one group. A different YYYY-MM
    starts a new statement group. Missing period/stockist on a page uses the
    current group (continuation fallback) — never invents a date.

    Self-contained pages with different printed company/division also start a
    new group (default ON) so two complete statements are not merged solely
    because they share stockist + calendar month.
    """
    groups: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    for page in page_entries:
        if not isinstance(page, dict):
            continue
        page_no = page.get("page_number")
        detected_period = normalize_page_period_yyyy_mm(page)
        detected_stockist = _page_stockist_group_key(page)
        logger.info(
            "MULTI_PAGE_PERIOD_DETECT request_id=%s page=%s detected_period=%s "
            "stockist_key=%s company_key=%s",
            request_id or "-",
            page_no,
            detected_period or "none",
            detected_stockist or "none",
            _page_company_group_key(page) or "none",
        )

        if current is None:
            current = {
                "period": detected_period,
                "stockist_key": detected_stockist or "",
                "pages": [page],
                "page_numbers": [page_no],
            }
            continue

        # Continuation: no independent period/stockist → stay in current group.
        period_compatible = (
            detected_period is None
            or current["period"] is None
            or detected_period == current["period"]
        )
        stockist_compatible = (
            not detected_stockist
            or not current["stockist_key"]
            or detected_stockist == current["stockist_key"]
        )

        if (
            period_compatible
            and stockist_compatible
            and not _should_split_self_contained_statement(
                current, page, request_id=request_id
            )
        ):
            if current["period"] is None and detected_period:
                current["period"] = detected_period
            if not current["stockist_key"] and detected_stockist:
                current["stockist_key"] = detected_stockist
            current["pages"].append(page)
            current["page_numbers"].append(page_no)
            logger.info(
                "MULTI_PAGE_PERIOD_GROUP request_id=%s page=%s action=continue_group "
                "period=%s pages=%s",
                request_id or "-",
                page_no,
                current["period"] or "none",
                current["page_numbers"],
            )
            continue

        logger.info(
            "MULTI_PAGE_PERIOD_BOUNDARY request_id=%s page=%s "
            "detected_period=%s previous_period=%s "
            "detected_stockist=%s previous_stockist=%s action=new_statement_group",
            request_id or "-",
            page_no,
            detected_period or "none",
            current["period"] or "none",
            detected_stockist or "none",
            current["stockist_key"] or "none",
        )
        groups.append(current)
        current = {
            "period": detected_period,
            "stockist_key": detected_stockist or "",
            "pages": [page],
            "page_numbers": [page_no],
        }

    if current is not None:
        groups.append(current)
        logger.info(
            "MULTI_PAGE_STATEMENT_GROUP request_id=%s period=%s stockist_key=%s "
            "pages=%s",
            request_id or "-",
            current["period"] or "none",
            current["stockist_key"] or "none",
            current["page_numbers"],
        )

    return groups


def _metadata_from_pages(pages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """First non-empty header fields; period span = min(from)/max(to) in group."""
    meta: Dict[str, Any] = {
        "stockist_name": None,
        "stockist_address": None,
        "company_name": None,
        "period_from": None,
        "period_to": None,
        "report_title": None,
    }
    from services.sales_statement_extractor import _normalize_date, _usable_period_date

    starts: List[str] = []
    ends: List[str] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        for key in (
            "stockist_name",
            "stockist_address",
            "company_name",
            "report_title",
        ):
            if page.get(key) and not meta.get(key):
                meta[key] = page.get(key)
        pf = _usable_period_date(page.get("period_from"))
        pt = _usable_period_date(page.get("period_to"))
        if pf is not None:
            iso = _normalize_date(str(pf))
            if iso:
                starts.append(iso)
        if pt is not None:
            iso = _normalize_date(str(pt))
            if iso:
                ends.append(iso)
        # Some pages only print one date used as both from/to.
        if pf is None and pt is not None:
            iso = _normalize_date(str(pt))
            if iso:
                starts.append(iso)
        if pt is None and pf is not None:
            iso = _normalize_date(str(pf))
            if iso:
                ends.append(iso)
    if starts:
        meta["period_from"] = min(starts)
    if ends:
        meta["period_to"] = max(ends)
    return meta


def _rows_from_page_entry(page: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = page.get("rows")
    if isinstance(rows, list):
        return [r for r in rows if isinstance(r, dict)]
    # Camera PDF path stores full extract dicts without a "rows" key.
    items = page.get("line_items") or []
    return [r for r in items if isinstance(r, dict)]


def _pick_printed_page_totals(pages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Combine printed TOTAL sales/closing values across pages.

    Identical values repeated on every page stay one grand total. Distinct
    page/section subtotals are summed. Prefer explicit printed section amount
    lists when present. Never invent — only use non-null printed totals.

    Marg ORIC OPENING|RECEIVE|ISSUE|CLOSING statements print one statement-level
    TOTAL on the last page — never sum page-1 line fills with that footer.

    STOCK AND SALES (CONSOLIDATED) Op.Qty/Op.Val also prints one statement Total
    on the last page — prefer that peel over summing incomplete page line fills.
    """
    # Prefer last page with a trusted ORIC / main_stock TOTAL peel.
    oric_pick: Optional[Dict[str, Any]] = None
    # CONSOLIDATED Op.Qty last-page Total: prefer full OCR peel (sales+closing)
    # over Vision that kept only Cls.Val or page line-sum sales.
    consolidated_peel_pick: Optional[Dict[str, Any]] = None
    consolidated_pick: Optional[Dict[str, Any]] = None
    consolidated_weak_pick: Optional[Dict[str, Any]] = None
    _consolidated_sources = {
        "consolidated_op_qty_val_total_ocr",
        "op_stk_rcpts_footer",
        "stock_sales_detail_total",
        "printed_footer",
        "labeled_stock_value_footer",
    }
    for page in pages:
        if not isinstance(page, dict):
            continue
        totals = page.get("totals") if isinstance(page.get("totals"), dict) else {}
        extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
        src = str(extra.get("total_row_source") or "")
        if src.startswith("main_stock"):
            if totals.get("closing_value") in (None, "") and totals.get(
                "sales_value"
            ) in (
                None,
                "",
            ):
                continue
            oric_pick = {
                "sales_value": totals.get("sales_value"),
                "closing_value": totals.get("closing_value"),
                "extra": dict(extra),
                "extraction_method": extra.get("extraction_method")
                or page.get("extraction_method"),
            }
            continue
        if src not in _consolidated_sources:
            continue
        if totals.get("closing_value") in (None, "") and totals.get("sales_value") in (
            None,
            "",
        ):
            continue
        cand = {
            "sales_value": totals.get("sales_value"),
            "closing_value": totals.get("closing_value"),
            "extra": dict(extra),
            "extraction_method": extra.get("extraction_method")
            or page.get("extraction_method"),
        }
        sales_src = str(extra.get("sales_value_source") or "")
        has_sales = cand.get("sales_value") not in (None, "")
        has_closing = cand.get("closing_value") not in (None, "")
        is_peel = (
            src == "consolidated_op_qty_val_total_ocr"
            or sales_src == "consolidated_op_qty_val_total_ocr"
        )
        if is_peel and has_sales and has_closing:
            consolidated_peel_pick = cand
            continue
        # Page-only line sums / closing-only Vision are weak — last-page Total
        # peel (when present) must win over them.
        if (not has_sales) or sales_src == "line_item_sum":
            consolidated_weak_pick = cand
            continue
        consolidated_pick = cand
    if oric_pick is not None:
        logger.info(
            "MULTIPAGE EXTRACTION printed_totals source=main_stock_oric "
            "sales=%s closing=%s",
            oric_pick.get("sales_value"),
            oric_pick.get("closing_value"),
        )
        return oric_pick
    consolidated_pick = (
        consolidated_peel_pick or consolidated_pick or consolidated_weak_pick
    )
    if consolidated_pick is not None:
        logger.info(
            "MULTIPAGE EXTRACTION printed_totals source=consolidated_op_qty_val "
            "sales=%s closing=%s total_row_source=%s",
            consolidated_pick.get("sales_value"),
            consolidated_pick.get("closing_value"),
            (consolidated_pick.get("extra") or {}).get("total_row_source"),
        )
        return consolidated_pick

    sales_vals: List[float] = []
    closing_vals: List[float] = []
    section_sales: List[float] = []
    section_closing: List[float] = []
    extra_bits: Dict[str, Any] = {}
    method = None
    for page in pages:
        if not isinstance(page, dict):
            continue
        totals = page.get("totals") if isinstance(page.get("totals"), dict) else {}
        extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
        # Prefer manufacturer section amount rows when the page already summed them.
        sections = extra.get("printed_section_amount_totals")
        if isinstance(sections, list) and sections:
            for sec in sections:
                if not isinstance(sec, dict):
                    continue
                try:
                    if sec.get("sales_value") is not None:
                        section_sales.append(float(sec.get("sales_value")))
                    if sec.get("closing_value") is not None:
                        section_closing.append(float(sec.get("closing_value")))
                except (TypeError, ValueError):
                    pass
        sv = totals.get("sales_value")
        cv = totals.get("closing_value")
        if sv is not None:
            try:
                sales_vals.append(float(sv))
            except (TypeError, ValueError):
                pass
        if cv is not None:
            try:
                closing_vals.append(float(cv))
            except (TypeError, ValueError):
                pass
        for key in (
            "opening_qty",
            "opening_value",
            "receipts_qty",
            "receipts_value",
            "sales_qty",
            "closing_qty",
            "layout",
            "printed_amount_total_sales_value",
            "printed_amount_total_closing_value",
        ):
            if extra.get(key) is not None:
                extra_bits[key] = extra.get(key)
        if isinstance(sections, list) and sections:
            prev = list(extra_bits.get("printed_section_amount_totals") or [])
            prev.extend(sec for sec in sections if isinstance(sec, dict))
            extra_bits["printed_section_amount_totals"] = prev
        page_method = extra.get("extraction_method") or page.get("extraction_method")
        if page_method:
            # Prefer Detail Op.Qty method over later SSA misroutes on
            # headerless continuation pages.
            if method is None or (
                "stock_sales_op_qty_val" in str(page_method)
                and "stock_sales_op_qty_val" not in str(method or "")
            ):
                method = page_method
            elif "stock_sales_op_qty_val" not in str(method or ""):
                method = page_method

    def _combine(vals: List[float]) -> Optional[float]:
        if not vals:
            return None
        rounded = [round(v, 2) for v in vals]
        if len(set(rounded)) == 1:
            return rounded[0]
        return round(sum(rounded), 2)

    # Section rows are the printed manufacturer subtotals — prefer their sum.
    sales_value = _combine(section_sales) if section_sales else _combine(sales_vals)
    closing_value = (
        _combine(section_closing) if section_closing else _combine(closing_vals)
    )
    if section_sales:
        extra_bits["printed_amount_total_sales_value"] = round(sum(section_sales), 2)
    if section_closing:
        extra_bits["printed_amount_total_closing_value"] = round(
            sum(section_closing), 2
        )
    logger.info(
        "MULTIPAGE EXTRACTION printed_totals sales=%s closing=%s "
        "section_rows=%s page_totals=%s",
        sales_value,
        closing_value,
        len(section_sales),
        len(sales_vals),
    )
    return {
        "sales_value": sales_value,
        "closing_value": closing_value,
        "extra": extra_bits,
        "extraction_method": method,
    }


def build_statement_from_page_group(
    group: Dict[str, Any],
    *,
    source_file: str,
    source_format: str,
    request_id: str = "",
) -> Dict[str, Any]:
    """Resolve cross-page product rows within one stockist+YYYY-MM group."""
    pages = list(group.get("pages") or [])
    page_numbers = [p for p in (group.get("page_numbers") or []) if p is not None]
    all_items: List[Dict[str, Any]] = []
    for page in pages:
        for row in _rows_from_page_entry(page):
            all_items.append(row)

    page_span = len(page_numbers) if page_numbers else max(1, len(pages))
    resolved, dedup_diag = resolve_cross_page_product_rows(
        all_items, page_count=page_span
    )
    # MediVision Op/WSale: scrub Sa-val-in-Jul and Cl-qty-in-nm60 after merge.
    try:
        from services.sales_statement_extractor import (
            _repair_medivision_cl_qty_parked_in_nm60,
            _repair_medivision_held_opening_blank_closing,
            _repair_medivision_op_wsale_sales,
            _repair_medivision_spurious_closing_on_empty_row,
            _scrub_medivision_money_parked_in_qty_extras,
        )

        for _it in resolved:
            if not isinstance(_it, dict):
                continue
            _ex = _it.get("extra") if isinstance(_it.get("extra"), dict) else {}
            if str(_ex.get("layout") or "") != "medivision_op_wsale":
                continue
            _scrub_medivision_money_parked_in_qty_extras(_it)
            _repair_medivision_op_wsale_sales(_it)
            _repair_medivision_cl_qty_parked_in_nm60(_it)
            _repair_medivision_spurious_closing_on_empty_row(_it)
            _repair_medivision_held_opening_blank_closing(_it)
            _scrub_medivision_money_parked_in_qty_extras(_it)
    except Exception:
        pass
    meta = _metadata_from_pages(pages)
    printed_totals = _pick_printed_page_totals(pages)
    extra = {
        "statement_month": group.get("period"),
        "multipage_group_pages": list(page_numbers),
        "cross_page_dedup": dedup_diag,
    }
    for key, value in (printed_totals.get("extra") or {}).items():
        if value is not None:
            extra[key] = value
    if printed_totals.get("extraction_method"):
        extra["extraction_method"] = printed_totals["extraction_method"]
        # Only stamp the SSA dump layout when a page actually used an SSA method.
        # SALE-1 / vision_table multipage merges must keep their own layout.
        _printed_method = str(printed_totals.get("extraction_method") or "")
        if _printed_method.startswith("ssa_"):
            extra["layout"] = "ssa_opening_receipt_issue_value"
        elif "rate_qty_value" in _printed_method:
            extra["layout"] = "rate_qty_value"
        elif printed_totals.get("extra", {}).get("layout"):
            extra["layout"] = printed_totals["extra"]["layout"]

    if "stock_sales_op_qty_val" in str(extra.get("extraction_method") or ""):
        extra["layout"] = extra.get("layout") or "stock_sales_op_qty_val"
    statement: Dict[str, Any] = {
        "source_file": source_file,
        "source_format": source_format,
        "stockist_name": meta.get("stockist_name"),
        "stockist_address": meta.get("stockist_address"),
        "company_name": meta.get("company_name"),
        "period_from": meta.get("period_from"),
        "period_to": meta.get("period_to"),
        "report_title": meta.get("report_title"),
        "line_items": resolved,
        "totals": {
            "sales_value": printed_totals.get("sales_value"),
            "closing_value": printed_totals.get("closing_value"),
            "extra": extra,
        },
    }
    # Detail: page Vision Total-rows are often incomplete; prefer higher of
    # combined page totals vs full multipage line sum (never invent).
    try:
        from services.sales_statement_extractor import _sanitize_compute_totals

        if "stock_sales_op_qty_val" in str(extra.get("extraction_method") or ""):
            _sanitize_compute_totals(statement)
    except Exception:
        pass
    logger.info(
        "MULTI_PAGE_GROUP_BUILT request_id=%s period=%s pages=%s "
        "line_items=%s sales_value=%s closing_value=%s",
        request_id or "-",
        group.get("period") or "none",
        page_numbers,
        len(resolved),
        (statement.get("totals") or {}).get("sales_value"),
        (statement.get("totals") or {}).get("closing_value"),
    )
    return statement


def extract_multipage_image_stock_statement(
    pages: Sequence[Tuple[str, bytes]],
    *,
    request_id: str = "",
    stockist_id: Optional[str] = None,
    month: Optional[str] = None,
    parse_image_fn=None,
    max_pages: int = _MAX_MULTI_PAGE_IMAGES,
) -> Dict[str, Any]:
    """Extract stock statement(s) from ordered page images in a single request.

    Pages are processed sequentially via the existing image path (_parse_image /
    Geometry V3). Pages are grouped by stockist + calendar month (YYYY-MM);
    same-month days stay one statement unless both pages are self-contained
    with different printed company/division. Cross-page product reconciliation
    runs per statement group via resolve_cross_page_product_rows.
    """
    t0 = time.perf_counter()
    page_count = len(pages)
    logger.info(
        "MULTI_PAGE_REQUEST_RECEIVED request_id=%s page_count=%s stockist_id=%s "
        "month=%s max_pages=%s",
        request_id or "-",
        page_count,
        stockist_id or "-",
        month or "-",
        max_pages,
    )
    if page_count < 1:
        raise MultiPageImageExtractionError(
            page_number=0,
            message="At least one page image is required",
            error="validation_failed",
        )
    if page_count > max_pages:
        raise MultiPageImageExtractionError(
            page_number=0,
            message=f"Maximum {max_pages} pages allowed; received {page_count}",
            error="too_many_pages",
        )

    if parse_image_fn is None:
        from services.sales_statement_extractor import _parse_image

        parse_image_fn = _parse_image

    page_results: List[Dict[str, Any]] = []
    all_items: List[Dict[str, Any]] = []
    geometry_pages = 0
    vision_pages = 0
    gemini_calls = 0
    # Stock and Sales Detail Op.Qty/Op.Val: continuation pages often reprint
    # only data rows (no title). Inherit Detail Vision from the prior page
    # unless a different letterhead / PharmAssist chrome is present.
    prior_detail_op_qty_val = False
    # STOCK & SALES ANALYSIS qty/value: a last photo can be a header-less
    # strip of rows plus the grand TOTAL (#28906 page 2). Generic readers
    # see no columns there; reuse the prior page's SSA reader.
    prior_ssa_qty_value = False

    def _try_ssa_qty_value_continuation(
        file_bytes: bytes, filename: str, ext: str
    ) -> Optional[Dict[str, Any]]:
        """Header-less later page of a qty/value statement. One budgeted read."""
        try:
            from services.sales_statement_extractor import (
                _extract_ssa_qty_value_vision,
                _ocr_image_to_text,
                _sales_gemini_budget_open,
                _ssa_qty_value_recon_ratio,
            )

            if not _sales_gemini_budget_open():
                logger.info(
                    "MULTI_PAGE_SSA_CONTINUATION status=skip_budget file=%s",
                    filename,
                )
                return None
            peek = _ocr_image_to_text(file_bytes, psm=6, enhance=False) or ""
            # Page with its own column header goes through the normal path.
            if re.search(r"OPENING|RECEIPT|ITEM\s+DESC|CLOSING", peek, re.I):
                return None
            result = _extract_ssa_qty_value_vision(file_bytes, filename, ext)
        except Exception as exc:
            logger.info("MULTI_PAGE_SSA_CONTINUATION failed file=%s: %s", filename, exc)
            return None
        if not result or not result.get("line_items"):
            return None
        if _ssa_qty_value_recon_ratio(result) < 0.9:
            return None
        result.setdefault("totals", {}).setdefault("extra", {})[
            "multipage_ssa_continuation"
        ] = True
        return result

    def _multipage_detail_continuation_enabled() -> bool:
        raw = os.getenv("STOCK_MULTIPAGE_DETAIL_CONTINUATION", "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _page_is_detail_op_qty_val(result: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(result, dict):
            return False
        extra = (result.get("totals") or {}).get("extra") or {}
        method = str(extra.get("extraction_method") or "")
        layout = str(extra.get("layout") or "")
        return "stock_sales_op_qty_val" in method or layout.startswith(
            "stock_sales_op_qty_val"
        )

    def _peek_blocks_detail_continuation(file_bytes: bytes) -> bool:
        """True when this page is a new PharmAssist / other letterhead statement."""
        try:
            from services.stock_direct_vision import (
                _layout_header_text,
                _has_pharmassist_stock_sale_headers,
                _looks_like_stock_sales_detail_report_title,
            )

            peek = _layout_header_text(file_bytes) or ""
            if _has_pharmassist_stock_sale_headers(peek):
                return True
            # Fresh Detail title is fine (still Detail) — do not block.
            if _looks_like_stock_sales_detail_report_title(peek):
                return False
            if re.search(
                r"Stock\s+and\s+Sale\s+Report|For\s+Manufacturer\s*:|"
                r"\bSep\b.*\bAug\b|\bJul\b.*\bJun\b",
                peek,
                re.I | re.S,
            ):
                return True
        except Exception:
            return False
        return False

    def _try_detail_continuation(
        file_bytes: bytes, filename: str, ext: str
    ) -> Optional[Dict[str, Any]]:
        try:
            from services.stock_direct_vision import (
                extract_stock_sales_op_qty_val_direct_vision,
                is_stock_vision_locked,
            )

            detail = extract_stock_sales_op_qty_val_direct_vision(
                file_bytes,
                filename,
                ext,
                reason="multipage_detail_continuation",
                # Allow repair when money_without_qty soft-fails (P/S/Cl shifts).
                max_attempts=2,
            )
            if (
                detail
                and detail.get("line_items")
                and is_stock_vision_locked(detail)
                and len(detail.get("line_items") or []) >= 3
            ):
                extra = detail.setdefault("totals", {}).setdefault("extra", {})
                extra["multipage_detail_continuation"] = True
                return detail
        except Exception as exc:
            logger.info(
                "MULTI_PAGE_DETAIL_CONTINUATION skipped file=%s err=%s",
                filename,
                type(exc).__name__,
            )
        return None

    for idx, (filename, file_bytes) in enumerate(pages):
        page_no = idx + 1
        safe_name = str(filename or f"page_{page_no}.jpg")
        logger.info(
            "MULTI_PAGE_PAGE_RECEIVED request_id=%s page_number=%s page_count=%s "
            "filename=%s bytes=%s",
            request_id or "-",
            page_no,
            page_count,
            safe_name,
            len(file_bytes or b""),
        )
        if not file_bytes:
            logger.info(
                "MULTI_PAGE_EXTRACTION_FAILED request_id=%s page_number=%s "
                "page_count=%s filename=%s error=empty_page",
                request_id or "-",
                page_no,
                page_count,
                safe_name,
            )
            raise MultiPageImageExtractionError(
                page_number=page_no,
                message=f"Unable to process page {page_no}: empty file",
                error="empty_page",
            )
        if not is_valid_stock_page_image(file_bytes):
            logger.info(
                "MULTI_PAGE_EXTRACTION_FAILED request_id=%s page_number=%s "
                "page_count=%s filename=%s error=invalid_image",
                request_id or "-",
                page_no,
                page_count,
                safe_name,
            )
            raise MultiPageImageExtractionError(
                page_number=page_no,
                message=f"Unable to process page {page_no}: invalid image",
                error="invalid_image",
            )

        ext = ".jpg"
        lower = safe_name.lower()
        if lower.endswith(".png"):
            ext = ".png"
        elif lower.endswith(".webp"):
            ext = ".webp"
        elif lower.endswith((".tif", ".tiff")):
            ext = ".tiff"
        elif lower.endswith(".bmp"):
            ext = ".bmp"

        page_t0 = time.perf_counter()
        logger.info(
            "MULTI_PAGE_PAGE_EXTRACTION_STARTED request_id=%s page_number=%s "
            "page_count=%s filename=%s",
            request_id or "-",
            page_no,
            page_count,
            safe_name,
        )
        try:
            page_result = None
            if (
                _multipage_detail_continuation_enabled()
                and prior_detail_op_qty_val
                and not _peek_blocks_detail_continuation(file_bytes)
            ):
                page_result = _try_detail_continuation(file_bytes, safe_name, ext)
                if page_result is not None:
                    logger.info(
                        "MULTI_PAGE_DETAIL_CONTINUATION request_id=%s "
                        "page_number=%s rows=%s",
                        request_id or "-",
                        page_no,
                        len(page_result.get("line_items") or []),
                    )
            if page_result is None and prior_ssa_qty_value:
                page_result = _try_ssa_qty_value_continuation(
                    file_bytes, safe_name, ext
                )
                if page_result is not None:
                    logger.info(
                        "MULTI_PAGE_SSA_CONTINUATION request_id=%s page_number=%s rows=%s",
                        request_id or "-",
                        page_no,
                        len(page_result.get("line_items") or []),
                    )
            if page_result is None:
                page_result = parse_image_fn(file_bytes, safe_name, ext)
            try:
                from services.sales_statement_extractor import (
                    _fill_printed_report_period_from_ocr,
                )

                page_result = _fill_printed_report_period_from_ocr(
                    page_result, image_bytes=file_bytes
                )
            except Exception:
                pass
            # Last-page CONSOLIDATED Total bar (Op.Val/P.Val/S.Val/Cls.Val).
            # _parse_image may keep only closing; peel sales/opening here so
            # multipage merge surfaces the printed statement Total.
            # Pass real page_no — OCR policy keys bands by page; page="1" reuse
            # made continuation Total peels return the first page's empty band.
            try:
                from services.sales_statement_extractor import (
                    _apply_consolidated_op_qty_val_printed_total,
                )

                page_result = _apply_consolidated_op_qty_val_printed_total(
                    page_result,
                    file_bytes=file_bytes,
                    ocr_hint="",
                    page=str(page_no),
                )
            except Exception:
                pass
        except Exception as exc:
            logger.info(
                "MULTI_PAGE_EXTRACTION_FAILED request_id=%s page_number=%s "
                "page_count=%s filename=%s error=page_processing_failed "
                "exc=%s duration=%.3f",
                request_id or "-",
                page_no,
                page_count,
                safe_name,
                type(exc).__name__,
                time.perf_counter() - page_t0,
            )
            raise MultiPageImageExtractionError(
                page_number=page_no,
                message=f"Unable to process page {page_no}",
                error="page_processing_failed",
            ) from exc

        if not isinstance(page_result, dict):
            raise MultiPageImageExtractionError(
                page_number=page_no,
                message=f"Unable to process page {page_no}",
                error="page_processing_failed",
            )

        extra = (page_result.get("totals") or {}).get("extra") or {}
        if extra.get("extraction_failed"):
            raise MultiPageImageExtractionError(
                page_number=page_no,
                message=f"Unable to process page {page_no}",
                error="page_processing_failed",
            )

        method = str(extra.get("extraction_method") or "")
        if "geometry" in method:
            geometry_pages += 1
        elif "vision" in method or extra.get("vision_called"):
            vision_pages += 1
        gemini_calls += int(extra.get("gemini_calls") or 0)
        if _page_is_detail_op_qty_val(page_result):
            # Keep inheriting for later headerless Detail pages even if an
            # intervening PharmAssist sheet was mixed into the upload.
            prior_detail_op_qty_val = True
        if method.startswith("ssa_qty_value"):
            prior_ssa_qty_value = True

        page_rows: List[Dict[str, Any]] = []
        for it in page_result.get("line_items") or []:
            if not isinstance(it, dict):
                continue
            stamped = stamp_page_number(deepcopy(it), page_no)
            if _looks_like_repeated_header_row(stamped):
                continue
            page_rows.append(stamped)
            all_items.append(stamped)

        page_duration = time.perf_counter() - page_t0
        page_totals = (
            page_result.get("totals")
            if isinstance(page_result.get("totals"), dict)
            else {}
        )
        # Detail pages: when Vision Total-row money is missing, surface line sums
        # so multipage merge still carries sales/closing totals.
        if _page_is_detail_op_qty_val(page_result):
            if page_totals.get("sales_value") is None:
                line_sv = sum(
                    float(r.get("sales_value") or 0)
                    for r in page_rows
                    if isinstance(r, dict)
                )
                if line_sv > 0:
                    page_totals["sales_value"] = round(line_sv, 2)
                    extra = dict(extra) if isinstance(extra, dict) else {}
                    extra["sales_value_source"] = "line_item_sum"
            if page_totals.get("closing_value") is None:
                line_cv = sum(
                    float(r.get("closing_value") or 0)
                    for r in page_rows
                    if isinstance(r, dict)
                )
                if line_cv > 0:
                    page_totals["closing_value"] = round(line_cv, 2)
                    extra = dict(extra) if isinstance(extra, dict) else {}
                    extra["closing_value_source"] = "line_item_sum"
        page_entry = {
            "page_number": page_no,
            "filename": safe_name,
            "rows": page_rows,
            "line_item_count": len(page_rows),
            "duration": round(page_duration, 3),
            "extraction_method": method or None,
            "stockist_name": page_result.get("stockist_name"),
            "company_name": page_result.get("company_name"),
            "period_from": page_result.get("period_from"),
            "period_to": page_result.get("period_to"),
            "report_title": page_result.get("report_title"),
            "stockist_address": page_result.get("stockist_address"),
            # Keep printed TOTAL footer so group merge / self-contained split
            # can see sales/closing/opening money chrome.
            "totals": {
                "opening_value": page_totals.get("opening_value"),
                "sales_value": page_totals.get("sales_value"),
                "closing_value": page_totals.get("closing_value"),
                "extra": dict(extra) if isinstance(extra, dict) else {},
            },
        }
        page_results.append(page_entry)
        logger.info(
            "MULTI_PAGE_PAGE_EXTRACTION_COMPLETED request_id=%s page_number=%s "
            "page_count=%s filename=%s duration=%.3f line_item_count=%s",
            request_id or "-",
            page_no,
            page_count,
            safe_name,
            page_duration,
            len(page_rows),
        )

    groups = group_pages_by_stockist_period(page_results, request_id=request_id)
    logger.info(
        "MULTI_PAGE_RECONCILIATION_STARTED request_id=%s page_count=%s "
        "statement_groups=%s line_item_count=%s",
        request_id or "-",
        page_count,
        len(groups),
        len(all_items),
    )
    recon_t0 = time.perf_counter()
    source_name = pages[0][0] if pages else "multipage"
    group_statements = [
        build_statement_from_page_group(
            group,
            source_file=source_name,
            source_format="image_multipage",
            request_id=request_id,
        )
        for group in groups
    ]
    # Fallback: statement Total often prints only on the last continuation
    # page (Op.Val|P.Val|S.Val|Cls.Val). If merge still has null / page-only
    # line-sum sales, OCR-peel only that stockist group's page images
    # last→first (layout family, not stockist-named).
    try:
        from services.sales_statement_extractor import (
            _apply_consolidated_op_qty_val_printed_total,
        )

        for stmt, group in zip(group_statements, groups):
            if not isinstance(stmt, dict) or not isinstance(group, dict):
                continue
            tot = stmt.get("totals") if isinstance(stmt.get("totals"), dict) else {}
            tex = tot.get("extra") if isinstance(tot.get("extra"), dict) else {}
            sales_src = str(tex.get("sales_value_source") or "")
            already_peeled = str(tex.get("total_row_source") or "") == (
                "consolidated_op_qty_val_total_ocr"
            ) and tot.get("sales_value") not in (None, "")
            need_peel = (not already_peeled) and (
                tot.get("sales_value") in (None, "")
                or sales_src in {"", "line_item_sum"}
            )
            if not need_peel:
                continue
            group_page_nos = {
                int(p)
                for p in (group.get("page_numbers") or [])
                if p is not None and str(p).strip().isdigit()
            }
            for idx in range(len(pages) - 1, -1, -1):
                page_no = idx + 1
                if group_page_nos and page_no not in group_page_nos:
                    continue
                _fname, raw = pages[idx]
                before_sv = tot.get("sales_value")
                _apply_consolidated_op_qty_val_printed_total(
                    stmt,
                    file_bytes=raw or b"",
                    ocr_hint="",
                    page=str(page_no),
                )
                tot = stmt.get("totals") if isinstance(stmt.get("totals"), dict) else {}
                tex = tot.get("extra") if isinstance(tot.get("extra"), dict) else {}
                if (
                    tot.get("sales_value") not in (None, "")
                    and str(tex.get("sales_value_source") or "")
                    == "consolidated_op_qty_val_total_ocr"
                ):
                    logger.info(
                        "MULTIPAGE EXTRACTION consolidated_total_fallback "
                        "request_id=%s stockist_key=%s page=%s sales=%s "
                        "closing=%s before_sales=%s",
                        request_id or "-",
                        group.get("stockist_key") or "none",
                        page_no,
                        tot.get("sales_value"),
                        tot.get("closing_value"),
                        before_sv,
                    )
                    break
    except Exception as exc:
        logger.info(
            "MULTIPAGE EXTRACTION consolidated_total_fallback_skip err=%s",
            type(exc).__name__,
        )
    logger.info(
        "MULTI_PAGE_RECONCILIATION_COMPLETED request_id=%s page_count=%s "
        "duration=%.3f statement_groups=%s",
        request_id or "-",
        page_count,
        time.perf_counter() - recon_t0,
        len(group_statements),
    )

    engine = (
        "geometry_v3"
        if geometry_pages > 0
        else ("vision_table" if vision_pages > 0 else "image_multipage")
    )
    any_geo = geometry_pages > 0
    any_vision = vision_pages > 0
    shared_extra = {
        "extraction_method": (
            "geometry_cell_ocr"
            if any_geo
            else ("vision_table" if any_vision else "image_multipage")
        ),
        "extraction_engine": engine,
        "multi_page": True,
        "is_multi_page": True,
        "page_count": page_count,
        "pages_processed": len(page_results),
        "geometry_pages": geometry_pages,
        "vision_pages": vision_pages,
        "gemini_calls": gemini_calls,
        "image_multipage": True,
        "geometry_cell_ocr_final": bool(any_geo),
        "vision_table_final": bool(any_geo or any_vision),
        "skip_post_pipeline_gemini": True,
        "geometry_skipped_vision_table": bool(any_geo),
        "geometry_called": geometry_pages > 0,
        "vision_called": vision_pages > 0,
        "stockist_id": stockist_id,
        "month": month,
        "processing_time_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "period_group_count": len(group_statements),
    }

    if len(group_statements) > 1:
        for stmt in group_statements:
            tex = (stmt.get("totals") or {}).setdefault("extra", {})
            if isinstance(tex, dict):
                tex.update(
                    {
                        k: v
                        for k, v in shared_extra.items()
                        if k
                        not in (
                            "statement_count",
                            "final_statement_count",
                            "external_extraction_request_count",
                        )
                    }
                )
                tex["statement_count"] = 1
        payload: Dict[str, Any] = {
            "success": True,
            "is_multi_page": True,
            "multi_statement": True,
            "statement_count": len(group_statements),
            "statements": group_statements,
            "page_count": page_count,
            "pages_processed": len(page_results),
            "extraction_engine": engine,
            "source_file": source_name,
            "source_format": "image_multipage",
            "stockist_id": stockist_id,
            "month": month,
            "page_results": page_results,
            "line_items": [],
            "totals": {
                "sales_value": None,
                "closing_value": None,
                "extra": {
                    **shared_extra,
                    "statement_count": len(group_statements),
                    "final_statement_count": len(group_statements),
                    "external_extraction_request_count": 1,
                    "period_groups": [
                        {
                            "period": g.get("period"),
                            "pages": list(g.get("page_numbers") or []),
                        }
                        for g in groups
                    ],
                },
            },
        }
        logger.info(
            "MULTI_PAGE_EXTRACTION_COMPLETED request_id=%s page_count=%s "
            "pages_processed=%s duration=%.3f statement_count=%s "
            "extraction_engine=%s",
            request_id or "-",
            page_count,
            len(page_results),
            time.perf_counter() - t0,
            len(group_statements),
            engine,
        )
        return payload

    # Single stockist+month group — preserve prior flat multipage contract.
    primary = group_statements[0] if group_statements else {
        "line_items": [],
        "totals": {"extra": {}},
    }
    resolved = list(primary.get("line_items") or [])
    primary_totals = (
        primary.get("totals") if isinstance(primary.get("totals"), dict) else {}
    )
    primary_extra = (
        primary_totals.get("extra")
        if isinstance(primary_totals.get("extra"), dict)
        else {}
    )
    dedup_diag = primary_extra.get("cross_page_dedup") or {}
    method = primary_extra.get("extraction_method") or shared_extra.get(
        "extraction_method"
    )
    # Prefer Detail Op.Qty method stamped on the group over a later SSA page
    # that only won because continuation chrome was blank.
    if "stock_sales_op_qty_val" in str(method or ""):
        engine = "stock_sales_op_qty_val_vision"
        shared_extra["extraction_method"] = method
        shared_extra["extraction_engine"] = engine
        shared_extra["layout"] = primary_extra.get("layout") or "stock_sales_op_qty_val"
        shared_extra["vision_table_final"] = False
    elif method and str(method).startswith("ssa_"):
        engine = "ssa_qty_value_vision"
        shared_extra["extraction_method"] = method
        shared_extra["extraction_engine"] = engine
        shared_extra["vision_table_final"] = False
    merged_extra = {
        **shared_extra,
        "statement_count": 1,
        "final_statement_count": 1,
        "external_extraction_request_count": 1,
        "cross_page_dedup": dedup_diag,
    }
    for key in (
        "opening_qty",
        "opening_value",
        "receipts_qty",
        "receipts_value",
        "purchase_value",
        "sales_qty",
        "closing_qty",
        "layout",
        "total_row_source",
        "sales_value_source",
        "closing_value_source",
    ):
        if primary_extra.get(key) is not None:
            merged_extra[key] = primary_extra.get(key)
    merged: Dict[str, Any] = {
        "success": True,
        "is_multi_page": True,
        "page_count": page_count,
        "pages_processed": len(page_results),
        "extraction_engine": engine,
        "source_file": source_name,
        "source_format": "image_multipage",
        "stockist_id": stockist_id,
        "month": month,
        "stockist_name": primary.get("stockist_name"),
        "stockist_address": primary.get("stockist_address"),
        "company_name": primary.get("company_name"),
        "period_from": primary.get("period_from"),
        "period_to": primary.get("period_to"),
        "report_title": primary.get("report_title"),
        "line_items": resolved,
        "page_results": page_results,
        "totals": {
            "sales_value": primary_totals.get("sales_value"),
            "closing_value": primary_totals.get("closing_value"),
            "extra": merged_extra,
        },
    }
    logger.info(
        "MULTI_PAGE_EXTRACTION_COMPLETED request_id=%s page_count=%s "
        "pages_processed=%s duration=%.3f line_item_count=%s "
        "extraction_engine=%s",
        request_id or "-",
        page_count,
        len(page_results),
        time.perf_counter() - t0,
        len(resolved),
        engine,
    )
    return merged


def _vision_first_enabled() -> bool:
    return os.getenv("STOCK_VISION_FIRST", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def parse_camera_multipage_stock_pdf(
    file_bytes: bytes,
    filename: str,
    *,
    parse_image_fn=None,
    max_pages: int = 20,
    zoom: float = 2.0,
) -> Optional[Dict[str, Any]]:
    """Extract each PDF page via existing image path, then resolve cross-page rows.

    Returns None when this path should not claim the file (caller continues).
    """
    if not is_multipage_camera_pdf_enabled():
        return None

    try:
        import fitz
    except ImportError:
        return None

    t0 = time.perf_counter()
    doc = fitz.open(stream=file_bytes, filetype="pdf")
    try:
        if not pdf_is_image_only_multipage(doc):
            logger.info(
                "STOCK_MULTIPAGE file=%s status=skip reason=text_pdf_not_image_only",
                filename,
            )
            return None
        page_count = int(doc.page_count or 0)
        if page_count < 2 or page_count > max_pages:
            logger.info(
                "STOCK_MULTIPAGE file=%s status=skip reason=page_count=%s",
                filename,
                page_count,
            )
            return None

        if parse_image_fn is None:
            # Late import avoids circular import at module load.
            from services.sales_statement_extractor import _parse_image

            parse_image_fn = _parse_image

        # Vision-first: slightly higher DPI for small printed digits.
        # (Avoid >=3.0 full-page zoom — it has regressed leading-row association.)
        if _vision_first_enabled() and zoom < 2.5:
            zoom = 2.5

        page_results: List[Dict[str, Any]] = []
        geometry_pages = 0
        vision_pages = 0
        gemini_calls = 0
        vision_pages_ok = 0
        vision_pages_failed = 0
        all_items: List[Dict[str, Any]] = []
        # RATE|OPENING|RECEIPT|ISSUE|CLOSING qty+value: page-2 often reprints
        # rows without headers — keep that layout instead of generic vision.
        prior_rate_qty_value = False

        def _page_is_rate_qty_value(result: Optional[Dict[str, Any]]) -> bool:
            if not isinstance(result, dict):
                return False
            extra = (result.get("totals") or {}).get("extra") or {}
            method = str(extra.get("extraction_method") or "")
            layout = str(extra.get("layout") or "")
            return "rate_qty_value" in method or layout == "rate_qty_value"

        def _try_rate_qty_value_continuation(
            file_bytes: bytes, page_name: str
        ) -> Optional[Dict[str, Any]]:
            try:
                from services.sales_statement_extractor import (
                    _extract_rate_qty_value_vision,
                    _parse_rate_qty_value_image,
                )

                ocr = _parse_rate_qty_value_image(
                    file_bytes, page_name, ".png", skip_ocr_gate=True
                )
                if ocr and len(ocr.get("line_items") or []) >= 3:
                    tex = ocr.setdefault("totals", {}).setdefault("extra", {})
                    if isinstance(tex, dict):
                        tex["multipage_rate_qty_value_continuation"] = True
                    return ocr
                vision = _extract_rate_qty_value_vision(
                    file_bytes, page_name, ".png", skip_ocr_gate=True
                )
                if vision and len(vision.get("line_items") or []) >= 3:
                    tex = vision.setdefault("totals", {}).setdefault("extra", {})
                    if isinstance(tex, dict):
                        tex["multipage_rate_qty_value_continuation"] = True
                    return vision
            except Exception as exc:
                logger.info(
                    "STOCK_MULTIPAGE rate_qty_value continuation skipped "
                    "page=%s err=%s",
                    page_name,
                    type(exc).__name__,
                )
            return None

        for page_index in range(page_count):
            page_no = page_index + 1
            png = render_pdf_page_png(doc, page_index, zoom=zoom)
            page_name = f"{filename}#page{page_no}"
            try:
                page_result = None
                if prior_rate_qty_value:
                    page_result = _try_rate_qty_value_continuation(png, page_name)
                    if page_result is not None:
                        logger.info(
                            "STOCK_MULTIPAGE rate_qty_value continuation "
                            "page=%s rows=%s",
                            page_no,
                            len(page_result.get("line_items") or []),
                        )
                if page_result is None:
                    page_result = parse_image_fn(png, page_name, ".png")
            except Exception as exc:
                logger.info(
                    "STOCK_MULTIPAGE page=%s extract_failed err=%s",
                    page_no,
                    type(exc).__name__,
                )
                page_result = {
                    "line_items": [],
                    "totals": {
                        "extra": {
                            "extraction_error": type(exc).__name__,
                            "vision_page_status": "failed",
                        }
                    },
                }
            if not isinstance(page_result, dict):
                page_result = {"line_items": []}

            extra = (page_result.get("totals") or {}).get("extra") or {}
            if not isinstance(extra, dict):
                extra = {}
                page_result.setdefault("totals", {})["extra"] = extra
            method = str(extra.get("extraction_method") or "")
            n_items = len(page_result.get("line_items") or [])
            if extra.get("extraction_error") or (
                _vision_first_enabled()
                and n_items < 1
                and extra.get("vision_page_status") != "ok"
            ):
                extra["vision_page_status"] = "failed"
                vision_pages_failed += 1
            elif n_items >= 1:
                extra.setdefault("vision_page_status", "ok")
                vision_pages_ok += 1
            if "geometry" in method:
                geometry_pages += 1
            elif "vision" in method or extra.get("vision_called"):
                vision_pages += 1
            gemini_calls += int(extra.get("gemini_calls") or 0)
            if _page_is_rate_qty_value(page_result):
                prior_rate_qty_value = True

            for it in page_result.get("line_items") or []:
                if not isinstance(it, dict):
                    continue
                stamped = stamp_page_number(deepcopy(it), page_no)
                all_items.append(stamped)

            # Normalize to the same page-entry shape used by image multipage grouping.
            page_entry = {
                "page_number": page_no,
                "filename": page_name,
                "rows": [
                    stamp_page_number(deepcopy(it), page_no)
                    for it in (page_result.get("line_items") or [])
                    if isinstance(it, dict)
                ],
                "line_item_count": len(page_result.get("line_items") or []),
                "extraction_method": method or None,
                "stockist_name": page_result.get("stockist_name"),
                "company_name": page_result.get("company_name"),
                "period_from": page_result.get("period_from"),
                "period_to": page_result.get("period_to"),
                "report_title": page_result.get("report_title"),
                "stockist_address": page_result.get("stockist_address"),
                "line_items": page_result.get("line_items") or [],
                "totals": page_result.get("totals") or {},
            }
            page_results.append(page_entry)

        if len(all_items) < 1:
            return None

        groups = group_pages_by_stockist_period(
            page_results, request_id=str(filename or "")
        )
        group_statements = [
            build_statement_from_page_group(
                group,
                source_file=filename,
                source_format="pdf",
                request_id=str(filename or ""),
            )
            for group in groups
        ]

        any_geo_final = any(
            bool(((pr.get("totals") or {}).get("extra") or {}).get("geometry_cell_ocr_final"))
            for pr in page_results
        )
        any_vision_final = any(
            bool(((pr.get("totals") or {}).get("extra") or {}).get("vision_table_final"))
            for pr in page_results
        )
        any_rate_qty = any(
            "rate_qty_value" in str(pr.get("extraction_method") or "")
            or str(
                ((pr.get("totals") or {}).get("extra") or {}).get("layout") or ""
            )
            == "rate_qty_value"
            for pr in page_results
        )
        rate_method = next(
            (
                str(pr.get("extraction_method") or "")
                for pr in page_results
                if "rate_qty_value" in str(pr.get("extraction_method") or "")
            ),
            "rate_qty_value_columns",
        )
        shared_extra = {
            "extraction_method": (
                rate_method
                if any_rate_qty
                else (
                    "geometry_cell_ocr"
                    if any_geo_final
                    else (
                        "vision_table" if any_vision_final else "camera_multipage_pdf"
                    )
                )
            ),
            "extraction_engine": "camera_multipage_pdf",
            "multi_page": True,
            "page_count": page_count,
            "pages_processed": len(page_results),
            "geometry_pages": geometry_pages,
            "vision_pages": vision_pages,
            "gemini_calls": gemini_calls,
            "camera_multipage_pdf": True,
            "geometry_cell_ocr_final": bool(any_geo_final),
            "vision_table_final": bool(any_geo_final or any_vision_final),
            "skip_post_pipeline_gemini": True,
            "geometry_skipped_vision_table": bool(any_geo_final),
            "geometry_called": geometry_pages > 0,
            "vision_called": vision_pages > 0,
            "processing_time_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "period_group_count": len(group_statements),
            "vision_pages_ok": vision_pages_ok,
            "vision_pages_failed": vision_pages_failed,
            "vision_first": _vision_first_enabled(),
            "render_zoom": zoom,
        }
        if any_rate_qty:
            shared_extra["layout"] = "rate_qty_value"
        if vision_pages_failed > 0:
            shared_extra["vision_incomplete"] = True
            logger.info(
                "STOCK_MULTIPAGE vision_incomplete file=%s ok=%s failed=%s",
                filename,
                vision_pages_ok,
                vision_pages_failed,
            )

        if len(group_statements) > 1:
            for stmt in group_statements:
                tex = (stmt.get("totals") or {}).setdefault("extra", {})
                if isinstance(tex, dict):
                    tex.update(shared_extra)
                    tex["statement_count"] = 1
            merged_multi: Dict[str, Any] = {
                "source_file": filename,
                "source_format": "pdf",
                "multi_statement": True,
                "statement_count": len(group_statements),
                "statements": group_statements,
                "totals": {
                    "sales_value": None,
                    "closing_value": None,
                    "extra": {
                        **shared_extra,
                        "statement_count": len(group_statements),
                        "period_groups": [
                            {
                                "period": g.get("period"),
                                "pages": list(g.get("page_numbers") or []),
                            }
                            for g in groups
                        ],
                    },
                },
            }
            logger.info(
                "STOCK_MULTIPAGE done file=%s pages=%s statement_groups=%s ms=%s",
                filename,
                page_count,
                len(group_statements),
                shared_extra["processing_time_ms"],
            )
            return merged_multi

        primary = group_statements[0]
        resolved = list(primary.get("line_items") or [])
        primary_totals = (
            primary.get("totals") if isinstance(primary.get("totals"), dict) else {}
        )
        primary_extra = (
            primary_totals.get("extra")
            if isinstance(primary_totals.get("extra"), dict)
            else {}
        )
        dedup_diag = primary_extra.get("cross_page_dedup") or {}
        # Keep printed footer money/qty from page groups; shared_extra only
        # adds multipage diagnostics (do not wipe sales_value/closing_value).
        merged_extra = {
            **primary_extra,
            **shared_extra,
            "statement_count": 1,
            "cross_page_dedup": dedup_diag,
        }
        merged: Dict[str, Any] = {
            "source_file": filename,
            "source_format": "pdf",
            "stockist_name": primary.get("stockist_name"),
            "stockist_address": primary.get("stockist_address"),
            "company_name": primary.get("company_name"),
            "period_from": primary.get("period_from"),
            "period_to": primary.get("period_to"),
            "report_title": primary.get("report_title"),
            "line_items": resolved,
            "totals": {
                "sales_value": primary_totals.get("sales_value"),
                "closing_value": primary_totals.get("closing_value"),
                "extra": merged_extra,
            },
        }
        logger.info(
            "STOCK_MULTIPAGE done file=%s pages=%s items_in=%s items_out=%s "
            "geometry_pages=%s vision_pages=%s gemini_calls=%s ms=%s",
            filename,
            page_count,
            dedup_diag.get("input_rows"),
            dedup_diag.get("output_rows"),
            geometry_pages,
            vision_pages,
            gemini_calls,
            shared_extra["processing_time_ms"],
        )
        return merged
    finally:
        try:
            doc.close()
        except Exception:
            pass
