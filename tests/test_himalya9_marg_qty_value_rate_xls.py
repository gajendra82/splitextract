"""Marg STOCK & SALES ANALYSIS with RATE + OPENING/RECEIPT/ISSUE/CLOSING×QTY|VALUE.

Regression for HIMALYA-9.XLS family: RATE between ITEM DESCRIPTION and OPENING
must route to marg_qty_value_dump (not purchase_sale_rate), keep printed zeros,
skip chrome banners, and map the final TOTAL qty+value band without shifting
closing_qty into closing_value.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _find_marg_erp_xls_header,
    _find_marg_qty_value_dump_xls_header,
    _marg_printed_number,
    _parse_marg_qty_value_dump_xls,
    _xls_iter_sheets,
    extract_sales_statement,
)

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "himalya9_marg_qty_value_rate.xls"
)

# Synthetic RATE-column family (no hardcoded live SKUs / totals).
RATE_QTY_VALUE_DUMP_ROWS = [
    ["ACME MEDICALS"],
    ["SOME ROAD"],
    ["Phone : 9999999999"],
    ["STOCK & SALES ANALYSIS  (DEMO CO) 01-10-2026 - 31-10-2026"],
    [
        "ITEM DESCRIPTION",
        "RATE",
        "   OPENING",
        "",
        "   RECEIPT",
        "",
        "    ISSUE",
        "",
        "   CLOSING",
        "",
        "DUMP",
    ],
    [
        "",
        "",
        "QTY.",
        "VALUE",
        "QTY.",
        "VALUE",
        "QTY.",
        "VALUE",
        "QTY.",
        "VALUE",
        "QTY.",
    ],
    ["DEMO CO"],
    ["ALPHA TAB                   10TAB", 10.0, 5, 50.0, "-", 0.0, 2, 20.0, 3, 30.0, "-"],
    ["BETA CAP                    20CAP", 20.0, "-", 0.0, 4, 80.0, "-", 0.0, 4, 80.0, "-"],
    # TOTAL omits RATE — qty|value pack starts immediately after the label.
    ["TOTAL", 5, 50.0, 4, 80.0, 2, 20.0, 7, 110.0, 0],
]


@unittest.skipUnless(FIXTURE.exists(), "himalya9_marg_qty_value_rate.xls missing")
class TestHimalya9MargQtyValueRateXls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = FIXTURE.read_bytes()
        for _sheet, rows, _formats, _hidden in _xls_iter_sheets(cls.raw, ".xls"):
            if rows:
                cls.rows = rows
                break
        else:
            raise AssertionError("fixture has no sheet rows")

    def test_rate_column_routes_to_qty_value_dump_not_generic_marg(self):
        self.assertIsNotNone(_find_marg_qty_value_dump_xls_header(self.rows))
        self.assertIsNone(_find_marg_erp_xls_header(self.rows))
        parsed = _parse_marg_qty_value_dump_xls(
            self.rows, FIXTURE.name, ".xls", "Sheet1"
        )
        self.assertIsNotNone(parsed)
        extra = (parsed.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "marg_qty_value_dump_xls")
        self.assertTrue(extra.get("rate_column"))

    def test_extract_98_products_no_chrome_and_final_totals(self):
        result = extract_sales_statement(self.raw, FIXTURE.name)
        items = result.get("line_items") or []
        self.assertEqual(len(items), 98)
        names = [str(it.get("product_name") or "").upper() for it in items]
        for banned in (
            "PHARMA TRADERS",
            "ITEM DESCRIPTION",
            "THE HIMALAYA DRUG COMPANY",
            "OPENING",
            "RECEIPT",
            "ISSUE",
            "CLOSING",
            "RATE",
        ):
            self.assertNotIn(banned, names)

        # Final TOTAL from sheet rows (skip page subtotals). .xls name is OOXML.
        total_rows = []
        for idx, row in enumerate(self.rows):
            label = str((row[0] if row else "") or "").strip().upper()
            if label.startswith("TOTAL") or label.startswith("GRAND"):
                total_rows.append(idx)
        self.assertGreaterEqual(len(total_rows), 1)
        total = self.rows[total_rows[-1]]
        # Final TOTAL omits RATE; page subtotals keep a blank RATE slot.
        if len(total) > 1 and total[1] in (None, ""):
            band = total[2:10]
        else:
            band = total[1:9]
        expected = {
            "opening_qty": _marg_printed_number(band[0]),
            "opening_value": _marg_printed_number(band[1]),
            "receipts_qty": _marg_printed_number(band[2]),
            "purchase_value": _marg_printed_number(band[3]),
            "sales_qty": _marg_printed_number(band[4]),
            "sales_value": _marg_printed_number(band[5]),
            "closing_qty": _marg_printed_number(band[6]),
            "closing_value": _marg_printed_number(band[7]),
        }

        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(float(extra.get("opening_qty")), expected["opening_qty"])
        self.assertEqual(float(extra.get("opening_value")), expected["opening_value"])
        self.assertEqual(float(extra.get("receipts_qty")), expected["receipts_qty"])
        self.assertEqual(
            float(extra.get("purchase_value") or extra.get("receipts_value")),
            expected["purchase_value"],
        )
        self.assertEqual(float(extra.get("sales_qty")), expected["sales_qty"])
        self.assertEqual(
            float((result.get("totals") or {}).get("sales_value")),
            expected["sales_value"],
        )
        self.assertEqual(float(extra.get("closing_qty")), expected["closing_qty"])
        self.assertEqual(
            float((result.get("totals") or {}).get("closing_value")),
            expected["closing_value"],
        )
        # closing_qty must never be parked as closing_value.
        self.assertNotEqual(
            float((result.get("totals") or {}).get("closing_value")),
            expected["closing_qty"],
        )

    def test_all_eight_fields_match_source_cells_and_line_sums(self):
        result = extract_sales_statement(self.raw, FIXTURE.name)
        items = result.get("line_items") or []

        # Walk native sheet rows; skip page chrome / repeated headers / subtotals.
        # Product rows: name, RATE, then OPENING…CLOSING qty|value.
        sheet_products = []
        for idx, row in enumerate(self.rows):
            if not row:
                continue
            raw_name = str(row[0] or "").strip()
            if not raw_name:
                continue
            upper = raw_name.upper()
            if upper.startswith("TOTAL") or upper.startswith("GRAND"):
                continue
            if upper in {
                "ITEM DESCRIPTION",
                "PHARMA TRADERS",
                "THE HIMALAYA DRUG COMPANY",
            }:
                continue
            if "STOCK & SALES ANALYSIS" in upper:
                continue
            # This RATE+qty|value family prints a numeric RATE on every SKU row.
            rate = row[1] if len(row) > 1 else None
            if not isinstance(rate, (int, float)):
                continue
            sheet_products.append(idx)

        self.assertEqual(len(sheet_products), len(items))
        for it, row_idx in zip(items, sheet_products):
            row = self.rows[row_idx]
            self.assertEqual(
                str(it.get("product_name") or "").split()[0].upper(),
                str(row[0] or "").split()[0].upper(),
            )
            # name, rate, op_qty, op_val, rec_qty, rec_val, iss_qty, iss_val, cl_qty, cl_val
            self.assertAlmostEqual(
                float(it.get("opening_qty")), _marg_printed_number(row[2]), places=2
            )
            self.assertAlmostEqual(
                float(it.get("opening_value")), _marg_printed_number(row[3]), places=2
            )
            self.assertAlmostEqual(
                float(it.get("receipts_qty")), _marg_printed_number(row[4]), places=2
            )
            self.assertAlmostEqual(
                float((it.get("extra") or {}).get("purchase_value")),
                _marg_printed_number(row[5]),
                places=2,
            )
            self.assertAlmostEqual(
                float(it.get("sales_qty")), _marg_printed_number(row[6]), places=2
            )
            self.assertAlmostEqual(
                float(it.get("sales_value")), _marg_printed_number(row[7]), places=2
            )
            self.assertAlmostEqual(
                float(it.get("closing_qty")), _marg_printed_number(row[8]), places=2
            )
            self.assertAlmostEqual(
                float(it.get("closing_value")), _marg_printed_number(row[9]), places=2
            )
            for field in (
                "opening_qty",
                "opening_value",
                "receipts_qty",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ):
                self.assertIsNotNone(it.get(field))

        extra = (result.get("totals") or {}).get("extra") or {}
        fin = extra.get("financial_validation") or {}
        self.assertTrue(fin.get("is_valid"))
        self.assertFalse(fin.get("value_identity_enforced"))
        self.assertFalse(fin.get("corrected_values"))
        self.assertEqual(fin.get("mismatch_count"), 0)

    def test_zeros_preserved_not_null(self):
        result = extract_sales_statement(self.raw, FIXTURE.name)
        zero_rows = [
            it
            for it in (result.get("line_items") or [])
            if float(it.get("opening_qty") or 0) == 0
            and float(it.get("closing_qty") or 0) == 0
        ]
        self.assertGreaterEqual(len(zero_rows), 1)
        sample = zero_rows[0]
        self.assertEqual(sample.get("opening_value"), 0.0)
        self.assertEqual(sample.get("sales_value"), 0.0)
        self.assertEqual(sample.get("closing_value"), 0.0)

    def test_dump_qty_keeps_printed_cell_and_printed_footer(self):
        """A printed DUMP cell stays. The TOTAL DUMP stays. Neither is rewritten."""
        result = extract_sales_statement(self.raw, FIXTURE.name)
        items = result.get("line_items") or []
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(float(extra.get("dump_qty")), 0.0)
        sheet_products = []
        for row in self.rows:
            if not row:
                continue
            rate = row[1] if len(row) > 1 else None
            if isinstance(rate, (int, float)) and str(row[0] or "").strip():
                sheet_products.append(row)
        self.assertEqual(len(sheet_products), len(items))
        for it, row in zip(items, sheet_products):
            printed = _marg_printed_number(row[10] if len(row) > 10 else None)
            self.assertEqual(float((it.get("extra") or {}).get("dump_qty")), printed)
        dump_val = extra.get("dump_validation") or {}
        self.assertFalse(dump_val.get("corrected_values"))
        self.assertEqual(float(dump_val.get("printed_total")), 0.0)
        self.assertEqual(
            float(dump_val.get("line_item_sum")),
            round(
                sum(float((it.get("extra") or {}).get("dump_qty") or 0) for it in items),
                2,
            ),
        )


class TestMargQtyValueDumpRateColumnSynthetic(unittest.TestCase):
    def test_synthetic_rate_column_maps_and_total_omits_rate(self):
        self.assertEqual(
            _find_marg_qty_value_dump_xls_header(RATE_QTY_VALUE_DUMP_ROWS), 4
        )
        self.assertIsNone(_find_marg_erp_xls_header(RATE_QTY_VALUE_DUMP_ROWS))
        parsed = _parse_marg_qty_value_dump_xls(
            RATE_QTY_VALUE_DUMP_ROWS, "rate_demo.xls", ".xls", "Sheet1"
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        extra = (parsed.get("totals") or {}).get("extra") or {}
        self.assertTrue(extra.get("rate_column"))
        names = [it["product_name"] for it in parsed["line_items"]]
        self.assertNotIn("DEMO CO", names)
        self.assertEqual(len(parsed["line_items"]), 2)
        by = {it["product_name"]: it for it in parsed["line_items"]}
        alpha = by["ALPHA TAB"]
        self.assertEqual(alpha["opening_qty"], 5.0)
        self.assertEqual(alpha["opening_value"], 50.0)
        self.assertEqual(alpha["sales_qty"], 2.0)
        self.assertEqual(alpha["sales_value"], 20.0)
        self.assertEqual(alpha["closing_qty"], 3.0)
        self.assertEqual(alpha["closing_value"], 30.0)
        self.assertEqual((alpha.get("extra") or {}).get("unit_rate"), 10.0)
        beta = by["BETA CAP"]
        self.assertEqual(beta["opening_qty"], 0.0)
        self.assertEqual(beta["opening_value"], 0.0)
        self.assertEqual(beta["receipts_qty"], 4.0)
        self.assertEqual((beta.get("extra") or {}).get("purchase_value"), 80.0)
        self.assertEqual(extra.get("opening_qty"), 5.0)
        self.assertEqual(extra.get("opening_value"), 50.0)
        self.assertEqual(parsed["totals"]["sales_value"], 20.0)
        self.assertEqual(parsed["totals"]["closing_value"], 110.0)
        self.assertEqual(extra.get("closing_qty"), 7.0)
        self.assertNotEqual(parsed["totals"]["closing_value"], extra.get("closing_qty"))


if __name__ == "__main__":
    unittest.main()
