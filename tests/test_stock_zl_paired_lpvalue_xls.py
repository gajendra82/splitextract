"""2-row (Movement, LP Value) Excel stock report & '* Total Amount *' footer tests.

Covers workbooks like Stock zl 09-26.xls where:
- Row 4 has movement group names (Opening, Purchase, P.Return, Sales, S.Return,
  Adjust, Rep.Pur, Rep.Sale, Sample, Closing) and Row 5 has Qty / LP Value / Pack / Code.
- Metadata row prints 'Stock Report - for : HIMALAYA ZL : From Date: ... To: ...'.
- Footer row uses single-asterisk '* Total Amount *' carrying both qty and LP Value sums.
"""

from __future__ import annotations

import io
import unittest
from pathlib import Path

from openpyxl import Workbook

from services.sales_statement_extractor import (
    _xls_combine_header_pair,
    _xls_header_colmap,
    _xls_norm_header,
    extract_sales_statement,
)


PARENT_ROW = [
    "",
    "",
    "Opening",
    "Opening",
    "Purchase",
    "Purchase",
    "P.Return",
    "P.Return",
    "Sales",
    "Sales",
    "S.Return",
    "S.Return",
    "Adjust",
    "Adjust",
    "Rep.Pur",
    "Rep.Sale",
    "Sample",
    "Closing",
    "Closing",
    "",
    "",
]

CHILD_ROW = [
    "SrNo",
    "ItemName",
    "Qty",
    "LP Value",
    "Qty",
    "LP Value",
    "Qty",
    "LP Value",
    "Qty",
    "LP Value",
    "Qty",
    "LP Value",
    "Qty",
    "LP Value",
    "Qty",
    "Qty",
    "Qty",
    "Qty",
    "LP Value",
    "Pack",
    "Code",
]


