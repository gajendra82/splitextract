"""Regression tests for Stock Statement (Datewise) paired qty+amount extraction."""

from __future__ import annotations

import io
import unittest

import tests.gemini_offline  # noqa: F401
from PIL import Image

from services.sales_statement_extractor import (
    _enrich_stock_statement_header_from_ocr,
    _extract_report_period_from_content,
    _ssa_dump_phone_photo_candidate,
    _text_looks_like_datewise_paired_stock_statement_chrome,
)
from services.stock_header_resolver import parse_number
from services.stock_reconciliation import apply_stock_reconciliation
from services.stock_vision_table import (
    _apply_issue_from_header_pass,
    _reconcile_grand_total_from_printed_subtotals,
    _repair_wrapped_sci_notation_zero,
    _stamp_vision_result,
)


def _portrait_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (600, 1200), "white").save(buf, format="JPEG")
    return buf.getvalue()


class DatewiseParseNumberTests(unittest.TestCase):
    def test_comma_decimal_long_fraction_and_sci_zero(self):
        self.assertEqual(parse_number("5505,75000", allow_internal_spaces=True), 5505.75)
        self.assertEqual(parse_number("0,7500", allow_internal_spaces=True), 0.75)
        self.assertEqual(
            parse_number("2.78532752417959E-12", allow_internal_spaces=True), 0.0
        )

    def test_indian_and_western_thousands_unchanged(self):
        self.assertEqual(parse_number("1,234"), 1234.0)
        self.assertEqual(parse_number("1,23,456"), 123456.0)
        self.assertEqual(parse_number("1,23456"), 123456.0)
        self.assertEqual(parse_number("57,259.38"), 57259.38)
        self.assertEqual(parse_number("99.595.10"), 99595.1)
        self.assertEqual(parse_number("49.950.46"), 49950.46)
        self.assertEqual(parse_number("1.664."), 1664.0)
        self.assertEqual(parse_number("2.597."), 2597.0)


class DatewiseRoutingGuardTests(unittest.TestCase):
    def test_claims_datewise_and_lifeline_blocks_ssa_phone(self):
        sample_ocr = (
            "BASANTI DRUGS (INDIA)\n"
            "Stock Statement (Datewise) From; 01-09-2026 To:30-09-2026\n"
            "Opening Parstiase Sales\n"
            "1 EVECARE 38 5505.75 84 12197.64 68 11138.40 54 7829.11\n"
            "Powered By: LIFELINE PROMPT Mob:8013008184\n"
        )
        self.assertTrue(_text_looks_like_datewise_paired_stock_statement_chrome(sample_ocr))
        self.assertFalse(_ssa_dump_phone_photo_candidate(_portrait_jpeg_bytes(), sample_ocr))

    def test_does_not_claim_opstk_or_op_stk_or_ssa_dump(self):
        self.assertFalse(
            _text_looks_like_datewise_paired_stock_statement_chrome(
                "STOCK STATEMENT OPSTK PURCH SALE VAL CLOSING"
            )
        )
        self.assertFalse(
            _text_looks_like_datewise_paired_stock_statement_chrome(
                "Op.Stk Rcpts LMS1 SL.Value"
            )
        )
        self.assertFalse(
            _text_looks_like_datewise_paired_stock_statement_chrome(
                "STOCK & SALES ANALYSIS OPENING RECEIPT ISSUE CLOSING"
            )
        )


