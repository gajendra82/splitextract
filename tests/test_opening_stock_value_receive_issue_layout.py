"""OPENING STOCK|VALUE + RECEIVE/ISSUE qty|value STATEMENT must not be qty-only.

Layout family: Marg/Excel PRODUCT DESCRIPTION + OPENING STOCK / OPENING VALUE /
RECEIVE QUANTITY / RECEIVE VALUE / ISSUE QUANTITY / ISSUE VALUE / CLOSING
STOCK / CLOSING VALUE (+ optional EXPIRY STOCK). Printed money must not land
in quantity fields (e.g. Opening Value 13665.60 as receipts_qty).
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _header_driven_headers,
    _header_driven_items,
    _header_driven_role,
    _header_driven_roles,
    _headers_look_like_oric_qty_value_pairs,
    _is_ssa_oric_qty_only_text,
    _is_ssa_oric_qty_only_text_fuzzy,
    _main_stock_oric_qv_phrase_role,
    _peek_is_main_stock_oric_statement,
    _repair_oric_qv_item_from_physical_cells,
    _repair_ssa_analysis_item_from_physical_cells,
    _result_looks_like_ssa_analysis,
    _ssa_oric_qty_only_blocked_by_value_headers,
    empty_line_item,
    empty_result,
)


LAXMI_STATEMENT_PEEK = """
HIMALAYA_Laxmi venkatesh - Read-only
HIMALAYA OTX STOCK & SALES STATEMENT 01-09-2026 - 30-09-2026
SHRI LAXMI VENKATESH AGENCIES
PRODUCT DESCRIPTION OPENING STOCK OPENING VALUE RECEIVE QUANTITY RECEIVE VALUE
ISSUE QUANTITY ISSUE VALUE CLOSING STOCK CLOSING VALUE EXPIRY STOCK
GASEX TAB 1*100 75 11771 0 0 22 3453.12 53 8318 01-Jun-29
TENTEX ROYAL CAPS. 1*10 72 13665.6 0 0 9 2141 63 11957.4 01-Jul-27
TOTAL 909 61888.31 106 10098.62 242 17988.28 773 56247.38
MARG ERP NANO for Chemist
"""


class OpeningStockValueReceiveIssueLayoutTests(unittest.TestCase):
    def test_value_headers_block_qty_only_oric(self):
        self.assertTrue(
            _ssa_oric_qty_only_blocked_by_value_headers(LAXMI_STATEMENT_PEEK)
        )
        self.assertFalse(_is_ssa_oric_qty_only_text(LAXMI_STATEMENT_PEEK))
        self.assertFalse(_is_ssa_oric_qty_only_text_fuzzy(LAXMI_STATEMENT_PEEK))
        self.assertTrue(_peek_is_main_stock_oric_statement(LAXMI_STATEMENT_PEEK))

    def test_header_roles_keep_qty_and_value_separate(self):
        expected = {
            "OPENING STOCK": "opening_qty",
            "OPENING VALUE": "opening_value",
            "RECEIVE QUANTITY": "receipts_qty",
            "RECEIVE VALUE": "receipts_value",
            "ISSUE QUANTITY": "sales_qty",
            "ISSUE VALUE": "sales_value",
            "CLOSING STOCK": "closing_qty",
            "CLOSING VALUE": "closing_value",
        }
        for label, role in expected.items():
            self.assertEqual(_header_driven_role(label), role, label)
            self.assertEqual(_main_stock_oric_qv_phrase_role(label), role, label)

    def test_printed_value_header_overrides_model_qty_role(self):
        headers = _header_driven_headers(
            {
                "detected_headers": [
                    {"name": "OPENING STOCK", "role": "opening_qty"},
                    {"name": "OPENING VALUE", "role": "opening_qty"},
                    {"name": "RECEIVE QUANTITY", "role": "receipts_qty"},
                    {"name": "RECEIVE VALUE", "role": "receipts_qty"},
                    {"name": "ISSUE QUANTITY", "role": "sales_qty"},
                    {"name": "ISSUE VALUE", "role": "sales_qty"},
                    {"name": "CLOSING STOCK", "role": "closing_qty"},
                    {"name": "CLOSING VALUE", "role": "closing_qty"},
                ]
            }
        )
        roles = {h["name"]: h["role"] for h in headers}
        self.assertEqual(roles["OPENING VALUE"], "opening_value")
        self.assertEqual(roles["RECEIVE VALUE"], "receipts_value")
        self.assertEqual(roles["ISSUE VALUE"], "sales_value")
        self.assertEqual(roles["CLOSING VALUE"], "closing_value")
        self.assertEqual(roles["OPENING STOCK"], "opening_qty")
        self.assertEqual(roles["ISSUE QUANTITY"], "sales_qty")

    def test_tentex_row_keeps_money_out_of_qty(self):
        headers = _header_driven_headers(
            {
                "detected_headers": [
                    "OPENING STOCK",
                    "OPENING VALUE",
                    "RECEIVE QUANTITY",
                    "RECEIVE VALUE",
                    "ISSUE QUANTITY",
                    "ISSUE VALUE",
                    "CLOSING STOCK",
                    "CLOSING VALUE",
                ]
            }
        )
        roles = _header_driven_roles(headers)
        items = _header_driven_items(
            {
                "line_items": [
                    {
                        "product_name": "TENTEX ROYAL CAPS.",
                        "opening_qty": 72,
                        "opening_value": 13665.60,
                        "receipts_qty": 0,
                        "receipts_value": 0,
                        "sales_qty": 9,
                        "sales_value": 2141.00,
                        "closing_qty": 63,
                        "closing_value": 11957.40,
                    }
                ]
            },
            roles,
        )
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertEqual(row["opening_qty"], 72.0)
        self.assertEqual(row["opening_value"], 13665.60)
        self.assertEqual(row["receipts_qty"], 0.0)
        self.assertEqual(row["receipts_value"], 0.0)
        self.assertEqual(row["sales_qty"], 9.0)
        self.assertEqual(row["sales_value"], 2141.00)
        self.assertEqual(row["closing_qty"], 63.0)
        self.assertEqual(row["closing_value"], 11957.40)
        # Money must not appear in any qty slot.
        for qty_key in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty"):
            self.assertLess(float(row[qty_key]), 1000.0, qty_key)

    def test_paired_opening_receive_headers_are_oric_qv(self):
        hdrs = [
            "PRODUCT DESCRIPTION",
            "OPENING",
            "OPENING",
            "RECEIVE",
            "RECEIVE",
            "ISSUE",
            "ISSUE",
            "CLOSING",
            "CLOSING",
            "EXPIRY",
        ]
        self.assertTrue(_headers_look_like_oric_qty_value_pairs(hdrs))
        result = empty_result("x.jpg", "jpg")
        result["report_title"] = "STOCK & SALES STATEMENT"
        item = empty_line_item()
        item["product_name"] = "GASEX TAB 1*100"
        item["extra"] = {"vision_column_headers": hdrs}
        result["line_items"] = [item]
        self.assertFalse(_result_looks_like_ssa_analysis(result))

    def test_gasex_physical_cells_restore_normalized_fields(self):
        item = empty_line_item()
        item["product_name"] = "GASEX TAB 1*100"
        # Corrupted purchase-grid remap state.
        item["opening_qty"] = 75.0
        item["receipts_qty"] = 11771.0
        item["sales_qty"] = 3453.12
        item["closing_qty"] = 1.0
        item["sales_value"] = 3453.12
        item["closing_value"] = 8318.0
        item["extra"] = {
            "vision_column_headers": [
                "PRODUCT DESCRIPTION",
                "OPENING",
                "OPENING",
                "RECEIVE",
                "RECEIVE",
                "ISSUE",
                "ISSUE",
                "CLOSING",
                "CLOSING",
                "EXPIRY",
            ],
            "physical_cells": {
                "0": "GASEX TAB 1*100",
                "1": "75",
                "2": "11771",
                "3": "0",
                "4": "0",
                "5": "22",
                "6": "3453.12",
                "7": "53",
                "8": "8318",
                "9": "01-Jun-29",
            },
            "vision_raw_cells": [
                "GASEX TAB 1*100",
                "75",
                "11771",
                "0",
                "0",
                "22",
                "3453.12",
                "53",
                "8318",
                "01-Jun-29",
            ],
            "row_status": "COLUMN_ASSIGNMENT_SUSPECTED",
        }
        # Purchase-grid remap must not win on this layout.
        self.assertFalse(_repair_ssa_analysis_item_from_physical_cells(item))
        self.assertTrue(_repair_oric_qv_item_from_physical_cells(item))
        self.assertEqual(item["opening_qty"], 75.0)
        self.assertEqual(item["opening_value"], 11771.0)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["receipts_value"], 0.0)
        self.assertEqual(item["sales_qty"], 22.0)
        self.assertEqual(item["sales_value"], 3453.12)
        self.assertEqual(item["closing_qty"], 53.0)
        self.assertEqual(item["closing_value"], 8318.0)

    def test_tentex_physical_cells_restore_normalized_fields(self):
        item = empty_line_item()
        item["product_name"] = "TENTEX ROYAL CAPS. 1*10"
        item["opening_qty"] = None
        item["receipts_qty"] = None
        item["sales_qty"] = None
        item["closing_qty"] = None
        item["opening_value"] = 13665.6
        item["extra"] = {
            "vision_column_headers": [
                "PRODUCT DESCRIPTION",
                "OPENING",
                "OPENING",
                "RECEIVE",
                "RECEIVE",
                "ISSUE",
                "ISSUE",
                "CLOSING",
                "CLOSING",
                "EXPIRY",
            ],
            "physical_cells": {
                "0": "TENTEX ROYAL CAPS. 1*10",
                "1": "72",
                "2": "13665.6",
                "3": "0",
                "4": "0",
                "5": "9",
                "6": "2141",
                "7": "63",
                "8": "11957.4",
                "9": "01-Jul-27",
            },
            "vision_raw_cells": [
                "TENTEX ROYAL CAPS. 1*10",
                "72",
                "13665.6",
                "0",
                "0",
                "9",
                "2141",
                "63",
                "11957.4",
                "01-Jul-27",
            ],
        }
        self.assertTrue(_repair_oric_qv_item_from_physical_cells(item))
        self.assertEqual(item["opening_qty"], 72.0)
        self.assertEqual(item["opening_value"], 13665.6)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["receipts_value"], 0.0)
        self.assertEqual(item["sales_qty"], 9.0)
        self.assertEqual(item["sales_value"], 2141.0)
        self.assertEqual(item["closing_qty"], 63.0)
        self.assertEqual(item["closing_value"], 11957.4)

    def test_koflet_issue_value_zero_matches_source_cells(self):
        """Source prints Issue Qty 4 / Issue Value 0 — do not invent money."""
        item = empty_line_item()
        item["product_name"] = "KOFLET EX LINTUS 100ML"
        item["opening_qty"] = 0.0
        item["receipts_qty"] = 0.0
        item["sales_qty"] = 4.0
        item["sales_value"] = 0.0
        item["closing_qty"] = 0.0
        item["closing_value"] = 0.0
        item["extra"] = {
            "vision_column_headers": [
                "PRODUCT DESCRIPTION",
                "OPENING",
                "OPENING",
                "RECEIVE",
                "RECEIVE",
                "ISSUE",
                "ISSUE",
                "CLOSING",
                "CLOSING",
                "EXPIRY",
            ],
            "physical_cells": {
                "0": "KOFLET EX LINTUS 100ML",
                "1": "0",
                "2": "0",
                "3": "0",
                "4": "0",
                "5": "4",
                "6": "0",
                "7": "0",
                "8": "0",
                "9": None,
            },
        }
        # Already matches physical — restore is a no-op.
        self.assertFalse(_repair_oric_qv_item_from_physical_cells(item))
        self.assertEqual(item["sales_qty"], 4.0)
        self.assertEqual(item["sales_value"], 0.0)

    def test_footer_exceeds_visible_zeros_not_invented(self):
        """Printed TOTAL 909 vs visible line sum 147 — do not distribute footer.

        On the Laxmi Excel screenshot, CHIROPEX…TALEKT print 0 in every qty/value
        cell; only GASEX / KOFLET issue / TENTEX carry non-zero digits. The TOTAL
        bar still prints larger aggregates — report the gap, never invent rows.
        """
        from services.stock_vision_table import _compare_line_sums_to_printed_total

        zero = {
            "1": "0",
            "2": "0",
            "3": "0",
            "4": "0",
            "5": "0",
            "6": "0",
            "7": "0",
            "8": "0",
        }
        items = [
            {
                "product_name": "CHIROPEX CREAM 30GM",
                "opening_qty": 0.0,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "sales_value": 0.0,
                "closing_qty": 0.0,
                "closing_value": 0.0,
                "extra": {"physical_cells": {"0": "CHIROPEX CREAM 30GM", **zero}},
            },
            {
                "product_name": "GASEX TAB 1*100",
                "opening_qty": 75.0,
                "opening_value": 11771.0,
                "receipts_qty": 0.0,
                "receipts_value": 0.0,
                "sales_qty": 22.0,
                "sales_value": 3453.12,
                "closing_qty": 53.0,
                "closing_value": 8318.0,
                "extra": {
                    "opening_value": 11771.0,
                    "receipts_value": 0.0,
                    "physical_cells": {
                        "0": "GASEX TAB 1*100",
                        "1": "75",
                        "2": "11771",
                        "3": "0",
                        "4": "0",
                        "5": "22",
                        "6": "3453.12",
                        "7": "53",
                        "8": "8318",
                    },
                },
            },
            {
                "product_name": "TENTEX ROYAL CAPS. 1*10",
                "opening_qty": 72.0,
                "opening_value": 13665.6,
                "receipts_qty": 0.0,
                "receipts_value": 0.0,
                "sales_qty": 9.0,
                "sales_value": 2141.0,
                "closing_qty": 63.0,
                "closing_value": 11957.4,
                "extra": {
                    "opening_value": 13665.6,
                    "receipts_value": 0.0,
                    "physical_cells": {
                        "0": "TENTEX ROYAL CAPS. 1*10",
                        "1": "72",
                        "2": "13665.6",
                        "3": "0",
                        "4": "0",
                        "5": "9",
                        "6": "2141",
                        "7": "63",
                        "8": "11957.4",
                    },
                },
            },
        ]
        totals_rows = [
            {
                "product_name": "TOTAL",
                "opening_qty": 909.0,
                "receipts_qty": 106.0,
                "sales_qty": 242.0,
                "sales_value": 17988.28,
                "closing_qty": 773.0,
                "closing_value": 56247.38,
                "extra": {
                    "opening_value": 61888.31,
                    "purchase_value": 10098.62,
                    "receipts_value": 10098.62,
                },
                "opening_value": 61888.31,
                "receipts_value": 10098.62,
            }
        ]
        compare = _compare_line_sums_to_printed_total(items, totals_rows)
        self.assertTrue(compare.get("compared"))
        self.assertFalse(compare.get("ok"))
        self.assertEqual(compare["line_sums"]["opening_qty"], 147.0)
        self.assertEqual(compare["printed_total"]["opening_qty"], 909.0)
        self.assertIn("opening_qty", compare.get("discrepancies") or {})
        # Zero physical cells must stay zero — not filled from footer gap.
        chiro = items[0]
        self.assertEqual(chiro["opening_qty"], 0.0)
        self.assertEqual(chiro["sales_qty"], 0.0)
        self.assertEqual(chiro["closing_qty"], 0.0)


if __name__ == "__main__":
    unittest.main()
