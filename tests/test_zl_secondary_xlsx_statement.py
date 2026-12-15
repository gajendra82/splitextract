"""ZL secondary stock tabular .xlsx extraction checks."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from services.sales_statement_extractor import (
    _find_zl_secondary_xlsx_header,
    extract_sales_statement,
)

SAMPLE = Path(
    r"C:\Users\amnsa\Downloads\ZL_2026_August\0000700210_2026_08_ZL_18_8184_05092026091719.xlsx"
)


def _write_zl_xlsx(rows) -> str:
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    import os

    os.close(fd)
    wb.save(path)
    return path


class TestZlSecondaryHeaderDetect(unittest.TestCase):
    def test_detects_header(self):
        rows = [
            [
                "Customer_name",
                "Material_code",
                "Material_name",
                "Mrp",
                "Secondaryrate",
                "Opening_bal_qty",
                "Primary_qty",
                "Closing_bal_qty",
                "Year",
                "Month",
                "Division",
                "Customer_code",
            ]
        ]
        found = _find_zl_secondary_xlsx_header(rows)
        self.assertIsNotNone(found)
        idx, keys = found
        self.assertEqual(idx, 0)
        self.assertEqual(keys["materialname"], 2)
        self.assertEqual(keys["openingbalqty"], 5)

    def test_marg_header_not_detected(self):
        rows = [
            [
                "PRODUCT DESCRIPTION",
                "OPENING\nSTOCK",
                "PURCHASE\nQUANTITY",
                "CLOSING\nSTOCK",
                "RATE",
            ]
        ]
        self.assertIsNone(_find_zl_secondary_xlsx_header(rows))


class TestZlSecondaryParse(unittest.TestCase):
    def setUp(self):
        self.path = _write_zl_xlsx(
            [
                [
                    "Customer_name",
                    "Material_code",
                    "Material_name",
                    "Mrp",
                    "Secondaryrate",
                    "Opening_bal_qty",
                    "Primary_qty",
                    "Closing_bal_qty",
                    "Year",
                    "Month",
                    "Division",
                    "Customer_code",
                ],
                [
                    "AMBICA AGENCIES",
                    "7002319",
                    "AACTARIL SOAP 75G INDIA",
                    "115",
                    77.68,
                    "60",
                    "0.00",
                    "0",
                    "2026",
                    "8",
                    "ZL",
                    "0000700210",
                ],
                [
                    "AMBICA AGENCIES",
                    "7000004",
                    "ABANA TABS 60 s",
                    "220",
                    148.6,
                    "0",
                    "0.00",
                    "0",
                    "2026",
                    "8",
                    "ZL",
                    "0000700210",
                ],
            ]
        )

    def tearDown(self):
        Path(self.path).unlink(missing_ok=True)

    def test_maps_fields_and_null_sales(self):
        result = extract_sales_statement(
            Path(self.path).read_bytes(), "zl_sample.xlsx"
        )
        self.assertEqual(result["stockist_name"], "AMBICA AGENCIES")
        self.assertEqual(result["period_from"], "2026-08-01")
        self.assertEqual(result["period_to"], "2026-08-31")
        self.assertEqual(result["totals"]["extra"].get("customer_code"), "0000700210")
        self.assertEqual(result["totals"]["extra"].get("division"), "ZL")
        self.assertIsNone(result["totals"]["sales_value"])
        self.assertIsNone(result["totals"]["closing_value"])
        self.assertEqual(len(result["line_items"]), 2)

        first = result["line_items"][0]
        self.assertEqual(first["product_code"], "7002319")
        self.assertEqual(first["product_name"], "AACTARIL SOAP 75G INDIA")
        self.assertEqual(first["opening_qty"], 60.0)
        self.assertEqual(first["receipts_qty"], 0.0)
        self.assertEqual(first["closing_qty"], 0.0)
        self.assertIsNone(first["sales_qty"])
        self.assertIsNone(first["sales_value"])
        self.assertEqual(first["extra"]["field_source"]["sales_qty"], "missing")
        cand = next(
            c
            for c in first["extra"]["candidates"]
            if c.get("source") == "zl_opening_primary_missing_sales"
        )
        self.assertEqual(cand["fields"]["sales_qty"], 60.0)
        self.assertIsNone(first["closing_value"])
        self.assertEqual(first["extra"]["mrp"], 115.0)
        self.assertEqual(first["extra"]["secondary_rate"], 77.68)

        zero_row = result["line_items"][1]
        self.assertEqual(zero_row["opening_qty"], 0.0)
        self.assertEqual(zero_row["receipts_qty"], 0.0)
        self.assertEqual(zero_row["closing_qty"], 0.0)
        # Must not use Customer_name as product
        self.assertNotEqual(zero_row["product_name"], "AMBICA AGENCIES")

    def test_derived_sales_write_remains_available_when_enabled(self):
        """Remote write path stays in the parser. The default gate leaves it off."""
        with patch(
            "services.sales_statement_extractor._zl_secondary_write_derived_sales_enabled",
            return_value=True,
        ):
            result = extract_sales_statement(
                Path(self.path).read_bytes(), "zl_sample.xlsx"
            )
        self.assertEqual(result["totals"]["sales_value"], round(60 * 115, 2))
        first = result["line_items"][0]
        self.assertEqual(first["sales_qty"], 60.0)
        self.assertEqual(first["sales_value"], round(60 * 115, 2))
        self.assertEqual(first["extra"]["field_source"]["sales_qty"], "derived")
        self.assertEqual(
            first["extra"].get("sales_value_at_secondary_rate"),
            round(60 * 77.68, 2),
        )

    def test_closing_value_is_closing_qty_times_secondary_rate(self):
        path = _write_zl_xlsx(
            [
                [
                    "Customer_name",
                    "Material_code",
                    "Material_name",
                    "Mrp",
                    "Secondaryrate",
                    "Opening_bal_qty",
                    "Primary_qty",
                    "Closing_bal_qty",
                    "Year",
                    "Month",
                    "Division",
                    "Customer_code",
                ],
                [
                    "National Pharma",
                    "7000107",
                    "CONFIDO TABS (FC) 60 s (AQ)",
                    "255",
                    172.23,
                    "132",
                    "0.00",
                    "126",
                    "2026",
                    "8",
                    "ZL",
                    "0000735025",
                ],
                [
                    "National Pharma",
                    "7000260",
                    "LIV.52 SYRUP 200ml",
                    "234",
                    158.05,
                    "1",
                    "175.00",
                    "124",
                    "2026",
                    "8",
                    "ZL",
                    "0000735025",
                ],
            ]
        )
        try:
            raw = Path(path).read_bytes()
            result = extract_sales_statement(raw, "national.xlsx")
            with patch(
                "services.sales_statement_extractor._zl_secondary_write_derived_sales_enabled",
                return_value=True,
            ):
                written = extract_sales_statement(raw, "national.xlsx")
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(
            result["totals"]["extra"].get("extraction_method"), "zl_secondary_xlsx"
        )
        self.assertIsNone(result["totals"]["sales_value"])
        # CONFIDO 132+0-126=6, LIV.52 1+175-124=52 at Mrp. Written only when the gate is on.
        self.assertEqual(written["totals"]["sales_value"], round(6 * 255 + 52 * 234, 2))
        confido = result["line_items"][0]
        self.assertEqual(confido["opening_qty"], 132.0)
        self.assertEqual(confido["receipts_qty"], 0.0)
        self.assertEqual(confido["closing_qty"], 126.0)
        self.assertIsNone(confido["sales_qty"])
        self.assertEqual(confido["closing_value"], round(126 * 172.23, 2))
        self.assertEqual(confido["extra"]["unit_rate"], 172.23)
        self.assertEqual(confido["extra"]["expected_closing"], 126.0)
        self.assertTrue(confido["extra"]["stock_identity_ok"])
        liv = result["line_items"][1]
        self.assertEqual(liv["receipts_qty"], 175.0)
        self.assertEqual(liv["closing_qty"], 124.0)
        self.assertEqual(liv["closing_value"], round(124 * 158.05, 2))
        self.assertEqual(
            result["totals"]["closing_value"],
            round(126 * 172.23 + 124 * 158.05, 2),
        )
        self.assertTrue(result["totals"]["extra"]["stock_validation"]["is_valid"])

    def test_negative_primary_with_sparse_movement_reconciles_cleanly(self):
        header = [
            "Customer_name",
            "Material_code",
            "Material_name",
            "Mrp",
            "Secondaryrate",
            "Opening_bal_qty",
            "Primary_qty",
            "Closing_bal_qty",
            "Year",
            "Month",
            "Division",
            "Customer_code",
        ]
        rows = [header]
        for code, name, mrp, rate, pri in (
            ("7000918", "AYURSLIM CAPS 3x60 s", "861", 584.5, "-1.00"),
            ("7000143", "GASEX SYRUP ELAICHI FLVR 200ml", "150", 101.31, "-4.00"),
            ("7002552", "HIMCOCID SUSPENSION 200ML", "145", 97.94, "-2.00"),
        ):
            rows.append(
                [
                    "SHIV SHAKTI PHARMA",
                    code,
                    name,
                    mrp,
                    rate,
                    "0",
                    pri,
                    "0",
                    "2026",
                    "10",
                    "ZI                  ",
                    "0000709395",
                ]
            )
        for idx in range(25):
            rows.append(
                [
                    "SHIV SHAKTI PHARMA",
                    f"709{idx:04d}",
                    f"SAMPLE ITEM {idx}",
                    "110",
                    74.67,
                    "0",
                    "0.00",
                    "0",
                    "2026",
                    "10",
                    "ZI                  ",
                    "0000709395",
                ]
            )
        path = _write_zl_xlsx(rows)
        try:
            result = extract_sales_statement(
                Path(path).read_bytes(), "0000709395_ZI_2026_10_29458.xlsx"
            )
        finally:
            Path(path).unlink(missing_ok=True)
        extra = result["totals"]["extra"]
        self.assertEqual(result["stockist_name"], "SHIV SHAKTI PHARMA")
        self.assertEqual(result["period_from"], "2026-10-01")
        self.assertEqual(result["period_to"], "2026-10-31")
        self.assertEqual(extra.get("division"), "ZI")
        self.assertEqual(extra.get("customer_code"), "0000709395")
        self.assertEqual(extra.get("receipts_qty"), -7.0)
        self.assertEqual(len(result["line_items"]), 28)
        self.assertEqual(extra.get("stock_identity_fail_count"), 0)
        self.assertTrue((extra.get("stock_validation") or {}).get("is_valid"))
        self.assertTrue((extra.get("source_reconciliation") or {}).get("is_valid"))
        self.assertEqual(
            (extra.get("shadow_row_classification") or {}).get("valid_ratio"), 1.0
        )
        self.assertEqual((extra.get("extraction_quality") or {}).get("quality"), "good")
        self.assertEqual((extra.get("extraction_quality") or {}).get("score"), 100)
        gasex = next(
            i for i in result["line_items"] if i["product_code"] == "7000143"
        )
        self.assertEqual(gasex["receipts_qty"], -4.0)
        self.assertIsNone(gasex["sales_qty"])
        self.assertEqual(gasex["extra"].get("row_status"), "VALID")


@unittest.skipUnless(SAMPLE.exists(), "ZL sample xlsx not on this machine")
class TestZlSecondarySampleFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = extract_sales_statement(SAMPLE.read_bytes(), SAMPLE.name)

    def test_sample(self):
        self.assertEqual(self.result["stockist_name"], "AMBICA AGENCIES")
        self.assertEqual(self.result["period_from"], "2026-08-01")
        self.assertEqual(self.result["period_to"], "2026-08-31")
        self.assertEqual(len(self.result["line_items"]), 71)
        self.assertEqual(self.result["totals"]["extra"].get("customer_code"), "0000700210")
        aact = next(
            i
            for i in self.result["line_items"]
            if i["product_code"] == "7002319"
        )
        self.assertEqual(aact["product_name"], "AACTARIL SOAP 75G INDIA")
        self.assertEqual(aact["opening_qty"], 60.0)
        self.assertEqual(aact["receipts_qty"], 0.0)
        self.assertIsNone(aact["sales_qty"])
        self.assertIsNone(aact["sales_value"])
        self.assertIsNone(aact["closing_value"])


_NATIONAL = Path(
    r"C:\Users\adity\Downloads\ZL_2026_August"
    r"\0000735025_2026_08_ZL_07_8219_01092026150555.xlsx"
)


@unittest.skipUnless(os.path.exists(_NATIONAL), "source workbook is not on this machine")
class TestNationalPharmaZlSecondary(unittest.TestCase):
    def test_source_closing_value_uses_secondary_rate(self):
        result = extract_sales_statement(_NATIONAL.read_bytes(), _NATIONAL.name)
        self.assertEqual(result["stockist_name"], "National Pharma")
        self.assertEqual(
            result["totals"]["extra"].get("extraction_method"), "zl_secondary_xlsx"
        )
        self.assertEqual(len(result["line_items"]), 77)
        self.assertTrue(result["totals"]["extra"]["stock_validation"]["is_valid"])
        confido = next(
            item for item in result["line_items"] if item["product_code"] == "7000107"
        )
        self.assertEqual(confido["opening_qty"], 132.0)
        self.assertEqual(confido["closing_qty"], 126.0)
        self.assertIsNone(confido["sales_qty"])
        self.assertEqual(confido["closing_value"], round(126 * 172.23, 2))
        liv = next(
            item for item in result["line_items"] if item["product_code"] == "7000260"
        )
        self.assertEqual(liv["opening_qty"], 1.0)
        self.assertEqual(liv["receipts_qty"], 175.0)
        self.assertEqual(liv["closing_qty"], 124.0)
        self.assertEqual(liv["closing_value"], round(124 * 158.05, 2))


if __name__ == "__main__":
    unittest.main()
