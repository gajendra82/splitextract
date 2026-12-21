"""Checks used by the audit.

1. sanity(extraction)          - no truth needed: stock identity per row, line sums
                                 vs totals, missing sales value, period month.
2. compare_truth(truth, ext)   - truth.json (read from the uploaded document)
                                 vs an extraction (portal JSON or local API).
                                 Row matching reuses qa.compare (deterministic).
3. render_table(ext)           - fixed-width table for side-by-side reading.

truth.json format (written while reading the original upload):
{
  "source": "visual | pdf_text | excel",
  "readable": true,
  "columns_printed": ["opening_qty","receipts_qty","sales_qty","sales_value",
                      "closing_qty","closing_value"],
  "line_items": [{"product_name": "...", "packing": "...", "opening_qty": 10, ...}],
  "totals": {"sales_qty": null, "sales_value": 81916, "closing_value": 298424},
  "notes": ""
}
Only fields that are PRINTED go in columns_printed / totals. Unprinted = omit.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from qa.compare import (
    QTY_FIELDS,
    _api_items,
    _api_value,
    as_number,
    compare_statements,
    numbers_equal,
)
from qa.ground_truth import CANONICAL_FIELDS

try:
    from qa.ground_truth import _formula_for
except ImportError:  # pragma: no cover
    def _formula_for(fields):
        return "simple"

TOTAL_KEYS = (
    "opening_qty", "opening_value", "receipts_qty", "receipts_value",
    "sales_qty", "sales_value", "closing_qty", "closing_value",
)
# Groups of synonymous keys the extractor emits (item or item.extra). The first
# non-null key in a group is used, so the same movement is never counted twice.
ADJUST_IN = (
    ("sales_return", "sale_return", "sales_return_qty", "sale_return_qty"),
    ("purchase_free", "purchase_free_qty", "free_in_qty"),
    ("sales_return_free",),
    ("other_receipt_qty",),
)
ADJUST_OUT = (
    ("purchase_return", "purchase_return_qty"),
    ("sales_free", "sales_free_qty", "free_out_qty"),
    ("other_issue_qty",),
    ("exp_damage", "expiry_qty"),
)


def _group_value(item: dict, keys) -> float:
    for k in keys:
        v = _api_value(item, k)
        if v is not None:
            return v
    return 0.0


def _num(v: Any) -> Optional[float]:
    return as_number(v)


def _fmt(v: Optional[float]) -> str:
    if v is None:
        return "-"
    if abs(v - round(v)) < 1e-6:
        return f"{int(round(v))}"
    return f"{v:.2f}"


def line_sums(ext: dict) -> Dict[str, Optional[float]]:
    items = _api_items(ext)
    sums: Dict[str, Optional[float]] = {}
    for key in TOTAL_KEYS:
        vals = [_api_value(i, key) for i in items]
        vals = [v for v in vals if v is not None]
        sums[key] = round(sum(vals), 2) if vals else None
    return sums


def _totals_extra(ext: dict) -> dict:
    totals = ext.get("totals") if isinstance(ext.get("totals"), dict) else {}
    return totals.get("extra") if isinstance(totals.get("extra"), dict) else {}


def ext_totals(ext: dict) -> Dict[str, Optional[float]]:
    """Top-level totals the portal stores (what Laravel reads). totals.extra
    sales_qty / closing_* are the extractor's own line sums, so they are not used."""
    totals = ext.get("totals") if isinstance(ext.get("totals"), dict) else {}
    return {key: _num(totals.get(key)) for key in TOTAL_KEYS}


def ext_printed_totals(ext: dict) -> Dict[str, Optional[float]]:
    """The printed TOTAL row as the extractor read it (may be absent)."""
    extra = _totals_extra(ext)
    ptv = extra.get("printed_total_validation") if isinstance(extra.get("printed_total_validation"), dict) else {}
    printed = ptv.get("printed_total") if isinstance(ptv.get("printed_total"), dict) else None
    if printed is None:
        rows = extra.get("vision_table_total_rows")
        printed = rows[-1] if isinstance(rows, list) and rows and isinstance(rows[-1], dict) else {}
    return {key: _num(printed.get(key)) for key in TOTAL_KEYS}


