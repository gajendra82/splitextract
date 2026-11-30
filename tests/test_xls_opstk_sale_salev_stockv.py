"""STOCK AND SALES STATEMENT XLS: OPSTK|PURC|SALE|STOCK|SALEV|STOCKV.

Compact SALEV/STOCKV/PURC must map to sval/bval/pur. Manufacturer section
totals printed in the PCode column (blank Product Name) must not become SKUs.
"""

from __future__ import annotations

import io
import unittest
from pathlib import Path

from openpyxl import Workbook

from services.sales_statement_extractor import (
    _xls_norm_header,
    extract_sales_statement,
)


FIXTURE = Path(
    r"C:\Users\adity\Downloads\STOCK_AND_SALES_STATEMENT-01 10 26-Phoolcahnd_Jain_GRP.xls"
)


def _opstk_salev_xlsx_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["demo medical agency"])
    ws.append(["STOCK AND SALES STATEMENT"])
    ws.append(["From Month : SEP 2026   Upto Month : SEP 2026"])
    ws.append(["MFGR : HIMALAYA WELLNESS COMPANY"])
    ws.append(
        [
            "SALE : 4335.26 STOCK : 3675.2 EXSTK : 0 STK120 : 0",
        ]
    )
    ws.append(
        [
            "PCode",
            "Product Name",
            "Pack",
            "OPSTK",
            "PURC",
            "Jul",
            "Aug",
            "SALE",
            "STOCK",
            "SALEV",
            "STOCKV",
        ]
    )
    ws.append(["HIMALAYA WELLNESS COMPANY"])
    ws.append([3702, "ABANA TAB", "60TAB", 27, "", 3, 20, 17, 10, 2849.54, 1424.8])
    ws.append(
        [3707, "ASHVAGANDHA CAP", "60TAB", "", 180, 47, 57, 47, 133, 8961.96, 17468.22]
    )
    # Manufacturer section total in PCode, blank Product Name — not a SKU.
    ws.append(
        [
            "HIMALAYA WELLNESS COMPANY",
            "",
            "",
            27,
            180,
            50,
            77,
            64,
            143,
            11811.5,
            18893.02,
        ]
    )
    ws.append(
        ["GRAND TOTAL", "", "", 27, 180, 50, 77, 64, 143, 11811.5, 18893.02]
    )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestXlsOpstkSaleSalevStockvAliases(unittest.TestCase):
    def test_compact_headers_map_to_qty_value_roles(self):
        self.assertEqual(_xls_norm_header("PURC"), "pur")
        self.assertEqual(_xls_norm_header("SALEV"), "sval")
        self.assertEqual(_xls_norm_header("STOCKV"), "bval")
        self.assertEqual(_xls_norm_header("Sale Val"), "sval")
        self.assertEqual(_xls_norm_header("STOCK"), "bal")
        self.assertEqual(_xls_norm_header("OPSTK"), "op")
        self.assertEqual(_xls_norm_header("PCode"), "product_code")
        self.assertEqual(_xls_norm_header("PURCV"), "purval")


class TestXlsOpstkSaleSalevStockvExtract(unittest.TestCase):
    def test_salev_stockv_and_skips_company_section_total(self):
        result = extract_sales_statement(
            _opstk_salev_xlsx_bytes(), "opstk_salev_stockv.xlsx"
        )
        items = result.get("line_items") or []
        names = [str(it.get("product_name") or "") for it in items]
        self.assertNotIn("HIMALAYA WELLNESS COMPANY", names)
        self.assertFalse(any("Company Total" in n for n in names))
        self.assertEqual(len(items), 2)

        by_name = {str(it.get("product_name") or "").upper(): it for it in items}
        abana = by_name["ABANA TAB"]
        self.assertEqual(abana.get("opening_qty"), 27.0)
        self.assertEqual(abana.get("sales_qty"), 17.0)
        self.assertEqual(abana.get("sales_value"), 2849.54)
        self.assertEqual(abana.get("closing_qty"), 10.0)
        self.assertEqual(abana.get("closing_value"), 1424.8)

        ash = by_name["ASHVAGANDHA CAP"]
        self.assertEqual(ash.get("receipts_qty"), 180.0)
        self.assertEqual(ash.get("sales_qty"), 47.0)
        self.assertEqual(ash.get("sales_value"), 8961.96)
        self.assertEqual(ash.get("closing_value"), 17468.22)

        totals = result.get("totals") or {}
        self.assertEqual(totals.get("sales_value"), 11811.5)
        self.assertEqual(totals.get("closing_value"), 18893.02)
        extra = totals.get("extra") or {}
        mapping = extra.get("column_mapping") or {}
        self.assertEqual((mapping.get("sales_value") or {}).get("header"), "SALEV")
        self.assertEqual((mapping.get("closing_value") or {}).get("header"), "STOCKV")


@unittest.skipUnless(FIXTURE.is_file(), "missing OPSTK|SALEV|STOCKV XLS fixture")
class TestXlsOpstkSaleSalevLiveFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = extract_sales_statement(FIXTURE.read_bytes(), FIXTURE.name)
        cls.items = cls.result.get("line_items") or []
        cls.by_name = {
            str(it.get("product_name") or "").upper(): it for it in cls.items
        }
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}

    def test_no_manufacturer_banner_product(self):
        names = [str(it.get("product_name") or "") for it in self.items]
        self.assertNotIn("HIMALAYA WELLNESS COMPANY", names)
        self.assertGreaterEqual(len(self.items), 80)

    def test_printed_salev_on_rows_and_totals(self):
        abana = self.by_name["ABANA TAB"]
        self.assertEqual(abana.get("sales_qty"), 17.0)
        self.assertEqual(abana.get("sales_value"), 2849.54)
        self.assertEqual(abana.get("closing_value"), 1424.8)

        ash = self.by_name["ASHVAGANDHA CAP"]
        self.assertEqual(ash.get("receipts_qty"), 180.0)
        self.assertEqual(ash.get("sales_value"), 8961.96)

        totals = self.result.get("totals") or {}
        self.assertEqual(totals.get("sales_value"), 220140.18)
        self.assertEqual(totals.get("closing_value"), 428739.01)
        line_sv = sum(float(it.get("sales_value") or 0) for it in self.items)
        self.assertAlmostEqual(line_sv, 220140.18, places=2)


if __name__ == "__main__":
    unittest.main()
