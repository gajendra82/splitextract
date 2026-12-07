"""STOCK REPORT Op.Qnt/Op.Value: preserve printed footers and company totals.

Source PDF values are authoritative. Line-sum arithmetic is diagnostic only and
must never overwrite printed company subtotals or the Value->/Qnt-> footer.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from services.stock_header_resolver import assign_cells, resolve_columns
from services.stock_native_resolver import (
    _is_section_banner_item,
    _parse_company_section_summaries,
    _parse_stock_report_arrow_footer,
    fields_to_line_item,
    parse_pdf_free_column_statement,
)
from services.stock_reconciliation import (
    apply_printed_financial_validation,
    apply_stock_reconciliation,
    _validate_printed_company_totals,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "stock_report_ankit_himalaya_sep2026.pdf"
DOWNLOADS = Path(r"C:\Users\amnsa\Downloads\Stock_Report (23).PDF")

FOOTER_BLOB = """
4 COMPANY 134 Prod.
Value-> OB :807933.07 Purchase : 242200.59 Sale : 459368.25 Closing : 590765.43
Qnt-> OB 5535.000 Pur 1842.000 Sale 3229.000 Closing 4148.000
"""

COMPANY_BLOB = """
HIMALAYA OTX
AACTARIL SOAP 75G 1 1.00
COMPANY Total : 410 45651.72 78 7995.03 173 19912.70 315 33734.05
HIMALAYA ZA
LIV.52 DROPS 100ML -9 -9
COMPANY Total : 2158 336039.32 1046 141618.87 1165 171692.82 2039 305965.36
HIMALAYA ZL
LIV.52 SYP 200ML 1 1.00
COMPANY Total : 2967 426242.06 718 92586.69 1891 267762.73 1794 251066.04
HIMALAYA ZV
GENTLE BABY WIPES 72S 1
"""


def _pdf_bytes() -> bytes:
    path = FIXTURE if FIXTURE.is_file() else DOWNLOADS
    if not path.is_file():
        raise unittest.SkipTest("Stock_Report Ankit Himalaya PDF not available")
    return path.read_bytes()


class ArrowFooterAndCompanyTotalUnitTests(unittest.TestCase):
    def test_arrow_footer_preserves_printed_decimals(self):
        found = _parse_stock_report_arrow_footer(FOOTER_BLOB)
        self.assertEqual(found["opening_value"], 807933.07)
        self.assertEqual(found["purchase_value"], 242200.59)
        self.assertEqual(found["sales_value"], 459368.25)
        self.assertEqual(found["closing_value"], 590765.43)
        self.assertEqual(found["opening_qty"], 5535.0)
        self.assertEqual(found["receipts_qty"], 1842.0)
        self.assertEqual(found["sales_qty"], 3229.0)
        self.assertEqual(found["closing_qty"], 4148.0)
        self.assertEqual(found["product_count"], 134.0)
        self.assertEqual(found["company_count"], 4.0)

    def test_himalaya_zl_company_sales_value_exact(self):
        summaries = _parse_company_section_summaries(COMPANY_BLOB)
        by = {s["company_name"]: s for s in summaries}
        self.assertIn("HIMALAYA ZL", by)
        self.assertEqual(by["HIMALAYA ZL"]["sales_value"], 267762.73)
        self.assertEqual(by["HIMALAYA ZL"]["opening_qty"], 2967.0)
        self.assertEqual(by["HIMALAYA OTX"]["sales_value"], 19912.70)

    def test_blank_product_not_section_banner_when_packing_present(self):
        self.assertFalse(
            _is_section_banner_item(
                {"product_name": "KOFLET EX LINCTUS", "packing": "100ml"}
            )
        )
        self.assertFalse(
            _is_section_banner_item({"product_name": "ASHVAGANDHA 120TAB"})
        )
        self.assertFalse(
            _is_section_banner_item({"product_name": "GENTLE BABY WIPES"})
        )
        self.assertTrue(
            _is_section_banner_item({"product_name": "4 COMPANY 134 Prod."})
        )

    def test_negative_stock_not_section_banner(self):
        self.assertFalse(
            _is_section_banner_item(
                {
                    "product_name": "LIV.52 DROPS",
                    "packing": "100ML",
                    "opening_qty": -9.0,
                    "closing_qty": -9.0,
                }
            )
        )


class PurValueVsSlValueColumnMappingTests(unittest.TestCase):
    """Op/Pur/Sl/Cl qty+value bands — never left-shift Sl into Pur on blanks."""

    def _columns(self):
        headers = [
            "Particular",
            "Packing",
            "Op.Qnt.",
            "Op.Value",
            "Pur.Qnt.",
            "Pur.Value",
            "Sl.Qnt.",
            "Sl.Value",
            "Cl.Qnt.",
            "Cl.Value",
        ]
        # Approximate Ankit STOCK REPORT x-centres (page width ~595).
        x_centers = [
            0.08, 0.22, 0.32, 0.40, 0.48, 0.56, 0.64, 0.72, 0.80, 0.88
        ]
        cells = [
            {
                "text": h,
                "col_index": i,
                "x_center": x_centers[i],
                "subheader_text": None,
            }
            for i, h in enumerate(headers)
        ]
        resolved = resolve_columns(cells)["columns"]
        # Preserve geometry for band assign.
        by_text = {c["header_text"]: c for c in resolved}
        for i, h in enumerate(headers):
            by_text[h]["x_center"] = x_centers[i]
        return resolved

    def test_headers_map_pur_value_and_sl_value_distinct(self):
        cols = self._columns()
        by = {c["header_text"]: c["canonical"] for c in cols}
        self.assertEqual(by["Pur.Value"], "purchase_value")
        self.assertEqual(by["Sl.Value"], "sales_value")
        self.assertEqual(by["Pur.Qnt."], "purchase_qty")
        self.assertEqual(by["Sl.Qnt."], "sales_qty")
        self.assertNotEqual(by["Pur.Value"], by["Sl.Value"])

    def test_sparse_op_sl_cl_does_not_fill_purchase(self):
        """ASHVAGANDHA-style row: blanks under Pur must stay null."""
        cols = self._columns()
        # Tokens only under Op / Sl / Cl (Pur columns empty).
        tokens = [
            {"text": "ASHVAGANDHA TAB", "x": 0.08},
            {"text": "1X10", "x": 0.22},
            {"text": "53", "x": 0.32},
            {"text": "9355.03", "x": 0.40},
            {"text": "19", "x": 0.64},
            {"text": "3353.69", "x": 0.72},
            {"text": "34", "x": 0.80},
            {"text": "6001.34", "x": 0.88},
        ]
        assigned = assign_cells(tokens, cols)
        item = fields_to_line_item(assigned.get("fields") or {})
        self.assertEqual(item.get("opening_qty"), 53.0)
        self.assertEqual(item.get("opening_value"), 9355.03)
        self.assertIsNone(item.get("receipts_qty"))
        self.assertTrue(
            item.get("receipts_value") in (None, "")
            or item.get("purchase_value") in (None, "")
        )
        self.assertEqual(item.get("sales_qty"), 19.0)
        self.assertEqual(item.get("sales_value"), 3353.69)
        self.assertEqual(item.get("closing_qty"), 34.0)
        self.assertEqual(item.get("closing_value"), 6001.34)
        # Must not park Sl.Value under Pur.Value.
        self.assertNotEqual(item.get("receipts_value"), 3353.69)
        self.assertNotEqual(item.get("purchase_value"), 3353.69)

    def test_full_eight_column_row_keeps_pur_and_sl_apart(self):
        cols = self._columns()
        tokens = [
            {"text": "PILEX TABS", "x": 0.08},
            {"text": "1X60", "x": 0.22},
            {"text": "27", "x": 0.32},
            {"text": "4136.63", "x": 0.40},
            {"text": "200", "x": 0.48},
            {"text": "32101.18", "x": 0.56},
            {"text": "62", "x": 0.64},
            {"text": "9771.92", "x": 0.72},
            {"text": "165", "x": 0.80},
            {"text": "26465.90", "x": 0.88},
        ]
        assigned = assign_cells(tokens, cols)
        item = fields_to_line_item(assigned.get("fields") or {})
        self.assertEqual(item.get("receipts_qty"), 200.0)
        self.assertEqual(item.get("purchase_value"), 32101.18)
        self.assertEqual(item.get("sales_qty"), 62.0)
        self.assertEqual(item.get("sales_value"), 9771.92)

    def test_company_validation_fails_when_summaries_missing(self):
        result = {
            "line_items": [{"product_name": "A", "company_name": "X"}],
            "totals": {
                "extra": {"printed_company_count": 4, "company_summaries": []}
            },
        }
        val = _validate_printed_company_totals(result)
        self.assertFalse(val["is_valid"])
        self.assertTrue(val.get("missing_company_summaries"))


class SourceVsArithmeticValidationTests(unittest.TestCase):
    def test_negative_stock_explains_footer_qty_gap(self):
        """Footer OB excludes −9; gap is explained, printed totals stay intact."""
        result = {
            "line_items": [
                {
                    "product_name": "POS",
                    "opening_qty": 10.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 10.0,
                    "opening_value": 100.00,
                    "sales_value": 0.0,
                    "closing_value": 100.00,
                    "extra": {"receipts_value": 0.0},
                },
                {
                    "product_name": "NEG",
                    "opening_qty": -9.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": -9.0,
                    "opening_value": None,
                    "sales_value": None,
                    "closing_value": None,
                    "extra": {},
                },
            ],
            "totals": {
                "opening_qty": 10.0,  # printed footer excludes −9
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "closing_qty": 10.0,
                "sales_value": 0.0,
                "closing_value": 100.00,
                "extra": {
                    "extraction_method": "pdf_words_free_columns",
                    "total_row_source": "printed_footer",
                    "printed_values_authoritative": True,
                    "printed_total_row": {
                        "opening_qty": 10.0,
                        "closing_qty": 10.0,
                        "opening_value": 100.00,
                        "closing_value": 100.00,
                        "sales_value": 0.0,
                        "purchase_value": 0.0,
                    },
                    "opening_value": 100.00,
                    "purchase_value": 0.0,
                },
            },
        }
        out = apply_stock_reconciliation(result)
        extra = out["totals"]["extra"]
        arith = extra.get("arithmetic_validation") or {}
        src = extra.get("source_reconciliation") or {}
        self.assertTrue(arith.get("is_valid"))
        self.assertIn("opening_qty", src.get("qty_mismatch_fields") or [])
        self.assertIn("opening_qty", src.get("qty_explained_fields") or [])
        self.assertEqual(src.get("qty_unexplained_fields") or [], [])
        self.assertTrue(src.get("is_valid"))
        # Printed totals must remain (not replaced by line sum 1.0).
        self.assertEqual(out["totals"].get("opening_qty"), 10.0)
        self.assertEqual(out["totals"].get("closing_qty"), 10.0)

    def test_unexplained_qty_gap_fails_source_recon(self):
        result = {
            "line_items": [
                {
                    "product_name": "A",
                    "opening_qty": 5.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 5.0,
                    "opening_value": 50.0,
                    "sales_value": 0.0,
                    "closing_value": 50.0,
                    "extra": {"receipts_value": 0.0},
                }
            ],
            "totals": {
                "opening_qty": 20.0,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "closing_qty": 20.0,
                "sales_value": 0.0,
                "closing_value": 50.0,
                "extra": {
                    "extraction_method": "pdf_words_free_columns",
                    "printed_values_authoritative": True,
                    "printed_total_row": {
                        "opening_qty": 20.0,
                        "closing_qty": 20.0,
                        "opening_value": 50.0,
                        "purchase_value": 0.0,
                        "sales_value": 0.0,
                        "closing_value": 50.0,
                    },
                    "opening_value": 50.0,
                    "purchase_value": 0.0,
                },
            },
        }
        out = apply_stock_reconciliation(result)
        src = out["totals"]["extra"].get("source_reconciliation") or {}
        self.assertIn("opening_qty", src.get("qty_unexplained_fields") or [])
        self.assertFalse(src.get("is_valid"))

    def test_monetary_precision_mismatch_reported(self):
        result = {
            "line_items": [
                {
                    "product_name": "A",
                    "opening_qty": 1.0,
                    "opening_value": 807933.10,
                    "sales_value": 0.0,
                    "closing_value": 590765.45,
                    "extra": {"receipts_value": 0.0},
                }
            ],
            "totals": {
                "sales_value": 0.0,
                "closing_value": 590765.43,
                "extra": {
                    "printed_total_row": {
                        "opening_value": 807933.07,
                        "purchase_value": 0.0,
                        "sales_value": 0.0,
                        "closing_value": 590765.43,
                    },
                    "opening_value": 807933.07,
                    "purchase_value": 0.0,
                    "printed_values_authoritative": True,
                    "footer_financial_complete": True,
                },
            },
        }
        out = apply_printed_financial_validation(result)
        fin = out["totals"]["extra"]["financial_validation"]
        fields = {m["field"] for m in fin["mismatches"]}
        self.assertIn("opening_value", fields)
        self.assertIn("closing_value", fields)
        # Printed footer recovered completely — line-sum drift is diagnostic.
        self.assertTrue(fin["is_valid"])
        self.assertTrue(out["totals"]["extra"]["source_reconciliation"]["is_valid"])


@unittest.skipUnless(
    FIXTURE.is_file() or DOWNLOADS.is_file(),
    "Stock_Report Ankit Himalaya PDF fixture missing",
)
class AnkitStockReportIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = parse_pdf_free_column_statement(_pdf_bytes(), "Stock_Report.pdf")
        assert cls.result is not None
        cls.result = apply_stock_reconciliation(cls.result)
        cls.items = cls.result.get("line_items") or []
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}

    def test_product_count_near_printed_footer(self):
        printed = self.extra.get("printed_product_count")
        self.assertEqual(printed, 134)
        # Allow at most the brand banner / footer chrome gap of 0.
        self.assertGreaterEqual(len(self.items), 133)
        self.assertLessEqual(len(self.items), 134)

    def test_printed_footer_totals_exact(self):
        tot = self.result["totals"]
        self.assertEqual(tot.get("opening_qty"), 5535.0)
        self.assertEqual(tot.get("opening_value"), 807933.07)
        self.assertEqual(self.extra.get("purchase_value"), 242200.59)
        self.assertEqual(tot.get("sales_qty"), 3229.0)
        self.assertEqual(tot.get("sales_value"), 459368.25)
        self.assertEqual(tot.get("closing_qty"), 4148.0)
        self.assertEqual(tot.get("closing_value"), 590765.43)

    def test_himalaya_zl_sales_value_preserved(self):
        summaries = self.extra.get("company_summaries") or []
        zl = next(
            (s for s in summaries if (s.get("company_name") or "").endswith("ZL")),
            None,
        )
        self.assertIsNotNone(zl)
        assert zl is not None
        self.assertEqual(zl["sales_value"], 267762.73)

    def test_company_section_boundaries(self):
        summaries = self.extra.get("company_summaries") or []
        names = [s.get("company_name") for s in summaries]
        # ZV has products but no printed COMPANY Total row on this sheet.
        self.assertEqual(
            names, ["HIMALAYA OTX", "HIMALAYA ZA", "HIMALAYA ZL"]
        )
        cos = {
            str(i.get("company_name") or "")
            for i in self.items
            if i.get("company_name")
        }
        self.assertTrue(
            {"HIMALAYA OTX", "HIMALAYA ZA", "HIMALAYA ZL", "HIMALAYA ZV"} <= cos
        )

    def test_negative_stock_row_preserved(self):
        neg = [
            i
            for i in self.items
            if float(i.get("opening_qty") or 0) < 0
            or float(i.get("closing_qty") or 0) < 0
        ]
        self.assertTrue(neg)
        row = next(
            i
            for i in neg
            if "LIV" in str(i.get("product_name") or "").upper()
            and "DROP" in str(i.get("product_name") or "").upper()
        )
        self.assertEqual(row.get("opening_qty"), -9.0)
        self.assertEqual(row.get("closing_qty"), -9.0)

    def test_blank_product_rows_kept(self):
        names = {str(i.get("product_name") or "").upper() for i in self.items}
        self.assertTrue(any("KOFLET EX LINCTUS" in n for n in names))
        self.assertTrue(any(n.startswith("Q-DEE") for n in names))
        zeros = [
            i
            for i in self.items
            if all(
                i.get(k) in (None, "", 0, 0.0)
                for k in (
                    "opening_qty",
                    "receipts_qty",
                    "sales_qty",
                    "closing_qty",
                )
            )
        ]
        self.assertGreaterEqual(len(zeros), 30)

    def test_opening_closing_qty_gap_explained_by_negative_stock(self):
        src = self.extra.get("source_reconciliation") or {}
        fields = src.get("qty_mismatch_fields") or self.extra.get(
            "footer_line_qty_mismatch_fields"
        )
        self.assertIn("opening_qty", fields or [])
        self.assertIn("closing_qty", fields or [])
        explained = src.get("qty_explained_fields") or self.extra.get(
            "footer_line_qty_explained_by_negative_stock"
        )
        self.assertIn("opening_qty", explained or [])
        self.assertIn("closing_qty", explained or [])
        self.assertEqual(src.get("qty_unexplained_fields") or [], [])
        self.assertTrue(src.get("is_valid"))

    def test_arithmetic_and_source_both_valid_when_gap_explained(self):
        arith = self.extra.get("arithmetic_validation") or {}
        src = self.extra.get("source_reconciliation") or {}
        self.assertTrue(arith.get("is_valid"))
        self.assertTrue(src.get("is_valid"))
        self.assertFalse(arith.get("overwrites_printed_values"))

    def test_blank_rows_are_valid_not_missing_value(self):
        blank = [
            i
            for i in self.items
            if all(
                i.get(k) in (None, "")
                for k in (
                    "opening_qty",
                    "receipts_qty",
                    "sales_qty",
                    "closing_qty",
                )
            )
        ]
        self.assertGreaterEqual(len(blank), 30)
        missing = [
            i.get("product_name")
            for i in blank
            if (i.get("extra") or {}).get("row_status") == "MISSING_VALUE"
        ]
        self.assertEqual(missing, [])
        for i in blank[:5]:
            fs = (i.get("extra") or {}).get("field_source") or {}
            self.assertTrue(
                any(fs.get(k) == "missing" for k in ("opening_qty", "sales_qty"))
                or (i.get("extra") or {}).get("row_status_reason")
                == "blank_printed_stock"
            )

    def test_footer_opening_and_purchase_value_exposed(self):
        tot = self.result["totals"]
        self.assertEqual(tot.get("opening_value"), 807933.07)
        self.assertEqual(tot.get("purchase_value"), 242200.59)
        self.assertEqual(self.extra.get("purchase_value"), 242200.59)
        self.assertTrue(self.extra.get("footer_financial_complete"))

    def test_otx_za_zl_company_subtotals_present(self):
        by = {
            s.get("company_name"): s
            for s in (self.extra.get("company_summaries") or [])
        }
        self.assertEqual(by["HIMALAYA OTX"]["sales_value"], 19912.70)
        self.assertEqual(by["HIMALAYA ZA"]["sales_value"], 171692.82)
        self.assertEqual(by["HIMALAYA ZL"]["sales_value"], 267762.73)
        co_val = self.extra.get("company_total_validation") or {}
        self.assertTrue(co_val.get("is_valid"))
        self.assertEqual(co_val.get("unassigned_product_count"), 0)

    def test_purchase_and_sales_qty_match_footer(self):
        line_pur = sum(float(i.get("receipts_qty") or 0) for i in self.items)
        line_sale = sum(float(i.get("sales_qty") or 0) for i in self.items)
        self.assertEqual(line_pur, 1842.0)
        self.assertEqual(line_sale, 3229.0)
        self.assertEqual(self.result["totals"].get("receipts_qty"), 1842.0)
        self.assertEqual(self.result["totals"].get("sales_qty"), 3229.0)

    def test_sparse_rows_keep_purchase_null(self):
        by = {str(i.get("product_name") or ""): i for i in self.items}
        row = by.get("ASHVAGANDHA TAB")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertIsNone(row.get("receipts_qty"))
        self.assertTrue(row.get("receipts_value") in (None, ""))
        self.assertEqual(row.get("sales_qty"), 19.0)
        self.assertEqual(row.get("sales_value"), 3353.69)

    def test_every_product_has_company_name(self):
        missing = [
            i.get("product_name")
            for i in self.items
            if not str(i.get("company_name") or "").strip()
        ]
        self.assertEqual(missing, [])

    def test_company_pur_and_sl_money_match_printed_subtotals(self):
        co_val = self.extra.get("company_total_validation") or {}
        self.assertTrue(co_val.get("is_valid"))
        # Line Pur/Sl money must match printed COMPANY Total (no column swap).
        for cs in self.extra.get("company_summaries") or []:
            co = cs["company_name"]
            rows = [i for i in self.items if i.get("company_name") == co]
            pur = round(
                sum(
                    float(
                        i.get("purchase_value")
                        if i.get("purchase_value") not in (None, "")
                        else (i.get("receipts_value") or 0)
                    )
                    for i in rows
                ),
                2,
            )
            sale = round(sum(float(i.get("sales_value") or 0) for i in rows), 2)
            self.assertEqual(pur, cs["purchase_value"], msg=co)
            self.assertEqual(sale, cs["sales_value"], msg=co)


if __name__ == "__main__":
    unittest.main()