class WrappedSciZeroAndSubtotalRepairTests(unittest.TestCase):
    def test_repairs_wrapped_sci_zero_only_when_qty_is_zero(self):
        cols = [
            {"col_index": 0, "canonical": "product_name"},
            {"col_index": 1, "canonical": "opening_qty"},
            {"col_index": 2, "canonical": "opening_value"},
        ]
        item = {
            "product_name": "SEPTILIN",
            "opening_qty": 0.0,
            "opening_value": 2.78532752,
            "extra": {
                "opening_value": 2.78532752,
                "field_source": {"opening_qty": "printed", "opening_value": "printed"},
                "physical_cells": {"0": "SEPTILIN", "1": "0", "2": "2.78532752"},
            },
        }
        self.assertTrue(_repair_wrapped_sci_notation_zero(item, cols))
        self.assertEqual(item["opening_value"], 0.0)
        self.assertEqual(item["extra"]["opening_value"], 0.0)

        nonzero = {
            "product_name": "EVECARE",
            "opening_qty": 2.0,
            "opening_value": 2.78532752,
            "extra": {
                "opening_value": 2.78532752,
                "field_source": {"opening_qty": "printed", "opening_value": "printed"},
                "physical_cells": {"0": "EVECARE", "1": "2", "2": "2.78532752"},
            },
        }
        self.assertFalse(_repair_wrapped_sci_notation_zero(nonzero, cols))
        self.assertEqual(nonzero["opening_value"], 2.78532752)

    def test_reconciles_single_grand_total_digit_slip_from_subtotals_and_lines(self):
        sub1 = {
            "product_name": "TOTAL",
            "opening_qty": 1067.0,
            "receipts_qty": 330.0,
            "sales_qty": 464.0,
            "closing_qty": 933.0,
            "sales_value": 96649.8,
            "closing_value": 144457.0,
            "extra": {"opening_value": 172882.2, "purchase_value": 57259.38},
            "is_total_row": True,
        }
        sub2 = {
            "product_name": "TOTAL",
            "opening_qty": 1186.0,
            "receipts_qty": 842.0,
            "sales_qty": 364.0,
            "closing_qty": 1664.0,
            "sales_value": 49950.46,
            "closing_value": 195749.0,
            "extra": {"opening_value": 140475.0, "purchase_value": 99595.1},
            "is_total_row": True,
        }
        grand = {
            "product_name": "TOTAL",
            "opening_qty": 2253.0,
            "receipts_qty": 1172.0,
            "sales_qty": 828.0,
            "closing_qty": 2597.0,
            "sales_value": 146600.0,
            "closing_value": 340286.0,
            "extra": {
                "opening_value": 313357.0,
                "purchase_value": 156854.0,
                "vision_raw_cells": [
                    "Total:",
                    None,
                    None,
                    "2253",
                    "313357",
                    "1172",
                    "156854",
                    "828",
                    "146600",
                    "2597",
                    "340286",
                ],
                "vision_column_headers": [
                    "Sr No.",
                    "Product Name",
                    "Pack",
                    "Qty",
                    "Amount",
                    "Qty",
                    "Amount",
                    "Qty",
                    "Amt",
                    "Qty",
                    "Amt",
                ],
                "physical_cells": {"0": "Total:", "10": "340286"},
            },
            "is_total_row": True,
        }
        lines = [
            {
                "product_name": "A",
                "opening_qty": 1067.0,
                "opening_value": 172882.2,
                "receipts_qty": 330.0,
                "sales_qty": 464.0,
                "sales_value": 96649.8,
                "closing_qty": 933.0,
                "closing_value": 144457.05,
                "extra": {"opening_value": 172882.2, "purchase_value": 57259.38},
            },
            {
                "product_name": "B",
                "opening_qty": 1186.0,
                "opening_value": 140475.0,
                "receipts_qty": 842.0,
                "sales_qty": 364.0,
                "sales_value": 49950.46,
                "closing_qty": 1664.0,
                "closing_value": 195749.05,
                "extra": {"opening_value": 140475.0, "purchase_value": 99595.1},
            },
        ]
        stamped = _stamp_vision_result(
            filename="wa.jpeg",
            ext="jpeg",
            line_items=lines,
            column_map=[],
            classified={"row_status_counts": {"VALID": 2}, "valid_ratio": 1.0},
            errors=[],
            gemini_calls=1,
            gemini_budget=2,
            totals_rows=[sub1, sub2, grand],
        )
        self.assertEqual(stamped["totals"]["closing_value"], 340206.0)
        self.assertEqual(
            stamped["totals"]["extra"].get("grand_total_subtotal_repaired"),
            ["closing_value"],
        )
        self.assertTrue(stamped["totals"]["extra"]["printed_total_validation"]["ok"])
        self.assertNotIn("vision_footer_mismatch", stamped["totals"]["extra"])


