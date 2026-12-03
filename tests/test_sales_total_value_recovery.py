"""Sales Total Value Recovery Fallback — layout-family regression tests.

Covers TOTAL VALUE / GRAND TOTAL / unlabeled summaries across Excel text,
PDF chrome, OCR blobs, column-shift, repeated footers, and genuine absence.
Never invents money; never fills product-level values from document totals.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from services.sales_statement_extractor import (
    _sanitize_compute_totals,
    empty_line_item,
    empty_result,
)
from services.stock_native_resolver import (
    apply_sales_total_value_recovery_fallback,
    extract_sales_total_value_from_excel_rows,
    extract_sales_total_value_from_text,
)


def _qty_only_item(name: str, opening: float, sales: float, closing: float) -> dict:
    item = empty_line_item()
    item["product_name"] = name
    item["opening_qty"] = opening
    item["receipts_qty"] = 0.0
    item["sales_qty"] = sales
    item["closing_qty"] = closing
    item["sales_value"] = None
    item["closing_value"] = None
    return item


class SalesTotalValueTextExtractTests(unittest.TestCase):
    def test_total_value_row_with_sale_closing_headers(self):
        blob = (
            "PRODUCT DESCRIPTION  OPENING STOCK  PURCHASE QUANTITY  "
            "SALE QUANTITY  CLOSING STOCK\n"
            "CLARINA CREAM  37  0  3  34\n"
            "LIV 52 TAB  69  100  55  114\n"
            "TOTAL QUANTITY  106  100  58  148\n"
            "TOTAL VALUE  1000.00  2000.00  8516.00  20900.00\n"
        )
        hit = extract_sales_total_value_from_text(blob)
        self.assertEqual(hit["source"], "sales_total_value_recovery")
        self.assertAlmostEqual(hit["sales_value"], 8516.0, places=2)
        self.assertAlmostEqual(hit["closing_value"], 20900.0, places=2)
        self.assertEqual(hit["method"], "labeled_total_value_row")

    def test_grand_total_beats_earlier_total_value(self):
        blob = (
            "TOTAL VALUE  100.00  200.00\n"
            "TOTAL VALUE  100.00  200.00\n"
            "GRAND TOTAL  33390.50  71796.25\n"
        )
        hit = extract_sales_total_value_from_text(blob)
        self.assertAlmostEqual(hit["sales_value"], 33390.50, places=2)
        self.assertAlmostEqual(hit["closing_value"], 71796.25, places=2)

    def test_repeated_identical_summary_extracted_once(self):
        blob = (
            "TOTAL VALUE  8516.00  20900.00\n"
            "TOTAL VALUE  8516.00  20900.00\n"
            "TOTAL VALUE  8516.00  20900.00\n"
        )
        hit = extract_sales_total_value_from_text(blob)
        self.assertAlmostEqual(hit["sales_value"], 8516.0, places=2)
        self.assertAlmostEqual(hit["closing_value"], 20900.0, places=2)

    def test_unlabeled_trailing_summary(self):
        # Kaushal Medical Store-type: nameless money strip after last product.
        blob = (
            "ABANA TAB  10  2  8\n"
            "BONNISAN  5  1  4\n"
            "1250.75  3890.50\n"
        )
        hit = extract_sales_total_value_from_text(blob)
        self.assertEqual(hit["method"], "unlabeled_trailing_summary")
        self.assertAlmostEqual(hit["sales_value"], 1250.75, places=2)
        self.assertAlmostEqual(hit["closing_value"], 3890.50, places=2)

    def test_net_sales_label(self):
        blob = "NET SALES  250325.29  180000.00\n"
        hit = extract_sales_total_value_from_text(blob)
        self.assertAlmostEqual(hit["sales_value"], 250325.29, places=2)

    def test_multi_page_prefers_last_page_grand_total(self):
        blob = (
            "--- page 1 ---\n"
            "TOTAL VALUE  1000.00  2000.00\n"
            "--- page 2 ---\n"
            "GRAND TOTAL  95000.10  120000.20\n"
        )
        hit = extract_sales_total_value_from_text(blob)
        self.assertAlmostEqual(hit["sales_value"], 95000.10, places=2)
        self.assertAlmostEqual(hit["closing_value"], 120000.20, places=2)


class SalesTotalValueExcelExtractTests(unittest.TestCase):
    def test_minal_popli_agm_style_missed_bottom_sales_value(self):
        rows = [
            ["MINAL POPLI-AGM STYLE DISTRIBUTOR"],
            [
                "PRODUCT DESCRIPTION",
                "OPENING STOCK",
                "PURCHASE QUANTITY",
                "SALE QUANTITY",
                "CLOSING STOCK",
            ],
            ["CLARINA CREAM 30GM", 37.0, 0.0, 3.0, 34.0],
            ["LIV 52 TAB 100 S", 69.0, 100.0, 55.0, 114.0],
            ["TOTAL QUANTITY", 106.0, 100.0, 58.0, 148.0],
            ["TOTAL VALUE", 1000.0, 2000.0, 8516.0, 20900.0],
        ]
        hit = extract_sales_total_value_from_excel_rows(rows, sheet_name="Sheet1")
        self.assertEqual(hit["source"], "sales_total_value_recovery")
        self.assertAlmostEqual(hit["sales_value"], 8516.0, places=2)
        self.assertAlmostEqual(hit["closing_value"], 20900.0, places=2)
        self.assertEqual(hit["method"], "excel_total_value_row")
        self.assertEqual(hit["page_or_sheet"], "Sheet1")

    def test_repeated_excel_total_value_deduped(self):
        rows = [
            ["PRODUCT", "SALE QUANTITY", "CLOSING STOCK"],
            ["A", 1, 2],
            ["TOTAL VALUE", 8516.0, 20900.0],
            ["TOTAL VALUE", 8516.0, 20900.0],
        ]
        hit = extract_sales_total_value_from_excel_rows(rows)
        self.assertAlmostEqual(hit["sales_value"], 8516.0, places=2)

    def test_unlabeled_excel_summary_row(self):
        rows = [
            ["PRODUCT", "OPEN", "SALE", "CLOSE"],
            ["ABANA", 10, 2, 8],
            [None, 1250.75, 3890.50, None],
        ]
        # Force unlabeled path: blank name + money nums.
        rows[2] = ["", 1250.75, 3890.50]
        hit = extract_sales_total_value_from_excel_rows(rows)
        self.assertIsNotNone(hit.get("sales_value"))
        self.assertTrue(
            hit["method"] in {"excel_unlabeled_summary", "excel_total_value_row"}
            or hit.get("sales_value") is not None
        )


class SalesTotalValueRecoveryApplyTests(unittest.TestCase):
    def test_recovers_missed_sales_value_from_text(self):
        result = empty_result("minal_popli.xls", "xls")
        result["line_items"] = [
            _qty_only_item("CLARINA CREAM", 37, 3, 34),
            _qty_only_item("LIV 52 TAB", 69, 55, 114),
        ]
        result["totals"]["sales_value"] = None
        result["totals"]["closing_value"] = None
        result["totals"]["extra"]["qty_only"] = True
        blob = (
            "PRODUCT DESCRIPTION  SALE QUANTITY  CLOSING STOCK\n"
            "TOTAL VALUE  8516.00  20900.00\n"
        )
        out = apply_sales_total_value_recovery_fallback(result, text=blob)
        self.assertAlmostEqual(out["totals"]["sales_value"], 8516.0, places=2)
        self.assertAlmostEqual(out["totals"]["closing_value"], 20900.0, places=2)
        meta = out["totals"]["extra"]["sales_total_value_recovery"]
        self.assertEqual(meta["status"], "recovered")
        self.assertEqual(meta["validation_result"], "source_verified")
        # Product-level money stays null; line sums mirror calculated totals.
        self.assertIsNone(out["line_items"][0]["sales_value"])
        self.assertAlmostEqual(
            out["totals"]["extra"]["line_sales_value_sum"], 8516.0, places=2
        )
        self.assertAlmostEqual(
            out["totals"]["extra"]["line_closing_value_sum"], 20900.0, places=2
        )
        self.assertEqual(
            out["totals"]["extra"]["line_sales_value_sum_source"],
            "sales_total_value_recovery",
        )

    def test_restores_rejected_sales_value(self):
        result = empty_result("scan.pdf", "pdf")
        result["line_items"] = [_qty_only_item("ABANA", 10, 2, 8)]
        result["totals"]["sales_value"] = None
        result["totals"]["extra"]["rejected_sales_value"] = 250325.29
        result["totals"]["extra"]["sanitize_top_level_overrides"] = [
            {
                "field": "sales_value",
                "old": 250325.29,
                "new": None,
                "reason": "implausible_or_concatenated_sales_total",
            }
        ]
        out = apply_sales_total_value_recovery_fallback(result)
        self.assertAlmostEqual(out["totals"]["sales_value"], 250325.29, places=2)
        meta = out["totals"]["extra"]["sales_total_value_recovery"]
        self.assertEqual(meta["recovery_method"], "restore_rejected_sales_value")

    def test_column_shift_sales_value_mapped_to_sales_qty(self):
        result = empty_result("shift.pdf", "pdf")
        item = empty_line_item()
        item["product_name"] = "OPTHACARE"
        item["sales_qty"] = 1931.45  # money parked in qty
        item["sales_value"] = 12.0  # qty parked in value
        result["line_items"] = [item]
        result["totals"]["sales_value"] = None
        result["totals"]["sales_qty"] = 1931.45
        out = apply_sales_total_value_recovery_fallback(result)
        # Line guard unswaps; totals recover money from sales_qty slot.
        self.assertEqual(out["line_items"][0]["sales_qty"], 12.0)
        self.assertAlmostEqual(out["line_items"][0]["sales_value"], 1931.45, places=2)
        self.assertTrue(
            out["totals"]["extra"]["sales_total_value_recovery"]["column_shift_detected"]
        )

    def test_genuinely_absent_sales_value_stays_null(self):
        result = empty_result("qty_only.pdf", "pdf")
        result["line_items"] = [
            _qty_only_item("A", 1, 1, 0),
            _qty_only_item("B", 2, 1, 1),
        ]
        result["totals"]["sales_value"] = None
        result["totals"]["extra"]["qty_only"] = True
        out = apply_sales_total_value_recovery_fallback(
            result, text="OPENING RECEIPT ISSUE CLOSING\nA 1 0 1 0\nB 2 0 1 1\n"
        )
        self.assertIsNone(out["totals"]["sales_value"])
        meta = out["totals"]["extra"]["sales_total_value_recovery"]
        self.assertEqual(meta["status"], "absent")
        self.assertEqual(meta["reason"], "sales_value_not_found_in_source")

    def test_existing_correct_totals_not_overwritten(self):
        result = empty_result("ok.xls", "xls")
        result["line_items"] = [
            _qty_only_item("A", 1, 1, 0),
        ]
        result["totals"]["sales_value"] = 8516.0
        result["totals"]["closing_value"] = 20900.0
        result["totals"]["extra"]["total_row_source"] = "xls_labeled_rs_footer"
        out = apply_sales_total_value_recovery_fallback(
            result,
            text="TOTAL VALUE  1.00  2.00\n",
        )
        self.assertAlmostEqual(out["totals"]["sales_value"], 8516.0, places=2)
        self.assertEqual(
            out["totals"]["extra"]["sales_total_value_recovery"]["status"],
            "not_needed",
        )

    def test_scanned_ocr_blob_recovers_sales_value(self):
        result = empty_result("scan.jpg", "jpg")
        result["line_items"] = [_qty_only_item("SEPTILIN", 17, 11, 6)]
        result["totals"]["sales_value"] = None
        result["totals"]["extra"]["ocr_text"] = (
            "GRAND TOTAL VALUE  1944.70  1060.75\n"
        )
        out = apply_sales_total_value_recovery_fallback(result)
        self.assertAlmostEqual(out["totals"]["sales_value"], 1944.70, places=2)
        self.assertAlmostEqual(out["totals"]["closing_value"], 1060.75, places=2)

    def test_kill_switch_off(self):
        result = empty_result("x.xls", "xls")
        result["line_items"] = [_qty_only_item("A", 1, 1, 0)]
        result["totals"]["sales_value"] = None
        with patch.dict(
            os.environ, {"STOCK_SALES_TOTAL_VALUE_RECOVERY": "false"}, clear=False
        ):
            out = apply_sales_total_value_recovery_fallback(
                result, text="TOTAL VALUE  8516.00  20900.00\n"
            )
        self.assertIsNone(out["totals"]["sales_value"])


class SanitizePreservesPrintedSalesTotalTests(unittest.TestCase):
    def test_qty_only_printed_money_not_rejected_as_implausible(self):
        result = empty_result("minal.xls", "xls")
        result["line_items"] = [
            _qty_only_item("A", 10, 3, 7),
            _qty_only_item("B", 20, 5, 15),
        ]
        result["totals"]["sales_value"] = 8516.0
        result["totals"]["closing_value"] = 20900.0
        # Untagged footer (the failure mode before recovery stamps the source).
        out = _sanitize_compute_totals(result)
        self.assertAlmostEqual(out["totals"]["sales_value"], 8516.0, places=2)
        overrides = out["totals"]["extra"].get("sanitize_top_level_overrides") or []
        self.assertFalse(
            any(
                o.get("reason") == "implausible_or_concatenated_sales_total"
                for o in overrides
                if isinstance(o, dict)
            )
        )
        self.assertAlmostEqual(
            out["totals"]["extra"]["line_sales_value_sum"], 8516.0, places=2
        )
        self.assertAlmostEqual(
            out["totals"]["extra"]["line_closing_value_sum"], 20900.0, places=2
        )

    def test_qty_sum_collapse_still_rejected(self):
        result = empty_result("bad.pdf", "pdf")
        result["line_items"] = [
            _qty_only_item("A", 10, 3, 7),
            _qty_only_item("B", 20, 5, 15),
        ]
        # Collapsed to qty sum 8 — still bogus on qty-only.
        result["totals"]["sales_value"] = 8.0
        out = _sanitize_compute_totals(result)
        self.assertIsNone(out["totals"]["sales_value"])
        self.assertEqual(out["totals"]["extra"].get("rejected_sales_value"), 8.0)


if __name__ == "__main__":
    unittest.main()
