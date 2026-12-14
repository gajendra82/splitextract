"""Deterministic truth for spreadsheet uploads (xls/xlsx/csv dumped to view/*.txt).

Reads the sheet's own header row(s), maps columns with qa.ground_truth.field_from
(+ a few audit-only aliases), and returns a truth.json-shaped dict. Independent
of the extractor, so it can grade both the portal and the local result.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

from qa.compare import as_number
from qa.ground_truth import field_from

PRODUCT_RE = re.compile(r"(product|item|material.?name|description|particular|sku|brand name|^name$)", re.I)
EXTRA_ALIASES = [
    (re.compile(r"^primary.?(qty|quantity)?$|^prim(ary)?\s*qty", re.I), "receipts_qty"),
    (re.compile(r"^primary.?(val|value|amt|amount)", re.I), "receipts_value"),
    (re.compile(r"^(stock|bal(ance)?)\s*(qty)?$", re.I), "closing_qty"),
    (re.compile(r"^(stock|bal(ance)?)\s*(val|value|amt)", re.I), "closing_value"),
]
CORE = {"opening_qty", "receipts_qty", "sales_qty", "sales_value", "closing_qty", "closing_value",
        "opening_value", "receipts_value"}
TOTAL_RE = re.compile(r"(^|\b)(grand\s*|sub\s*)?total", re.I)  # also "TotalZENITH" subtotals


def _cells(line: str) -> List[str]:
    return [c.strip() for c in line.split(" | ")]


def _map_header(parent: str, sub: str = "") -> Optional[str]:
    text = re.sub(r"[_]+", " ", parent or "").strip()
    sub = re.sub(r"[_]+", " ", sub or "").strip()
    if not text and not sub:
        return None
    if PRODUCT_RE.search(text) and not re.search(r"code|qty|value|rate", text, re.I):
        return "product_name"
    for rx, field in EXTRA_ALIASES:
        if rx.search(f"{text} {sub}".strip()):
            return field
    f = field_from(text, sub)
    return f if f in CORE or f == "product_name" else None


def build_excel_truth(sheet_text: str) -> Optional[dict]:
    lines = [ln for ln in sheet_text.splitlines() if ln.strip() and not ln.startswith("=== sheet")]
    rows = [_cells(ln) for ln in lines]
    best = None
    for i, row in enumerate(rows[:60]):
        for use_sub in (False, True):
            sub = rows[i + 1] if use_sub and i + 1 < len(rows) else []
            parent, cols, last = [], {}, ""
            for j, cell in enumerate(row):
                last = cell or last  # merged parent headers carry right
                parent.append(last if use_sub else cell)
            for j in range(max(len(row), len(sub))):
                p = parent[j] if j < len(parent) else ""
                s = sub[j] if j < len(sub) else ""
                f = _map_header(p, s if use_sub else "")
                if f and f not in cols.values():
                    cols[j] = f
            fams = {f for f in cols.values() if f in CORE}
            if "product_name" in cols.values() and len({f.split("_")[0] for f in fams}) >= 2:
                score = len(fams)
                if best is None or score > best[0]:
                    best = (score, i + (2 if use_sub else 1), cols)
    if best is None:
        return None
    _, start, cols = best
    pcol = next(j for j, f in cols.items() if f == "product_name")
    items, totals = [], {}
    for row in rows[start:]:
        name = row[pcol] if pcol < len(row) else ""
        vals = {f: as_number(row[j]) if j < len(row) else None for j, f in cols.items() if f in CORE}
        if not any(v is not None for v in vals.values()):
            continue
        if TOTAL_RE.search(" ".join(row[:pcol + 1])):
            totals = {k: v for k, v in vals.items() if v is not None}
            continue
        if not name or not re.search(r"[A-Za-z]{2}", name):
            continue
        items.append({"product_name": name, **{k: (0.0 if v is None else v) for k, v in vals.items()}})
    printed = sorted({f for f in cols.values() if f in CORE} - {"opening_value", "receipts_value"})
    for it in items:  # portal does not store opening/receipt values
        it.pop("opening_value", None)
        it.pop("receipts_value", None)
    totals = {k: v for k, v in totals.items() if k in printed}
    header = rows[start - 1]
    rate_printed = any(re.search(r"rate|ptr|pts|price", h or "", re.I) for h in header)
    return {"source": "excel_auto", "readable": True, "columns_printed": printed, "rate_printed": rate_printed,
            "line_items": items, "totals": totals,
            "notes": f"auto from sheet header; columns={ {cols[j]: j for j in cols} }"}
