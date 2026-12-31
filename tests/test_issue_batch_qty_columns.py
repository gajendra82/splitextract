"""Qty columns that the issue batch stored as zero or as a rate/value.

Bare OPENING/RECEIPT/ISSUE/CLOSING sheets keep the printed ISSUE as sales.
SALE+CLOSING lines with a trailing RE-ORDER do not move that number into closing.
"""

from __future__ import annotations

import unittest
from io import BytesIO

from openpyxl import Workbook

from services.sales_statement_extractor import (
    _find_marg_erp_xls_header,
    _medica_opstk_header,
    _parse_marg_erp_xls,
    _parse_sale_closing_only_text_pdf,
    extract_sales_statement,
)


def _xlsx_bytes(rows):
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


class _Page:
    def __init__(self, text: str):
        self._text = text

    def get_text(self, kind: str = "text"):
        return self._text if kind == "text" else []


class TestBareIssueReceiptXls(unittest.TestCase):
    def test_issue_column_is_sales_qty_and_dash_is_zero(self):
        rows = [
            ["P S ENTERPRISES", "", "", "", ""],
            ["STOCK & SALES ANALYSIS (HIMALAYA) 01-10-2026 - 31-10-2026"],
            ["ITEM DESCRIPTION", "OPENING", "RECEIPT", "ISSUE", "CLOSING"],
            ["CYSTONE TABLETS 60'S", 300, "     -", 300, "     -"],
            ["EVECARE SYRUP 200ML", 24, "     -", "   -", 24],
        ]
        header = _find_marg_erp_xls_header(rows)
        self.assertIsNotNone(header)
        result = _parse_marg_erp_xls(rows, "27471_HIMALAYA.xls", ".xls", header)
        by = {it["product_name"]: it for it in result["line_items"]}
        cystone = by["CYSTONE TABLETS 60'S"]
        self.assertEqual(cystone["opening_qty"], 300.0)
        self.assertEqual(cystone["receipts_qty"], 0.0)
        self.assertEqual(cystone["sales_qty"], 300.0)
        self.assertEqual(cystone["closing_qty"], 0.0)
        evecare = by["EVECARE SYRUP 200ML"]
        self.assertEqual(evecare["sales_qty"], 0.0)
        self.assertEqual(evecare["closing_qty"], 24.0)

    def test_issue_sale_parenthetical_is_sales_qty(self):
        rows = [
            ["PRODUCT NAME", "OPENING", "RECEIPT (PUR)", "ISSUE (SALE)", "CLOSING"],
            ["BLEMINOR BLEMISH CREAM 30ML", 10, 0, 9, 1],
        ]
        header = _find_marg_erp_xls_header(rows)
        self.assertIsNotNone(header)
        result = _parse_marg_erp_xls(rows, "31411.xlsx", ".xlsx", header)
        item = result["line_items"][0]
        self.assertEqual(item["opening_qty"], 10.0)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["sales_qty"], 9.0)
        self.assertEqual(item["closing_qty"], 1.0)
        rows.append(["VALUE IN RUPEES", 48869, 104324, 83839, 70551])
        result = _parse_marg_erp_xls(rows, "31411.xlsx", ".xlsx", header)
        names = [it["product_name"] for it in result["line_items"]]
        self.assertNotIn("VALUE IN RUPEES", names)
        self.assertEqual(result["totals"].get("sales_value"), 83839.0)


_SALE_CLOSING = """
LORD BUDDHA AYURVEDIC MEDICINE
STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS COMPANY(ZANDRA)) 01-10-2026 - 31-10-2026
ITEM DESCRIPTION                    <===SALE===>   <==CLOSING==>     RE-ORDER M.EXP
ARJUNA TAB                1X60         0       0      12    2502       - 12/27
BONNISAN DROP             30ML        10     682      10     661       5  5/29
CYSTONE TAB               60T        390   64308       0       0     585
  Total                             1479  245721     471   85164    1880
"""


class TestSaleClosingReorder(unittest.TestCase):
    def test_reorder_stays_out_of_qty_and_value(self):
        result = _parse_sale_closing_only_text_pdf(
            [_Page(_SALE_CLOSING)], "32200_REPORT.pdf"
        )
        self.assertIsNotNone(result)
        by = {it["product_name"]: it for it in result["line_items"]}
        cystone = by["CYSTONE TAB 60T"]
        self.assertEqual(cystone["sales_qty"], 390.0)
        self.assertEqual(cystone["sales_value"], 64308.0)
        self.assertEqual(cystone["closing_qty"], 0.0)
        self.assertEqual(cystone["closing_value"], 0.0)
        self.assertEqual(cystone["extra"]["reorder_qty"], 585.0)
        bonn = by["BONNISAN DROP 30ML"]
        self.assertEqual(bonn["sales_qty"], 10.0)
        self.assertEqual(bonn["sales_value"], 682.0)
        self.assertEqual(bonn["closing_qty"], 10.0)
        self.assertEqual(bonn["closing_value"], 661.0)
        arjuna = by["ARJUNA TAB 1X60"]
        self.assertEqual(arjuna["sales_qty"], 0.0)
        self.assertEqual(arjuna["closing_qty"], 12.0)
        self.assertEqual(arjuna["closing_value"], 2502.0)
        self.assertEqual(result["totals"]["sales_value"], 245721.0)


