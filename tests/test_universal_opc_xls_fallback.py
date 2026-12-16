"""Universal Opening | Primary/Receipt | Closing Excel fallback (no sales column).

Sales qty = Opening + Primary - Closing; sales value = sales qty x MRP.
"""
import io
import unittest

import openpyxl

from services.sales_statement_extractor import (
    _find_universal_opc_header,
    extract_sales_statement,
)


def _xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class UniversalOpcHeaderTests(unittest.TestCase):
    def test_detects_variant_headers(self):
        rows = [["ABC PHARMA"], ["Product Name", "MRP", "Rate", "Opening Stock", "Receipt", "Closing Stock"]]
        ri, cols = _find_universal_opc_header(rows)
        self.assertEqual(ri, 1)
        self.assertEqual(cols["openingbalqty"], 3)
        self.assertEqual(cols["primaryqty"], 4)
        self.assertEqual(cols["closingbalqty"], 5)
        self.assertEqual(cols["mrp"], 1)

    def test_rejects_sheet_with_sales_column(self):
        rows = [["Item Name", "Opening", "Purchase", "Sales", "Closing"]]
        self.assertIsNone(_find_universal_opc_header(rows))


class UniversalOpcExtractTests(unittest.TestCase):
    def test_derives_sales_at_mrp(self):
        data = _xlsx([
            ["SHREE MEDICOS - STOCK OCT 2026"],
            ["Item Name", "Pack", "MRP", "Op Stock", "Purchase", "Cl Stock"],
            ["LIV 52 TAB", "100S", 200, 10, 20, 12],
            ["CYSTONE TAB", "60S", 150, 5, 0, 1],
            ["SEPTILIN TAB", "60S", 180, 3, 0, 3],
            ["TOTAL", None, None, 18, 20, 16],
        ])
        result = extract_sales_statement(data, "shree.xlsx")
        items = result["line_items"]
        self.assertEqual(len(items), 3)
        by = {i["product_name"]: i for i in items}
        self.assertEqual(by["LIV 52 TAB"]["sales_qty"], 18.0)
        self.assertEqual(by["LIV 52 TAB"]["sales_value"], 3600.0)
        self.assertEqual(by["CYSTONE TAB"]["sales_qty"], 4.0)
        self.assertEqual(by["SEPTILIN TAB"]["sales_qty"], 0.0)
        self.assertEqual(result["totals"]["sales_value"], 18 * 200 + 4 * 150)
        self.assertTrue(result["totals"]["extra"].get("universal_opc_fallback"))

    def test_blank_closing_template_not_derived(self):
        data = _xlsx([
            ["Product Name", "MRP", "Opening", "Receipt", "Closing"],
            ["LIV 52 TAB", 200, 10, 20, None],
            ["CYSTONE TAB", 150, 5, 0, None],
            ["SEPTILIN TAB", 180, 3, 0, None],
        ])
        try:
            result = extract_sales_statement(data, "blank.xlsx")
        except ValueError:
            return
        self.assertFalse(result["totals"]["extra"].get("universal_opc_fallback"))


if __name__ == "__main__":
    unittest.main()
