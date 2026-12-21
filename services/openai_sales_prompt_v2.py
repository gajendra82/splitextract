"""Prompt, schema and server-side checks for Secondary Sales prompt v2.

Used only when a request asks for ``prompt_version=v2``; v1 is untouched.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

PROMPT_VERSION = "v2"
# v2 rows carry more fields than v1; a 221-row statement used 26k output tokens on v1.
MIN_OUTPUT_TOKENS = 64000

LINE_QTY_FIELDS = ("opening_qty", "receipts_qty", "sales_qty", "free_qty", "sales_return_qty",
                   "purchase_return_qty", "closing_qty")
HEADER_KEYS = ("product_name", "packing", "opening_qty", "receipts_qty", "sales_qty", "free_qty",
               "sales_return_qty", "purchase_return_qty", "closing_qty", "sales_value",
               "closing_value", "rate")

_INSTRUCTIONS = """
RULES FOR THIS EXTRACTION (version 2). Where these differ from anything above,
these win.

A. QUANTITIES ARE PACKS (saleable units).
- opening_qty, receipts_qty, sales_qty, free_qty, sales_return_qty,
  purchase_return_qty and closing_qty are counts of packs.
- A rupee amount must never appear in any quantity field. Decide what each
  column is from its printed header and position, not from the size of numbers.
- A pack label such as "60's", "100ML" or "10X10" describes the pack; a number
  in a quantity column is normally already a pack count. Use unit_basis="units"
  ONLY when the statement really counts loose tablets or capsules (for example
  the printed rate is a per-tablet rate, or the header says tablets/nos). Then
  divide by the printed pack size, set unit_basis="units" and set pack_size to
  the divisor. This division is the only calculation you may do on a quantity.
  Keep the printed rate as printed. If no pack size is printed, do not convert:
  keep the printed counts and set line_check="fail" with reason
  "units, pack size not printed".
- Otherwise unit_basis="packs" and pack_size is the printed pack size or null.

B. MONEY AND RATE ARE SEPARATE.
- sales_value is the printed sales amount of the line, in rupees. If the page
  has a sales amount column, fill it on EVERY row where it is printed.
- closing_value is the printed closing amount of the line.
- rate is the printed rate of the line.
- Return null when a figure is not printed. Never derive one of rate, value or
  quantity from the others.

C. EVERY ROW.
- First count the printed product rows on each page. Then extract all of them.
- Report page_row_counts: one entry per page with printed_rows (your count of
  product rows on that page) and extracted_rows (rows you returned from it).
  The two should be equal; if not, go back and read the page again.
- One row per printed product row. Never output a row twice unless the
  statement itself prints it twice. Headings, subtotals and totals are not rows.

D. CHECK EVERY LINE.
- opening + receipts - sales - free + sales_return - purchase_return (plus or
  minus any other printed movement column) = closing, within 1.
- If a line does not satisfy this, read that line again from the page: check for
  a shifted column or a misread digit.
- If it still does not satisfy it, keep what is printed (never change a figure
  to force the balance), set line_check="fail" and give a short
  line_check_reason. Otherwise line_check="pass" and line_check_reason=null.

E. CHECK THE STATEMENT TOTAL.
- totals.sales_value is the PRINTED sales total of the statement, or null if
  none is printed. Do not put a closing, opening or purchase total there.
- total_check: printed = that total; line_sum = the sum of the line
  sales_value; difference_pct = (line_sum - printed) / printed * 100. Use null
  where it cannot be computed.
- If the gap is more than 2 percent, re-read the lines most likely wrong
  (missing rows, repeated rows, wrong column, misread digits) before answering.

F. COLUMN HEADERS.
- column_headers: for each field, the header text of the column you read it
  from, exactly as printed, or null if the statement has no such column.

G. prompt_version must be "v2".
"""


def build_prompt(base_prompt: str) -> str:
    """The v1 reading rules without their v1 output shape, plus the v2 rules."""
    head = base_prompt.split("Return JSON only:")[0].rstrip()
    return head + "\n" + _INSTRUCTIONS


def build_schema(v1_schema: Dict[str, Any], nullable, obj) -> Dict[str, Any]:
    schema = copy.deepcopy(v1_schema)
    text, number = nullable("string"), nullable("number")
    line = schema["properties"]["line_items"]["items"]
    properties = line["properties"]
    extra = properties.pop("extra")
    for name in ("rate", "free_out_qty"):  # now top-level: rate, free_qty
        extra["properties"].pop(name)
    extra["required"] = list(extra["properties"])
    properties.update(
        {
            "free_qty": number,
            "sales_return_qty": number,
            "purchase_return_qty": number,
            "rate": number,
            "unit_basis": {"type": "string", "enum": ["packs", "units"]},
            "pack_size": number,
            "line_check": {"type": "string", "enum": ["pass", "fail"]},
            "line_check_reason": text,
            "extra": extra,
        }
    )
    line["required"] = list(properties)
    schema["properties"].update(
        {
            "column_headers": obj({key: text for key in HEADER_KEYS}),
            "page_row_counts": {
                "type": "array",
                "items": obj({"page": number, "printed_rows": number, "extracted_rows": number}),
            },
            "total_check": obj({"printed": number, "line_sum": number, "difference_pct": number}),
            "prompt_version": {"type": "string", "enum": [PROMPT_VERSION]},
        }
    )
    schema["required"] = list(schema["properties"])
    return schema


def for_normaliser(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of a v2 candidate with rate and free where the shared normaliser reads them."""
    working = copy.deepcopy(candidate)
    for row in working.get("line_items") or []:
        row["extra"]["rate"] = row.get("rate")
        row["extra"]["free_out_qty"] = row.get("free_qty")
    return working


def server_checks(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """Recompute the line and total checks from the model's own figures."""
    rows: List[Dict[str, Any]] = candidate.get("line_items") or []
    failed: List[int] = []
    checked = 0
    for index, row in enumerate(rows):
        if row.get("opening_qty") is None and row.get("closing_qty") is None:
            continue
        checked += 1
        value = {name: row.get(name) or 0 for name in LINE_QTY_FIELDS}
        expected = (value["opening_qty"] + value["receipts_qty"] - value["sales_qty"] - value["free_qty"]
                    + value["sales_return_qty"] - value["purchase_return_qty"])
        if abs(expected - value["closing_qty"]) > 1:
            failed.append(index)
    values = [row["sales_value"] for row in rows if row.get("sales_value") is not None]
    line_sum: Optional[float] = round(sum(values), 2) if values else None
    printed = (candidate.get("totals") or {}).get("sales_value")
    difference = (
        round((line_sum - printed) / printed * 100, 3) if printed and line_sum is not None else None
    )
    seen: Dict[tuple, int] = {}
    for row in rows:
        key = tuple(str(row.get(k)) for k in ("product_name", "packing", *LINE_QTY_FIELDS, "sales_value"))
        seen[key] = seen.get(key, 0) + 1
    return {
        "rows": len(rows),
        "lines_checked": checked,
        "lines_failed": len(failed),
        "failed_row_indexes": failed[:50],
        "total_check": {"printed": printed, "line_sum": line_sum, "difference_pct": difference},
        "identical_duplicate_rows": sum(count - 1 for count in seen.values() if count > 1),
    }