def _build_xlsx(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for r in rows:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _sample_stock_zl_rows():
    return [
        ["NILKANTH AGENCY"],
        ["L-7,AKAR COMPLEX,OPP. SARVASTI BALMANDIR,SHAMDAJI ROAD,MODASA"],
        ["GSTIN : 24AJJPJ5713B1ZO"],
        ["Stock Report - for : HIMALAYA ZL : From Date: 01/09/2026 To: 30/09/2026 "],
        PARENT_ROW,
        CHILD_ROW,
        [
            1,
            "AACTRARIL SOAP",
            110.0,
            8003.35,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            73.41,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            109.0,
            7929.94,
            "75GM",
            5470,
        ],
        [
            2,
            "LIV 52 DS TAB",
            59.0,
            11405.88,
            0.0,
            0.0,
            0.0,
            0.0,
            19.0,
            3673.08,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            40.0,
            7732.80,
            "1*60T",
            "",
        ],
        [
            3,
            "PILEX TAB 60T",
            129.0,
            14845.34,
            100.0,
            16854.00,
            0.0,
            0.0,
            30.0,
            4905.00,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            199.0,
            26794.34,
            "1*60T",
            288,
        ],
        [
            "",
            " * Total Amount * ",
            298.0,
            34255.0,
            100.0,
            16854.0,
            0.0,
            0.0,
            50.0,
            8651.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            348.0,
            32457.0,
            "",
            "",
        ],
    ]


class TestStockZlPairedLpValueXls(unittest.TestCase):
    def test_combine_header_pair_maps_lp_value_and_returns_distinctly(self):
        combined = _xls_combine_header_pair(PARENT_ROW, CHILD_ROW)
        colmap = _xls_header_colmap(combined)
        self.assertEqual(colmap["srno"], 0)
        self.assertEqual(colmap["item"], 1)
        self.assertEqual(colmap["op"], 2)
        self.assertEqual(colmap["opval"], 3)
        self.assertEqual(colmap["pur"], 4)
        self.assertEqual(colmap["purval"], 5)
        self.assertEqual(colmap["pret"], 6)
        self.assertEqual(colmap["pretval"], 7)
        self.assertEqual(colmap["sale"], 8)
        self.assertEqual(colmap["sval"], 9)
        self.assertEqual(colmap["sret"], 10)
        self.assertEqual(colmap["sretval"], 11)
        self.assertEqual(colmap["adjust"], 12)
        self.assertEqual(colmap["adjustval"], 13)
        self.assertEqual(colmap["reppur"], 14)
        self.assertEqual(colmap["repsale"], 15)
        self.assertEqual(colmap["sample"], 16)
        self.assertEqual(colmap["bal"], 17)
        self.assertEqual(colmap["bval"], 18)
        self.assertEqual(colmap["pack"], 19)
        self.assertEqual(colmap["product_code"], 20)
        self.assertEqual(_xls_norm_header("Code"), "product_code")

    def test_extracts_items_paired_values_metadata_and_single_asterisk_total(self):
        result = extract_sales_statement(
            _build_xlsx(_sample_stock_zl_rows()),
            "Stock zl 09-26.xlsx",
        )
        self.assertEqual(result["stockist_name"], "NILKANTH AGENCY")
        self.assertEqual(result["company_name"], "HIMALAYA ZL")
        self.assertEqual(result["report_title"], "Stock Report")
        self.assertEqual(result["period_from"], "2026-09-01")
        self.assertEqual(result["period_to"], "2026-09-30")

        items = result["line_items"]
        self.assertEqual(len(items), 3)
        self.assertFalse(
            any("TOTAL" in str(i.get("product_name") or "").upper() for i in items)
        )

        by_name = {i["product_name"]: i for i in items}
        soap = by_name["AACTRARIL SOAP"]
        self.assertEqual(soap["product_code"], "5470")
        self.assertEqual(soap["packing"], "75GM")
        self.assertEqual(soap["opening_qty"], 110.0)
        self.assertAlmostEqual(soap["extra"]["opening_value"], 8003.35)
        self.assertEqual(soap["receipts_qty"], 0.0)
        self.assertEqual(soap["sales_qty"], 1.0)
        self.assertAlmostEqual(soap["sales_value"], 73.41)
        self.assertEqual(soap["closing_qty"], 109.0)
        self.assertAlmostEqual(soap["closing_value"], 7929.94)

        liv = by_name["LIV 52 DS TAB"]
        self.assertIsNone(liv["product_code"])

        pilex = by_name["PILEX TAB 60T"]
        self.assertEqual(pilex["product_code"], "288")
        self.assertEqual(pilex["receipts_qty"], 100.0)
        self.assertAlmostEqual(pilex["extra"]["receipts_value"], 16854.0)
        self.assertAlmostEqual(pilex["sales_value"], 4905.0)
        self.assertAlmostEqual(pilex["closing_value"], 26794.34)

        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(extra["total_row_source"], "xls_total")
        self.assertEqual(extra["total_row_label"], "Total Amount")
        self.assertEqual(extra["opening_qty"], 298.0)
        self.assertEqual(extra["opening_value"], 34255.0)
        self.assertEqual(extra["receipts_qty"], 100.0)
        self.assertEqual(extra["receipts_value"], 16854.0)
        self.assertEqual(totals["sales_qty"], 50.0)
        self.assertEqual(totals["sales_value"], 8651.0)
        self.assertEqual(totals["closing_qty"], 348.0)
        self.assertEqual(totals["closing_value"], 32457.0)

        self.assertTrue(extra["stock_validation"]["is_valid"])
        self.assertTrue(extra["financial_validation"]["is_valid"])
        self.assertTrue(extra["source_reconciliation"]["is_valid"])
        self.assertTrue(extra["arithmetic_validation"]["is_valid"])
        self.assertTrue(extra["footer_qty_validation"]["is_valid"])

    def test_qty_only_grid_still_treats_total_amount_row_as_amt(self):
        rows = [
            ["ItemName", "Opening", "Purchase", "Sales", "Closing"],
            ["LIV 52 TAB", 10, 0, 2, 8],
            ["Total Qty", 10, 0, 2, 8],
            ["Total Amount", 1200.0, 0.0, 240.0, 960.0],
        ]
        result = extract_sales_statement(_build_xlsx(rows), "qty_and_amt_footer.xlsx")
        self.assertEqual(len(result["line_items"]), 1)
        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(totals["sales_qty"], 2.0)
        self.assertEqual(totals["closing_qty"], 8.0)
        self.assertEqual(extra["opening_value"], 1200.0)
        self.assertEqual(totals["sales_value"], 240.0)
        self.assertEqual(totals["closing_value"], 960.0)

    def test_live_stock_zl_copy_if_present(self):
        sample = (
            Path(__file__).resolve().parents[1] / "Stock zl 09-26.xls"
        )
        if not sample.is_file():
            self.skipTest(f"missing {sample}")
        result = extract_sales_statement(sample.read_bytes(), sample.name)
        self.assertEqual(len(result["line_items"]), 18)
        self.assertEqual(result["company_name"], "HIMALAYA ZL")
        self.assertEqual(result["report_title"], "Stock Report")


if __name__ == "__main__":
    unittest.main()
