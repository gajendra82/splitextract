"""HSN/SAC CODE WISE STOCK REPORT Excel: OPENING/PURCHASE/NET SALE/CLOSING-1.

Layout family (not stockist-named): ITEM NAME + OPENING STOCK-1 / VALUE-1 /
PURCHASE-1 / PUR VALUE-1 / NET SALE-1 / NET SALE VALUE-1 / CLOSING STOCK-1 /
CLOSING VALUE-(PUR. RATE). Prefer last GRAND TOTALS footer.

Blank NET SALE qty stays null (never Op+Pur−Close invent). sales_value comes
only from NET SALE VALUE. ITEM NAME packing suffixes stay on the product name.
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, List

from services.sales_statement_extractor import (
    _xls_best_header,
    _xls_fill_from_rows,
    _xls_norm_header,
    empty_result,
)


HEADERS = [
    "SNO.",
    "ITEM NAME",
    "OPENING STOCK-1",
    "OPENING VALUE-1",
    "PURCHASE-1",
    "PUR VALUE-1",
    "NET SALE-1",
    "NET SALE VALUE-1",
    "CLOSING STOCK-1",
    "CLOSING VALUE-(PUR. RATE)",
    "CLOSING VALUE-(SALE RATE)",
    "PUR FREE QTY",
    "SALE FREE QTY",
]


def _rows() -> List[List[Any]]:
    return [
        ["HSN/SAC CODE WISE STOCK REPORT From 01/10/2026 to 31/10/2026"],
        HEADERS,
        ["1", "HIORA-K M/WASH 150 ML.", 39, 3125.53, None, None, None, None, 39, 3125.53, 3724.62, None, None],
        ["2", "ABANA TAB. (60)", 89, 13239.39, None, None, 52, 8716.24, 37, 5898.55, 6921.72, None, None],
        ["3", "ARJUNA CAP.(60)", 11, 2411.49, 20, 4412.6, 28, 6933.36, 3, 646.45, 742.86, None, None],
        ["4", "AYURSLIM CAP.", 0, None, None, None, None, None, None, None, None, None, None],
        # Intermediate section total must lose to the last GRAND TOTALS.
        [None, "TOTAL", 100, 1000, 10, 100, 20, 200, 90, 900, 950, 0, 0],
        [None, "GRAND TOTALS", 4875.17, 658999.37, 2268, 347668.51, 3229, 541767.69, 3948.77, 522508.05, 632711.24, 35.29, 12.25],
    ]


def _audit_rows() -> List[List[Any]]:
    """BONNISAN / CLARINA / KOFLET-SF cases from the Himalaya HSN/SAC audit."""
    return [
        ["HSN/SAC CODE WISE STOCK REPORT From 01/10/2026 to 31/10/2026"],
        HEADERS,
        # Blank NET SALE + blank VALUE; decimal negative opening — both sales null.
        ["9", "BONNISAN 200 ML.", -1.6, -52.74, None, None, None, None, 0, 0, 0, None, None],
        # Blank NET SALE qty, printed NET SALE VALUE; name keeps (30GM.).
        ["18", "CLARINA CREAM (30GM.)", 4, 283.42, None, None, None, 24.07, 2, 183.76, 230.31, None, None],
        # Blank NET SALE qty, printed value; truncated source name kept as-is.
        ["60", "KOFLET-SF SYP(100ML", 39, 3153.15, None, None, None, 192, 37, 2991.45, 3552, None, None],
        # Packing suffix must stay on product_name (no trailing peel).
        ["70", "HIORA TOOTHPASTE (50GM)", 20, 1000.0, None, None, None, None, 20, 1000.0, 1100.0, None, None],
        ["71", "HIORA-SG 10GM.", 1, 50.0, None, None, -1, -61.87, 2, 111.87, 120.0, None, None],
        # Printed sales that intentionally disagree with GRAND TOTALS → flag only.
        ["72", "SEPTILIN TAB 60", 10, 100.0, 5, 50.0, 3, 30.0, 12, 120.0, 130.0, None, None],
        [None, "GRAND TOTALS", 100.0, 1000.0, 50.0, 500.0, 999.0, 9999.0, 80.0, 800.0, 900.0, 0, 0],
    ]


class TestHsnSacCodeWiseStockXlsHeaders(unittest.TestCase):
    def test_series_suffix_headers_map(self):
        self.assertEqual(_xls_norm_header("OPENING STOCK-1"), "op")
        self.assertEqual(_xls_norm_header("OPENING VALUE-1"), "opval")
        self.assertEqual(_xls_norm_header("PURCHASE-1"), "pur")
        self.assertEqual(_xls_norm_header("PUR VALUE-1"), "purval")
        self.assertEqual(_xls_norm_header("NET SALE-1"), "sale")
        self.assertEqual(_xls_norm_header("NET SALE VALUE-1"), "sval")
        self.assertEqual(_xls_norm_header("CLOSING STOCK-1"), "bal")
        self.assertEqual(_xls_norm_header("CLOSING VALUE-(PUR. RATE)"), "bval")
        self.assertEqual(_xls_norm_header("CLOSING VALUE-(SALE RATE)"), "ignore")
        self.assertEqual(_xls_norm_header("ITEM NAME"), "item")

    def test_best_header_detects_stock_grid(self):
        idx, colmap, score = _xls_best_header(_rows())
        self.assertEqual(idx, 1)
        self.assertGreaterEqual(score, 10)
        self.assertEqual(colmap.get("item"), 1)
        self.assertEqual(colmap.get("op"), 2)
        self.assertEqual(colmap.get("sale"), 6)
        self.assertEqual(colmap.get("bal"), 8)
        self.assertEqual(colmap.get("bval"), 9)


class TestHsnSacCodeWiseStockXlsExtract(unittest.TestCase):
    def _extract(self, rows: List[List[Any]] | None = None) -> Dict[str, Any]:
        data = rows if rows is not None else _rows()
        result = empty_result("hsn_sac.xlsx", "xlsx")
        formats = [[None] * 13 for _ in data]
        return _xls_fill_from_rows(result, data, formats, "Report")

    def test_products_and_blank_purchase_cells(self):
        result = self._extract()
        items = result.get("line_items") or []
        self.assertGreaterEqual(len(items), 3)
        by_name = {i["product_name"]: i for i in items}
        self.assertIn("ABANA TAB. (60)", by_name)
        abana = by_name["ABANA TAB. (60)"]
        self.assertEqual(abana["opening_qty"], 89.0)
        self.assertEqual(abana["receipts_qty"], 0.0)
        self.assertEqual(abana["sales_qty"], 52.0)
        self.assertEqual(abana["closing_qty"], 37.0)
        self.assertEqual(abana["sales_value"], 8716.24)
        self.assertEqual(abana["closing_value"], 5898.55)

        arjuna = by_name["ARJUNA CAP.(60)"]
        self.assertEqual(arjuna["opening_qty"], 11.0)
        self.assertEqual(arjuna["receipts_qty"], 20.0)
        self.assertEqual(arjuna["sales_qty"], 28.0)
        self.assertEqual(arjuna["closing_qty"], 3.0)

        # Blank NET SALE on HIORA — null, not Op−Close identity (39).
        hiora = by_name["HIORA-K M/WASH 150 ML."]
        self.assertIsNone(hiora.get("sales_qty"))
        self.assertIsNone(hiora.get("sales_value"))
        self.assertEqual(
            ((hiora.get("extra") or {}).get("field_source") or {}).get("sales_qty"),
            "missing",
        )

        # GRAND TOTALS must not become a product row.
        self.assertFalse(
            any("GRAND" in str(i.get("product_name") or "").upper() for i in items)
        )

    def test_prefers_last_grand_totals(self):
        result = self._extract()
        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(extra.get("total_row_source"), "xls_grand_total")
        self.assertIn("GRAND", str(extra.get("total_row_label") or "").upper())
        self.assertEqual(totals.get("sales_qty"), 3229.0)
        self.assertEqual(totals.get("closing_qty"), 3948.77)
        self.assertEqual(totals.get("sales_value"), 541767.69)
        self.assertEqual(totals.get("closing_value"), 522508.05)
        self.assertEqual(extra.get("opening_qty"), 4875.17)
        self.assertEqual(extra.get("receipts_qty"), 2268.0)
        # Intermediate TOTAL 100/20/90 must not win.
        self.assertNotEqual(totals.get("sales_qty"), 20.0)
        self.assertNotEqual(totals.get("closing_qty"), 90.0)

    def test_blank_sales_qty_stays_null_not_identity(self):
        result = self._extract(_audit_rows())
        by_name = {i["product_name"]: i for i in result["line_items"]}
        bonn = by_name["BONNISAN 200 ML."]
        self.assertEqual(bonn["opening_qty"], -1.6)
        self.assertIsNone(bonn.get("sales_qty"))
        self.assertIsNone(bonn.get("sales_value"))
        self.assertNotEqual(
            ((bonn.get("extra") or {}).get("field_source") or {}).get("sales_qty"),
            "excel_sale_identity",
        )

        clarina = by_name["CLARINA CREAM (30GM.)"]
        self.assertIsNone(clarina.get("sales_qty"))
        self.assertEqual(clarina.get("sales_value"), 24.07)
        # Must not invent sales_qty = opening − closing (= 2).
        self.assertNotEqual(clarina.get("sales_qty"), 2.0)

        koflet = by_name["KOFLET-SF SYP(100ML"]
        self.assertIsNone(koflet.get("sales_qty"))
        self.assertEqual(koflet.get("sales_value"), 192.0)
        self.assertNotEqual(koflet.get("sales_qty"), 2.0)

    def test_sales_value_isolated_from_opening_qty(self):
        result = self._extract(_audit_rows())
        bonn = next(
            i
            for i in result["line_items"]
            if i.get("product_name") == "BONNISAN 200 ML."
        )
        # Never copy opening_qty (−1.6) into sales_value.
        self.assertIsNone(bonn.get("sales_value"))
        self.assertNotEqual(bonn.get("sales_value"), bonn.get("opening_qty"))

    def test_product_name_packing_suffix_preserved(self):
        result = self._extract(_audit_rows())
        names = {i.get("product_name") for i in result["line_items"]}
        self.assertIn("BONNISAN 200 ML.", names)
        self.assertIn("CLARINA CREAM (30GM.)", names)
        self.assertIn("KOFLET-SF SYP(100ML", names)
        self.assertIn("HIORA TOOTHPASTE (50GM)", names)
        self.assertIn("HIORA-SG 10GM.", names)
        # Must not peel packing into a separate field for this layout.
        tooth = next(
            i
            for i in result["line_items"]
            if str(i.get("product_name") or "").startswith("HIORA TOOTHPASTE")
        )
        self.assertEqual(tooth["product_name"], "HIORA TOOTHPASTE (50GM)")
        self.assertFalse(tooth.get("packing"))

    def test_negative_and_decimal_qtys_preserved(self):
        result = self._extract(_audit_rows())
        by_name = {i["product_name"]: i for i in result["line_items"]}
        self.assertEqual(by_name["BONNISAN 200 ML."]["opening_qty"], -1.6)
        sg = by_name["HIORA-SG 10GM."]
        self.assertEqual(sg["sales_qty"], -1.0)
        self.assertEqual(sg["sales_value"], -61.87)

    def test_grand_totals_authoritative_and_mismatch_flagged(self):
        result = self._extract(_audit_rows())
        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(extra.get("total_row_source"), "xls_grand_total")
        # Footer stays authoritative — not replaced by line sums.
        self.assertEqual(totals.get("sales_qty"), 999.0)
        self.assertEqual(totals.get("sales_value"), 9999.0)
        self.assertTrue(extra.get("TOTAL_MISMATCH"))
        self.assertIn("TOTAL_MISMATCH", extra.get("flags") or [])
        mismatched = extra.get("total_mismatch_fields") or {}
        self.assertIn("sales_qty", mismatched)
        # Line sums recorded; printed values untouched.
        self.assertEqual(extra.get("line_sales_qty_sum"), 2.0)  # −1 + 3
        self.assertEqual(totals.get("sales_qty"), 999.0)
        validation = extra.get("printed_total_validation") or {}
        self.assertTrue(validation.get("compared"))
        self.assertFalse(validation.get("ok"))


if __name__ == "__main__":
    unittest.main()
