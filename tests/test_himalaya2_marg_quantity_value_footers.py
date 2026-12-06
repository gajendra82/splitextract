"""HIMALAYA-2 / Holly Drugs Marg SALE PURCHASES footers.

Layout family: STOCK & SALES ANALYSIS with OPENING|SALE PURCHASES|REPL RETURN|
TOTAL|PURCHASE SALES|…|CLOSING and separate Quantity / Value in Rs. footers.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _marg_sale_purchase_analysis_rows_from_text,
    _parse_marg_sale_purchase_analysis_text,
    extract_sales_statement,
)

# Live PDF (user Downloads). Synthetic collapsed text always runs.
_LIVE_PDF = Path(r"C:\Users\Prerana Bhalerao\Downloads\HIMALYA-2.PDF")
_ALT_LIVE = Path(r"C:\Users\Prerana Bhalerao\Downloads\HIMALAYA-2.PDF")

# pdfplumber-style single-space dump (no double-space columns).
_COLLAPSED = """\
HOLLY DRUGS PVT. LTD.
SCO 117-118,BASEMENT, SECTOR 17-B CHANDIGARH.
STOCK & SALES ANALYSIS (HIMALAYA DRUG CO) 01-10-2026 - 31-10-2026 Store : Reorder : Sale X 1.50
----------------------------------------------------------------------------------------------------------------------------------------
CODE ITEM DESCRIPTION OPENING SALE REPL./ TOTAL PURCHASE REPL./ CLOSING RE-
STOCK PURCHASES RETURN OTHERS STOCK SALES RETURN OTHERS STOCK ORDER
----------------------------------------------------------------------------------------------------------------------------------------
HIMALAYA DRUG CO
AACTARIL SOAP 75G 0 0 0 0 0 0 0 0 0 -
ARJUNA TAB 60'S 19 0 1 0 20 8 0 0 12 -
ABANA TABS(SC)60'S 60'S 31 100 0 0 131 46 0 0 85 -
----------------------------------------------------------------------------------------------------------------------------------------
Total Quantity 1138 238 5 0 1381 293 0 0 1088 118
Value in Rs. 168700 34576 966 0 204241 48164 0 0 159935 17507
----------------------------------------------------------------------------------------------------------------------------------------
Quantity 3074 655 12 0 3741 1035 2 0 2704 612
Value in Rs. 415511 100157 2288 0 517955 161062 216 0 368461 79712
"""


def _by_name(result):
    return {item["product_name"]: item for item in result.get("line_items") or []}


class TestMargCollapsedQuantityValueFooters(unittest.TestCase):
    def test_collapsed_header_builds_rows(self):
        rows = _marg_sale_purchase_analysis_rows_from_text(_COLLAPSED)
        self.assertIsNotNone(rows)
        names = [str(r[0]) for r in rows if r]
        self.assertTrue(any("ARJUNA" in n.upper() for n in names))
        self.assertTrue(any(n.upper().startswith("QUANTITY") for n in names))
        self.assertTrue(any(n.upper().startswith("VALUE") for n in names))
        self.assertFalse(any(n.upper().startswith("CODE ITEM") for n in names))

    def test_quantity_and_value_footers_map_separately(self):
        parsed = _parse_marg_sale_purchase_analysis_text(
            _COLLAPSED, "HIMALYA-2-synthetic.pdf", "pdf"
        )
        self.assertIsNotNone(parsed)
        tot = parsed["totals"]
        extra = tot.get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "marg_sale_purchase_analysis")
        # Last Quantity / Value in Rs. rows win over page "Total Quantity" subtotals.
        self.assertEqual(extra.get("total_row_source"), "marg_sale_purchase_value")
        self.assertEqual(tot.get("opening_qty"), 3074.0)
        self.assertEqual(tot.get("purchase_qty"), 655.0)
        self.assertEqual(tot.get("sales_qty"), 1035.0)
        self.assertEqual(tot.get("sales_return_qty"), 12.0)
        self.assertEqual(tot.get("purchase_return_qty"), 2.0)
        self.assertEqual(tot.get("closing_qty"), 2704.0)
        self.assertEqual(tot.get("opening_value"), 415511.0)
        self.assertEqual(tot.get("purchase_value"), 100157.0)
        self.assertEqual(tot.get("sales_value"), 161062.0)
        self.assertEqual(tot.get("sales_return_value"), 2288.0)
        self.assertEqual(tot.get("purchase_return_value"), 216.0)
        self.assertEqual(tot.get("closing_value"), 368461.0)
        self.assertEqual(extra.get("sales_return_value"), 2288.0)
        self.assertEqual(extra.get("purchase_return_value"), 216.0)
        # Page-1 Value subtotal must not stick after the grand Value footer.
        self.assertNotEqual(tot.get("sales_value"), 48164.0)
        names = " | ".join(_by_name(parsed)).upper()
        self.assertNotIn("QUANTITY", names)
        self.assertNotIn("VALUE IN", names)
        self.assertNotIn("TOTAL QUANTITY", names)

    def test_arjuna_printed_identity_fields(self):
        parsed = _parse_marg_sale_purchase_analysis_text(
            _COLLAPSED, "HIMALYA-2-synthetic.pdf", "pdf"
        )
        arjuna = _by_name(parsed)["ARJUNA TAB"]
        self.assertEqual(arjuna.get("packing"), "60'S")
        self.assertEqual(arjuna.get("opening_qty"), 19.0)
        self.assertEqual(arjuna.get("purchase_qty"), 0.0)
        self.assertEqual(arjuna.get("sales_return_qty"), 1.0)
        self.assertEqual(arjuna.get("sales_qty"), 8.0)
        self.assertEqual(arjuna.get("closing_qty"), 12.0)
        self.assertEqual(arjuna.get("subtotal_qty"), 20.0)
        # Printed: 19 + 1 - 8 = 12 — never rewrite to force balance.
        self.assertEqual(
            float(arjuna["opening_qty"])
            + float(arjuna["sales_return_qty"])
            - float(arjuna["sales_qty"]),
            float(arjuna["closing_qty"]),
        )


@unittest.skipUnless(
    _LIVE_PDF.is_file() or _ALT_LIVE.is_file(),
    "HIMALYA-2.PDF not present under Downloads",
)
class TestHimalaya2LivePdf(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = _LIVE_PDF if _LIVE_PDF.is_file() else _ALT_LIVE
        cls.result = extract_sales_statement(path.read_bytes(), path.name)
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}
        cls.by_name = _by_name(cls.result)

    def test_uses_marg_parser(self):
        self.assertEqual(
            self.extra.get("extraction_method"), "marg_sale_purchase_analysis"
        )

    def test_printed_grand_totals(self):
        tot = self.result["totals"]
        self.assertEqual(tot.get("opening_qty"), 3074.0)
        self.assertEqual(tot.get("purchase_qty"), 655.0)
        self.assertEqual(tot.get("sales_qty"), 1035.0)
        self.assertEqual(tot.get("sales_return_qty"), 12.0)
        self.assertEqual(tot.get("purchase_return_qty"), 2.0)
        self.assertEqual(tot.get("closing_qty"), 2704.0)
        self.assertEqual(tot.get("opening_value"), 415511.0)
        self.assertEqual(tot.get("purchase_value"), 100157.0)
        self.assertEqual(tot.get("sales_value"), 161062.0)
        self.assertEqual(tot.get("sales_return_value"), 2288.0)
        self.assertEqual(tot.get("purchase_return_value"), 216.0)
        self.assertEqual(tot.get("closing_value"), 368461.0)

    def test_footers_not_line_items(self):
        names = " | ".join(self.by_name).upper()
        self.assertNotIn("QUANTITY", names)
        self.assertNotIn("VALUE IN", names)
        self.assertGreaterEqual(len(self.by_name), 50)

    def test_arjuna_tab(self):
        arjuna = self.by_name.get("ARJUNA TAB")
        self.assertIsNotNone(arjuna)
        self.assertEqual(arjuna.get("packing"), "60'S")
        self.assertEqual(arjuna.get("opening_qty"), 19.0)
        self.assertEqual(arjuna.get("sales_return_qty"), 1.0)
        self.assertEqual(arjuna.get("sales_qty"), 8.0)
        self.assertEqual(arjuna.get("closing_qty"), 12.0)

    def test_validation_uses_product_rows_only(self):
        validation = self.extra.get("stock_validation") or {}
        self.assertEqual(validation.get("source"), "product_rows_only")
        # Financial footer money must not replace qty validation inputs.
        self.assertNotEqual(validation.get("extracted_opening"), 415511.0)


if __name__ == "__main__":
    unittest.main()
