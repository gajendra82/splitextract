"""Full-path audit for Marg ORIC photo — not a unittest."""
from __future__ import annotations

import json
from pathlib import Path

from services.sales_statement_extractor import extract_sales_statement

IMG = Path(
    r"C:\Users\Prerana Bhalerao\Downloads\e69e90a1-08ab-4c7b-b7f1-f1af2ec84d054365042812965811902.jpg"
)
OUT = Path(__file__).resolve().parent / "_tmp_full_audit_out.json"

EXPECT_ROWS = {
    "GERIFORTE SYRUP": {
        "opening_qty": 16,
        "opening_value": 2323,
        "receipts_qty": 28,
        "receipts_value": 4066,
        "sales_qty": 16,
        "sales_value": 2323,
        "closing_qty": 28,
        "closing_value": 4066,
    },
    "LUKOL SYRUP": {
        "opening_qty": 10,
        "opening_value": 1581,
        "receipts_qty": 28,
        "receipts_value": 4425,
        "sales_qty": 34,
        "sales_value": 5374,
        "closing_qty": 4,
        "closing_value": 632,
    },
    "LUKOL-60": {
        "opening_qty": 20,
        "opening_value": 3580,
        "receipts_qty": 50,
        "receipts_value": 8949,
        "sales_qty": 22,
        "sales_value": 3938,
        "closing_qty": 48,
        "closing_value": 8591,
    },
    "MENTAT-60": {
        "opening_qty": 26,
        "opening_value": 2852,
        "receipts_qty": 0,
        "receipts_value": 0,
        "sales_qty": 5,
        "sales_value": 549,
        "closing_qty": 21,
        "closing_value": 2304,
    },
    "PLATENZA": {
        "opening_qty": 56,
        "opening_value": 9910,
        "receipts_qty": 0,
        "receipts_value": 0,
        "sales_qty": 14,
        "sales_value": 2477,
        "closing_qty": 42,
        "closing_value": 7432,
    },
    "V-GEL": {
        "opening_qty": 13,
        "opening_value": 1152,
        "receipts_qty": 0,
        "receipts_value": 0,
        "sales_qty": 5,
        "sales_value": 443,
        "closing_qty": 8,
        "closing_value": 709,
    },
    "BONNISAN LIQUID-200": {
        "opening_qty": 24,
        "opening_value": 2431,
        "receipts_qty": 0,
        "receipts_value": 0,
        "sales_qty": 2,
        "sales_value": 203,
        "closing_qty": 22,
        "closing_value": 2229,
    },
}


def _ov(item):
    ex = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    v = item.get("opening_value")
    if v in (None, ""):
        v = ex.get("opening_value")
    return v


def _rv(item):
    ex = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    v = item.get("receipts_value")
    if v in (None, ""):
        v = ex.get("receipts_value")
    return v


def _find(items, needle: str):
    n = needle.lower().replace("-", " ").replace(" ", "")
    hits = []
    for it in items:
        name = str(it.get("product_name") or "")
        key = name.lower().replace("-", " ").replace(" ", "")
        if n in key or needle.lower() in name.lower():
            hits.append(it)
    return hits


def main() -> None:
    result = extract_sales_statement(IMG.read_bytes(), IMG.name)
    OUT.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    items = [i for i in (result.get("line_items") or []) if isinstance(i, dict)]
    totals = result.get("totals") or {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}

    print("=== META ===")
    print("stockist_name:", repr(result.get("stockist_name")))
    print("stockist_address:", repr(result.get("stockist_address")))
    print("company_name:", repr(result.get("company_name")))
    print("period:", result.get("period_from"), result.get("period_to"))
    print(
        "method/layout:",
        extra.get("extraction_method"),
        extra.get("layout"),
        extra.get("final_selected_extraction"),
    )
    print("rows:", len(items))

    print("=== TOTALS ===")
    for k in (
        "opening_qty",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
    ):
        print(f"  totals.{k}=", totals.get(k), " extra=", extra.get(k))
    print("  extra.opening_value=", extra.get("opening_value"))
    print("  extra.receipts_value=", extra.get("receipts_value"))
    print("  line_sales_value_sum=", extra.get("line_sales_value_sum"))
    print("  sales_value_source=", extra.get("sales_value_source"))

    print("=== ROWS ===")
    for needle, exp in EXPECT_ROWS.items():
        hits = _find(items, needle)
        if not hits:
            print("MISSING", needle)
            continue
        it = hits[0]
        got = {
            "opening_qty": it.get("opening_qty"),
            "opening_value": _ov(it),
            "receipts_qty": it.get("receipts_qty"),
            "receipts_value": _rv(it),
            "sales_qty": it.get("sales_qty"),
            "sales_value": it.get("sales_value"),
            "closing_qty": it.get("closing_qty"),
            "closing_value": it.get("closing_value"),
        }
        bad = []
        for k, ev in exp.items():
            try:
                gv = float(got.get(k) or 0)
            except Exception:
                gv = None
            if gv is None or abs(gv - float(ev)) > 0.51:
                bad.append(f"{k}: got={got.get(k)} want={ev}")
        status = "OK" if not bad else "FAIL " + "; ".join(bad)
        print(needle, "=>", repr(it.get("product_name"))[:70], status)

    print("=== GARBAGE / CORRUPT NAMES ===")
    for it in items:
        name = str(it.get("product_name") or "")
        if any(
            x in name.upper()
            for x in (
                "1TIKOIL",
                "RERE TY",
                "TAR 6NS",
                "SYIFAL",
                "UL SY",
            )
        ) or (
            "QUISTA KIDZ VANILLA" in name.upper()
            and any(ch.isdigit() for ch in name.split("GM", 1)[-1] if "GM" in name.upper())
        ):
            print("NOISE", repr(name)[:100], "sv=", it.get("sales_value"), "cq=", it.get("closing_qty"))

    must = [
        "BONNISAN LIQUID-200",
        "GERIFORTE 60",
        "LIV-52 DS",
        "V-GEL",
    ]
    print("=== SKIPPED CHECK ===")
    for m in must:
        hits = _find(items, m)
        print(m, "FOUND" if hits else "MISSING", [h.get("product_name") for h in hits[:2]])


if __name__ == "__main__":
    main()