class TestGenericQtyHeaders(unittest.TestCase):
    def test_total_sales_without_free_is_sales_qty(self):
        raw = _xlsx_bytes(
            [
                [
                    "ProductName",
                    "Pack",
                    "OpeningStock",
                    "Purchase Qty w/o Ret and Free",
                    "Total Sales w/o free",
                    "TotalStock",
                    "SaleValue",
                ],
                ["ARJUNA CAP", "60S", 1, 120, 80, 41, 18224.83],
            ]
        )
        item = extract_sales_statement(raw, "31580.xlsx")["line_items"][0]
        self.assertEqual(item["opening_qty"], 1.0)
        self.assertEqual(item["receipts_qty"], 120.0)
        self.assertEqual(item["sales_qty"], 80.0)
        self.assertEqual(item["closing_qty"], 41.0)
        self.assertEqual(item["sales_value"], 18224.83)

    def test_totsalqty_and_numeric_footer_name(self):
        raw = _xlsx_bytes(
            [
                ["SlNo", "Product Name", "Pack", "Op. Stock", "TotPurQty", "TotSalQty", "Cl.Stock"],
                [1, "BONNISAN SYP (S)", "100ML", 94, 224, 224, 94],
                ["Goods Value", 227570.46, 342198.64, 319595.36, 277187.82, None, None],
            ]
        )
        items = extract_sales_statement(raw, "28078.xlsx")["line_items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sales_qty"], 224.0)
        self.assertEqual(items[0]["receipts_qty"], 224.0)
        self.assertEqual(items[0]["opening_qty"], 94.0)

    def test_salesbill_qty_not_salesbill_value(self):
        raw = _xlsx_bytes(
            [
                ["Item Name", "Unit", "OpenBalQty", "OpeningBal", "Purchase", "Purchase", "SalesBill", "SalesBill", "Closing", "ClosingValue"],
                [None, None, None, "Value", "Qty", "Value", "Qty", "Value", "Qty", "By Pur.Rate"],
                ["BONNISAN DROP", "30ML", 19, 1257.61, None, None, 11, 746.6, 8, 529.52],
            ]
        )
        item = extract_sales_statement(raw, "31369.xlsx")["line_items"][0]
        self.assertEqual(item["opening_qty"], 19.0)
        self.assertEqual(item["sales_qty"], 11.0)
        self.assertEqual(item["sales_value"], 746.6)
        self.assertEqual(item["closing_qty"], 8.0)

    def test_repeated_catalogue_uses_active_sheet(self):
        wb = Workbook()
        first = wb.active
        first.title = "agarwal"
        header = ["SL.NO.", "PRODUCT", "NRV", "OPENING STOCK", "PRIMARY SALE", "SECONDARY SALE", "CLOSING STOCK"]
        first.append(["MONTH: OCT2026", "OTHER AGENCY"])
        first.append(header)
        first.append([1, "ABANA TABS", 148, 80, 0, 20, 60])
        active = wb.create_sheet("ATLANTIS")
        active.append(["MONTH: OCT2026", "SEEMA MEDICAL Agency"])
        active.append(header)
        active.append([1, "ABANA TABS", 148, 0, 0, 215, None])
        wb.active = active
        buf = BytesIO()
        wb.save(buf)
        item = extract_sales_statement(buf.getvalue(), "28682.xlsx")["line_items"][0]
        self.assertEqual(item["sales_qty"], 215.0)
        self.assertEqual(item["opening_qty"], 0.0)


class TestMedicaHeaderKind(unittest.TestCase):
    def test_purch_header_does_not_raise_undefined_kind(self):
        def word(x, text):
            return (float(x), 10.0, float(x) + 30.0, 20.0, text)

        words = [
            word(0, "PACKING"),
            word(40, "DESCRIPTION"),
            word(120, "OPSTK"),
            word(160, "PURCH"),
            word(200, "SALE"),
            word(240, "SALEVAL"),
            word(290, "IN/OT"),
            word(330, "STOCK"),
            word(370, "STKVAL"),
        ]
        header = _medica_opstk_header(words)
        self.assertIsNotNone(header)
        self.assertEqual(header["anchors"]["receipts_qty"], 190.0)
        self.assertEqual(header["anchors"]["sales_qty"], 230.0)
        self.assertIn("closing_qty", header["anchors"])
        self.assertEqual(header["y"], 10.0)


if __name__ == "__main__":
    unittest.main()