def _identity(item: dict) -> Optional[float]:
    """Returns closing_expected - closing_printed, or None when not checkable."""
    o, r, s, c = (_api_value(item, k) for k in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"))
    if None in (o, r, s, c):
        return None
    adj = sum(_group_value(item, g) for g in ADJUST_IN) - sum(_group_value(item, g) for g in ADJUST_OUT)
    return round((o + r + adj - s) - c, 2)


def sanity(ext: dict, expected_month: Optional[str] = None) -> dict:
    items = _api_items(ext)
    issues: List[dict] = []
    if not items:
        issues.append({"kind": "no_line_items", "note": "Extraction has 0 product rows."})
    has_sales_value = any(_api_value(i, "sales_value") not in (None, 0) for i in items)
    for n, item in enumerate(items, 1):
        name = item.get("product_name")
        gap = _identity(item)
        if gap is not None and abs(gap) > 0.51:
            issues.append({"kind": "stock_identity", "row": n, "product": name, "gap": gap,
                           "note": "opening + receipts - sales (+/- free/returns) != closing"})
        sq, sv = _api_value(item, "sales_qty"), _api_value(item, "sales_value")
        if has_sales_value and sq and sq > 0 and not sv:
            issues.append({"kind": "sales_value_missing", "row": n, "product": name, "sales_qty": sq})
        # Per-unit rate implied by sales value vs closing value. A 20x+ gap means a
        # dropped decimal point (14730.84 -> 1473084) or a value parked in a qty column.
        cq, cv = _api_value(item, "closing_qty"), _api_value(item, "closing_value")
        if sq and sv and cq and cv and sq > 0 and cq > 0:
            ratio = (sv / sq) / (cv / cq)
            if ratio > 20 or ratio < 0.05:
                issues.append({"kind": "rate_mismatch", "row": n, "product": name,
                               "sales_rate": round(sv / sq, 2), "closing_rate": round(cv / cq, 2),
                               "note": "sales value/qty and closing value/qty differ 20x+ (lost decimal or column shift?)"})
        if cq is not None and cv is not None and cq > 0 and cq == cv and cq != int(cq):
            issues.append({"kind": "value_in_qty_column", "row": n, "product": name, "closing_qty": cq,
                           "note": "closing_qty equals closing_value and is fractional"})
        for key in QTY_FIELDS:
            v = _api_value(item, key)
            # Net sales / closing can legitimately be negative (returns > sales).
            # Small negatives in opening/receipts are normal adjustments/returns in Marg ERP.
            if v is not None and v < 0 and key in ("opening_qty", "opening_value", "receipts_qty", "receipts_value"):
                threshold = -2000 if key.endswith("_value") else -50
                if v < threshold:
                    issues.append({"kind": "negative_value", "row": n, "product": name, "field": key, "value": v})
    sums, tots, printed = line_sums(ext), ext_totals(ext), ext_printed_totals(ext)
    for key in ("sales_value", "closing_value", "sales_qty", "closing_qty"):
        if tots.get(key) is not None and sums.get(key) is not None and not numbers_equal(tots[key], sums[key]):
            issues.append({"kind": "totals_vs_lines", "field": key, "totals": tots[key], "line_sum": sums[key]})
        if printed.get(key) is not None and sums.get(key) is not None and not numbers_equal(printed[key], sums[key]):
            issues.append({"kind": "printed_total_vs_lines", "field": key, "printed_total": printed[key],
                           "line_sum": sums[key],
                           "note": "extracted rows do not add up to the TOTAL row the extractor read"})
    if expected_month:
        period = str(ext.get("period_to") or ext.get("period_from") or "")
        month = _totals_extra(ext).get("statement_month")
        got = (str(month) if month else period[:7]) or None
        if got and not got.endswith(expected_month[-2:]):
            issues.append({"kind": "period_month", "expected": expected_month, "got": got})
    return {"rows": len(items), "line_sums": sums, "totals": tots, "printed_totals": printed, "issues": issues}


def _truth_ground(truth: dict) -> dict:
    present = list(truth.get("columns_printed") or [])
    if not present:
        present = [k for k in TOTAL_KEYS if any(_num(i.get(k)) is not None for i in truth.get("line_items") or [])]
    absent = [f for f in CANONICAL_FIELDS if f not in present and f not in ("product_name", "product_code")]
    return {
        "line_items": truth.get("line_items") or [],
        "present_fields": present,
        "absent_fields": absent,
        "confidence": truth.get("confidence", "high"),
        "formula": truth.get("formula") or _formula_for(present),
        "partial": bool(truth.get("partial")),
    }


def compare_truth(truth: dict, ext: dict) -> dict:
    if truth.get("readable") is False:
        return {"status": "UNREADABLE", "note": truth.get("notes") or "Document marked unreadable."}
    ground = _truth_ground(truth)
    res = compare_statements(ground, ext)

    # Printed totals vs extraction (both its totals block and its line sums).
    sums, tots = line_sums(ext), ext_totals(ext)
    totals_mismatch, truth_warnings = [], []
    t_tot = truth.get("totals") or {}
    t_sums = line_sums({"line_items": truth.get("line_items") or []})
    for key, printed in t_tot.items():
        printed = _num(printed)
        if printed is None or key not in TOTAL_KEYS:
            continue
        for label, got in (("extraction_totals", tots.get(key)), ("extraction_line_sum", sums.get(key))):
            if got is None and label == "extraction_totals":
                continue
            if not numbers_equal(printed, got):
                totals_mismatch.append({"field": key, "printed_total": printed, label: got})
        if t_sums.get(key) is not None and not numbers_equal(printed, t_sums[key]):
            truth_warnings.append({"field": key, "printed_total": printed, "truth_line_sum": t_sums[key],
                                   "note": "Your truth rows do not add up to the printed total - re-read."})
    # Not stored by the portal / legitimately derived from a printed rate column.
    ignore = {"opening_value", "receipts_value", "purchase_value"}
    if truth.get("rate_printed"):
        ignore |= {"sales_value", "closing_value"}
    # Spreadsheet blanks: the sheet shows an empty cell; null and 0 are both faithful.
    if truth.get("source") == "excel_auto":
        before = len(res["mismatches"])
        res["mismatches"] = [m for m in res["mismatches"]
                             if not ({m.get("expected"), m.get("actual")} <= {0, None}
                                     and m.get("kind") != "unavailable_field_not_null")]
        res["blank_cell_null_vs_zero"] = before - len(res["mismatches"])
    unav = res.get("unavailable_fields") or {}
    for k in list(unav):
        if k in ignore:
            unav.pop(k)
    res["mismatches"] = [m for m in res["mismatches"]
                         if not (m.get("kind") == "unavailable_field_not_null" and m.get("field") in ignore)]
    if res["status"] == "FAIL" and not (res["missing_rows"] or res["extra_rows"] or unav or res["accounting"]
                                        or [m for m in res["mismatches"] if m.get("kind") != "unavailable_field_not_null"]):
        res["status"] = "PASS"
    res["totals_mismatches"] = totals_mismatch
    res["truth_warnings"] = truth_warnings
    if totals_mismatch and res["status"] == "PASS":
        res["status"] = "FAIL"
    res["summary"] = summarize(res)
    return res


def summarize(res: dict) -> str:
    if res.get("status") == "UNREADABLE":
        return "UNREADABLE"
    parts = [res["status"], f"rows truth={res['expected_rows']} ext={res['extracted_rows']} matched={res['matched_rows']}"]
    if res["missing_rows"]:
        parts.append(f"missing={len(res['missing_rows'])}")
    if res["extra_rows"]:
        parts.append(f"extra={len(res['extra_rows'])}")
    hard = [m for m in res["mismatches"] if m.get("kind") != "unavailable_field_not_null"]
    if hard:
        fields = sorted({m.get("field") for m in hard})
        parts.append(f"cell_mismatch={len(hard)} ({','.join(map(str, fields))})")
    if res.get("totals_mismatches"):
        parts.append("totals=" + ",".join(sorted({m['field'] for m in res['totals_mismatches']})))
    if res.get("unavailable_fields"):
        parts.append("unprinted_not_null=" + ",".join(res["unavailable_fields"]))
    return "; ".join(parts)


def render_table(ext: dict, title: str = "") -> str:
    items = _api_items(ext)
    cols = [("opening_qty", "Open"), ("receipts_qty", "Rcpt"), ("sales_qty", "SaleQ"),
            ("sales_value", "SaleVal"), ("closing_qty", "CloseQ"), ("closing_value", "CloseVal")]
    lines = []
    if title:
        lines.append(title)
    lines.append(f"stockist={ext.get('stockist_name')!r} period={ext.get('period_from')}..{ext.get('period_to')} "
                 f"title={ext.get('report_title')!r} format={ext.get('source_format')}")
    head = f"{'#':>3} {'Product':<38} {'Pack':<8}" + "".join(f" {h:>11}" for _, h in cols) + "  ID"
    lines += [head, "-" * len(head)]
    for n, it in enumerate(items, 1):
        gap = _identity(it)
        flag = "" if gap is None else ("ok" if abs(gap) <= 0.51 else f"x{_fmt(gap)}")
        name = str(it.get("product_name") or "")[:38]
        pack = str(it.get("packing") or "")[:8]
        lines.append(f"{n:>3} {name:<38} {pack:<8}" + "".join(f" {_fmt(_api_value(it, k)):>11}" for k, _ in cols)
                     + f"  {flag}")
    sums, tots = line_sums(ext), ext_totals(ext)
    lines.append("-" * len(head))
    lines.append(f"{'':>3} {'LINE SUM':<47}" + "".join(f" {_fmt(sums.get(k)):>11}" for k, _ in cols))
    lines.append(f"{'':>3} {'TOTALS (portal)':<47}" + "".join(f" {_fmt(tots.get(k)):>11}" for k, _ in cols))
    printed = ext_printed_totals(ext)
    if any(v is not None for v in printed.values()):
        lines.append(f"{'':>3} {'PRINTED TOTAL (as read)':<47}" + "".join(f" {_fmt(printed.get(k)):>11}" for k, _ in cols))
    return "\n".join(lines)