class DatewiseHeaderAndReconcileTests(unittest.TestCase):
    def test_period_colon_and_datewise_header_enrichment(self):
        stamped = _stamp_vision_result(
            filename="wa.jpeg",
            ext="jpeg",
            line_items=[
                {
                    "product_name": "EVECARE",
                    "opening_qty": 38.0,
                    "receipts_qty": 84.0,
                    "sales_qty": 68.0,
                    "closing_qty": 54.0,
                    "sales_value": 11138.4,
                    "closing_value": 7829.11,
                    "opening_value": 5505.75,
                    "extra": {"opening_value": 5505.75, "purchase_value": 12197.64},
                }
            ],
            column_map=[],
            classified={"row_status_counts": {"VALID": 1}, "valid_ratio": 1.0},
            errors=[],
            gemini_calls=1,
            gemini_budget=2,
            stockist_name="BASANTI DRUGS (INDIA)",
            company_name="The Himalay A Drug Company {za",
            statement_period="01-09-2026 To:30-09-2026",
        )
        self.assertEqual(stamped["period_from"], "2026-09-01")
        self.assertEqual(stamped["period_to"], "2026-09-30")
        self.assertEqual(stamped["company_name"], "The Himalay A Drug Company")

        _enrich_stock_statement_header_from_ocr(
            stamped,
            "Stock Statement (Datewise) From; 01-09-2026 To:30-09-2026\nThe Himalay A Drug Company {za",
        )
        self.assertEqual(stamped["report_title"], "Stock Statement (Datewise)")
        pf, pt, _ = _extract_report_period_from_content(
            "Stock Statement (Datewise) From; 01-09-2026 To:30-09-2026"
        )
        self.assertEqual((pf, pt), ("2026-09-01", "2026-09-30"))

    def test_reconcile_clears_stale_footer_qty_mismatch(self):
        extra = {
            "extraction_method": "vision_table",
            "opening_value": 1000.0,
            "purchase_value": 500.0,
            "receipts_value": 500.0,
            "sales_value": 300.0,
            "closing_value": 1200.0,
            "has_printed_sales_value": True,
            "vision_footer_mismatch": True,
            "footer_line_qty_mismatch_fields": ["sales_qty"],
            "printed_total_validation": {"compared": True, "ok": True},
            "source_reconciliation": {
                "is_valid": False,
                "qty_unexplained_fields": ["sales_qty"],
            },
        }
        result = {
            "line_items": [
                {
                    "product_name": "EVECARE",
                    "opening_qty": 10.0,
                    "receipts_qty": 5.0,
                    "sales_qty": 3.0,
                    "closing_qty": 12.0,
                    "sales_value": 300.0,
                    "closing_value": 1200.0,
                    "opening_value": 1000.0,
                    "extra": {
                        "opening_value": 1000.0,
                        "purchase_value": 500.0,
                        "field_source": {
                            "opening_qty": "printed",
                            "purchase_qty": "printed",
                            "sales_qty": "printed",
                            "closing_qty": "printed",
                        },
                    },
                }
            ],
            "totals": {
                "opening_qty": 10.0,
                "receipts_qty": 5.0,
                "sales_qty": 3.0,
                "closing_qty": 12.0,
                "opening_value": 1000.0,
                "receipts_value": 500.0,
                "purchase_value": 500.0,
                "sales_value": 300.0,
                "closing_value": 1200.0,
                "extra": extra,
            },
        }
        out = apply_stock_reconciliation(result, recovery_attempt=1)
        out_extra = out["totals"]["extra"]
        self.assertTrue(out_extra["source_reconciliation"]["is_valid"])
        self.assertNotIn("vision_footer_mismatch", out_extra)
        self.assertNotIn("footer_line_qty_mismatch_fields", out_extra)

    def test_issue_gap_synth_skipped_pre_recovery_and_on_ptr_markup(self):
        cols = [
            {"col_index": 0, "canonical": "product_name"},
            {"col_index": 1, "canonical": "opening_qty"},
            {"col_index": 2, "canonical": "opening_value"},
            {"col_index": 3, "canonical": "sales_qty"},
            {"col_index": 4, "canonical": "sales_value"},
            {"col_index": 5, "canonical": "closing_qty"},
            {"col_index": 6, "canonical": "closing_value"},
        ]

        def _make_items():
            return [
                {
                    "product_name": "EVECARE",
                    "opening_qty": 38.0,
                    "opening_value": 5505.75,
                    "sales_qty": 68.0,
                    "sales_value": 11138.4,
                    "closing_qty": 54.0,
                    "closing_value": 7829.11,
                    "extra": {"opening_value": 5505.75},
                },
                {
                    "product_name": "BONISON",
                    "opening_qty": 8.0,
                    "opening_value": 810.48,
                    "sales_qty": 8.0,
                    "sales_value": 914.24,
                    "closing_qty": 56.0,
                    "closing_value": 5673.36,
                    "extra": {"opening_value": 810.48},
                },
                {
                    "product_name": "EVECARE FORTE TAB",
                    "opening_qty": 88.0,
                    "opening_value": 5692.04,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "sales_value": 0.0,
                    "closing_qty": 85.0,
                    "closing_value": 5497.52,
                    "extra": {
                        "opening_value": 5692.04,
                        "purchase_value": 0.0,
                        "field_source": {
                            "opening_qty": "printed",
                            "opening_value": "printed",
                            "purchase_qty": "printed",
                            "purchase_value": "printed",
                            "sales_qty": "printed",
                            "sales_value": "printed",
                            "closing_qty": "printed",
                            "closing_value": "printed",
                        },
                        "physical_cells": {
                            "0": "EVECARE FORTE TAB",
                            "1": "88",
                            "2": "5692.04",
                            "3": "0",
                            "4": "0.00",
                            "5": "85",
                            "6": "5497.52",
                        },
                    },
                },
            ]

        items_pre = _make_items()
        _apply_issue_from_header_pass(items_pre, cols, allow_value_gap_synth=False)
        self.assertEqual(items_pre[2]["sales_qty"], 0.0)
        self.assertEqual(items_pre[2]["sales_value"], 0.0)

        items_post = _make_items()
        _apply_issue_from_header_pass(items_post, cols, allow_value_gap_synth=True)
        self.assertEqual(items_post[2]["sales_qty"], 0.0)
        self.assertEqual(items_post[2]["sales_value"], 0.0)


if __name__ == "__main__":
    unittest.main()
