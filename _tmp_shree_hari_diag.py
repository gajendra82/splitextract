"""One-off diagnosis for shree hari Stock Statement Report PDF."""
from __future__ import annotations

import json
from pathlib import Path

p = Path(r"C:\Users\adity\Downloads\shree hari oct 26 (1).pdf")
data = p.read_bytes()

from services.stock_native_tables import from_fitz_pdf_bytes, resolver_ready

built = from_fitz_pdf_bytes(data)
hc = built.get("header_cells") or []
print("HEADERS")
for c in hc:
    print(repr(c.get("text")), round(float(c.get("x0") or 0), 1))
ready = resolver_ready(hc)
print("RESOLVED", ready.get("resolved"))
print("ERRORS", ready.get("errors"))
for col in ready.get("columns") or []:
    print(
        "COL",
        col.get("index"),
        col.get("canonical"),
        repr(col.get("text") or col.get("raw") or col.get("header")),
    )
rows = built.get("data_rows") or []
print("NROWS", len(rows))
if rows:
    print("ROW0", [t.get("text") for t in rows[0]])

from services.stock_native_resolver import (
    items_from_free_column_rows,
    parse_pdf_free_column_statement,
)

free = items_from_free_column_rows(hc, rows)
print("FREE", None if not free else len(free.get("line_items") or []))
if free and free.get("line_items"):
    for it in free["line_items"][:4]:
        print(
            json.dumps(
                {
                    "name": it.get("product_name"),
                    "O": it.get("opening_qty"),
                    "R": it.get("receipts_qty"),
                    "S": it.get("sales_qty"),
                    "C": it.get("closing_qty"),
                    "SVal": it.get("sales_value"),
                    "CVal": it.get("closing_value"),
                    "extra": {
                        k: (it.get("extra") or {}).get(k)
                        for k in (
                            "free_in_qty",
                            "free_out_qty",
                            "purchase_free_qty",
                            "sales_free_qty",
                            "expiry_damage_qty",
                            "exp_damage",
                            "shortage_qty",
                            "total_stock",
                        )
                        if (it.get("extra") or {}).get(k) is not None
                    },
                }
            )
        )

parsed = parse_pdf_free_column_statement(data, p.name)
if not parsed:
    print("PARSE_NONE")
else:
    ex = (parsed.get("totals") or {}).get("extra") or {}
    print(
        "PARSE",
        ex.get("extraction_method"),
        "rows",
        len(parsed.get("line_items") or []),
        "SV",
        parsed.get("totals", {}).get("sales_value"),
        "CV",
        parsed.get("totals", {}).get("closing_value"),
    )
