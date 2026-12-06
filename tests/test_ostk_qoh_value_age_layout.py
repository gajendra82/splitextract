"""O.Stk | Purc | Tot | Sale | Qoh | Value | Age layout-family regressions.

Camera photos of Profitmaker Stock & Sales Statement mis-map Age→closing_value
and Value→qty when the OpQty/Qoh vision prompt omits Value, or when Age is
dropped from geometry bands. Fixes are layout-family (not stockist-named).
"""

from __future__ import annotations

import unittest

from services.stock_direct_vision import (
    OPQTY_QOH_STOCK_VISION_PROMPT,
    _merge_opqty_qoh_halves,
    _peel_ostk_qoh_footer_money,
    _repair_ostk_qoh_age_as_closing_value,
    classify_stock_direct_vision,
)
from services.stock_header_resolver import assign_cells, resolve_columns


def _cells(*texts):
    n = len(texts)
    return [
        {"col_index": i, "text": t, "x_center": (i + 0.5) / n}
        for i, t in enumerate(texts)
    ]


class TestOstkQohValueAgeLayout(unittest.TestCase):
    def test_prompt_maps_value_not_age_to_closing_value(self):
        prompt = OPQTY_QOH_STOCK_VISION_PROMPT
        self.assertIn("Value  -> closing_value", prompt)
        self.assertIn("Age    -> extra.age_days", prompt)
        self.assertIn("NEVER put Age into closing_value", prompt)
        self.assertIn("O.Stk", prompt)
        self.assertIn("Grand Total", prompt)

    def test_classify_profitmaker_headers(self):
        peek = (
            "LAXMI AYURVEDIC BHAWAN\n"
            "Stock & Sales Statement\n"
            "From 01/09/2026 To 30/09/2026\n"
            "Product Name Packing O.Stk Purc Tot Sale Qoh Value Age\n"
            "Company :HZA-THE HIMALAYA DRU\n"
            "BONNISAN LIQUID 200ML 83 0 83 0 83 7162.74 230\n"
            "Opening Value : 789853.95 Sale Value : 37882.46\n"
            "Purchase Value : 17358.00 Closing Value : 720124.52\n"
        )
        decision = classify_stock_direct_vision(peek, "IMG20260930163813.jpg")
        self.assertEqual(decision["layout"], "opqty_qoh_stock_sales")

    def test_peel_footer_money_last_grand_total(self):
        text = (
            "Opening Value : 1000.00 Sale Value : 200.00\n"
            "Purchase Value : 50.00 Closing Value : 900.00\n"
            "Grand Total\n"
            "Opening Value : 789853.95 Sale Value - 37882.46\n"
            "Surchase Value : 17358.00 Closina Value : 720124.52\n"
        )
        money = _peel_ostk_qoh_footer_money(text)
        self.assertAlmostEqual(money["opening_value"], 789853.95)
        self.assertAlmostEqual(money["purchase_value"], 17358.00)
        self.assertAlmostEqual(money["sales_value"], 37882.46)
        self.assertAlmostEqual(money["closing_value"], 720124.52)

    def test_repair_age_spill_on_zero_stock_row(self):
        from services.sales_statement_extractor import empty_line_item, empty_result

        result = empty_result("photo.jpg", "jpg")
        item = empty_line_item()
        item["product_name"] = "ARJUNA TAB"
        item["packing"] = "60 T"
        item["opening_qty"] = 0.0
        item["receipts_qty"] = 0.0
        item["sales_qty"] = 0.0
        item["closing_qty"] = 0.0
        item["closing_value"] = 637.0  # Age spill
        item["extra"] = {}
        good = empty_line_item()
        good["product_name"] = "BONNISAN LIQUID"
        good["packing"] = "200ML"
        good["opening_qty"] = 83.0
        good["closing_qty"] = 83.0
        good["closing_value"] = 7162.74
        good["extra"] = {"age_days": 230.0}
        result["line_items"] = [item, good]
        _repair_ostk_qoh_age_as_closing_value(result)
        self.assertEqual(item["closing_value"], 0.0)
        self.assertEqual(item["extra"]["age_days"], 637.0)
        self.assertEqual(good["closing_value"], 7162.74)

    def test_repair_sale_dup_and_tot_as_receipts(self):
        from services.sales_statement_extractor import empty_line_item, empty_result
        from services.stock_direct_vision import _repair_ostk_qoh_receipts_shift

        result = empty_result("photo.jpg", "jpg")
        speman = empty_line_item()
        speman["product_name"] = "SPEMEN TAB"
        speman["opening_qty"] = 100.0
        speman["receipts_qty"] = 30.0  # Sale wrongly copied
        speman["sales_qty"] = 30.0
        speman["closing_qty"] = 70.0
        speman["extra"] = {}
        mentat = empty_line_item()
        mentat["product_name"] = "MENTAT SYRUP"
        mentat["opening_qty"] = 15.0
        mentat["receipts_qty"] = 17.0  # Tot wrongly copied
        mentat["sales_qty"] = 17.0
        mentat["closing_qty"] = 15.0  # should be Qoh 0
        mentat["closing_value"] = 0.0
        mentat["extra"] = {"total_stock": 17.0}
        result["line_items"] = [speman, mentat]
        _repair_ostk_qoh_receipts_shift(result)
        self.assertEqual(speman["receipts_qty"], 0.0)
        self.assertEqual(mentat["receipts_qty"], 2.0)
        self.assertEqual(mentat["closing_qty"], 0.0)

    def test_merge_halves_keeps_lower_page_sku(self):
        top = {
            "line_items": [
                {
                    "product_name": "ARJUNA TAB",
                    "packing": "60 T",
                    "opening_qty": 0,
                    "closing_qty": 0,
                }
            ],
            "totals": {"extra": {}},
        }
        bottom = {
            "line_items": [
                {
                    "product_name": "ARJUNA TAB",
                    "packing": "60 T",
                    "opening_qty": 0,
                    "closing_qty": 0,
                },
                {
                    "product_name": "SEPTILIN TAB",
                    "packing": "60 T",
                    "opening_qty": 119,
                    "receipts_qty": 100,
                    "sales_qty": 0,
                    "closing_qty": 219,
                    "closing_value": 37899.21,
                },
            ],
            "totals": {
                "sales_value": 37882.46,
                "closing_value": 720124.52,
                "extra": {"opening_value": 789853.95, "purchase_value": 17358.0},
            },
            "company_name": "HZA-THE HIMALAYA DRU",
        }
        merged = _merge_opqty_qoh_halves(top, bottom)
        names = [i["product_name"] for i in merged["line_items"]]
        self.assertEqual(names.count("ARJUNA TAB"), 1)
        self.assertIn("SEPTILIN TAB", names)
        self.assertAlmostEqual(merged["totals"]["closing_value"], 720124.52)
        self.assertEqual(merged["company_name"], "HZA-THE HIMALAYA DRU")

    def test_oric_and_ssa_dump_reject_ostk_qoh_footer_values(self):
        """Footer Opening/Closing Value must not claim Marg ORIC or SSA dump."""
        from services.sales_statement_extractor import (
            _is_opening_receive_issue_closing_stock_text,
            _is_ssa_opening_receipt_issue_dump_text,
            _is_ssa_opening_receipt_issue_dump_text_fuzzy,
            _looks_like_ostk_qoh_stock_sales_text,
            _enrich_ostk_qoh_letterhead,
        )

        peek = (
            "LAXMI AYURVEDIC BHAWAN\n"
            "Stock & Sales Statement\n"
            "From 01/09/2026 To 30/09/2026\n"
            "Product Name Packing O.Stk Purc Tot Sale Qoh Value Age\n"
            "Company :HZA-THE HIMALAYA DRU\n"
            "ARJUNA TAB 60 T 0 0 0 0 0 0.00 637\n"
            "Opening Value : 789853.95 Sale Value : 37882.46\n"
            "Purchase Value : 17358.00 Closing Value : 720124.52\n"
        )
        self.assertTrue(_looks_like_ostk_qoh_stock_sales_text(peek))
        self.assertFalse(_is_opening_receive_issue_closing_stock_text(peek))
        self.assertFalse(_is_ssa_opening_receipt_issue_dump_text(peek))
        self.assertFalse(_is_ssa_opening_receipt_issue_dump_text_fuzzy(peek))

        from services.sales_statement_extractor import empty_result, empty_line_item

        result = empty_result("photo.jpg", "jpg")
        result["stockist_name"] = "a ae ~~ Dae, Meee . *"
        co = empty_line_item()
        co["product_name"] = "Company :HZA-THE HIMALAYA DRU"
        co["closing_value"] = 1.0
        result["line_items"] = [co]
        _enrich_ostk_qoh_letterhead(result, peek)
        self.assertIn("LAXMI", str(result.get("stockist_name") or "").upper())
        self.assertIn("HIMALAYA", str(result.get("company_name") or "").upper())
        self.assertEqual(result["line_items"], [])

    def test_header_resolver_age_not_closing_value(self):
        """Excel / vision_table: Age must ignore; Value inherits closing_value."""
        result = resolve_columns(
            _cells(
                "Product Name",
                "Packing",
                "O.Stk",
                "Purc",
                "Tot",
                "Sale",
                "Qoh",
                "Value",
                "Age",
            )
        )
        canons = [c["canonical"] for c in result["columns"]]
        self.assertEqual(
            canons,
            [
                "product_name",
                "pack",
                "opening_qty",
                "purchase_qty",
                "total_qty",
                "sales_qty",
                "closing_qty",
                "closing_value",
                "ignore",
            ],
        )
        # Geometry: Age days must not spill into Value when absorb is ON.
        assigned = assign_cells(
            [
                {"col_index": 0, "text": "ARJUNA TAB", "x_center": 0.05},
                {"col_index": 1, "text": "60 T", "x_center": 0.15},
                {"col_index": 2, "text": "0", "x_center": 0.25},
                {"col_index": 3, "text": "0", "x_center": 0.35},
                {"col_index": 4, "text": "0", "x_center": 0.45},
                {"col_index": 5, "text": "0", "x_center": 0.55},
                {"col_index": 6, "text": "0", "x_center": 0.65},
                {"col_index": 7, "text": "0.00", "x_center": 0.75},
                {"col_index": 8, "text": "637", "x_center": 0.90},
            ],
            result["columns"],
        )
        self.assertEqual(assigned["fields"]["closing_value"], "0.00")
        self.assertNotEqual(assigned["fields"].get("closing_value"), "637")


if __name__ == "__main__":
    unittest.main()
