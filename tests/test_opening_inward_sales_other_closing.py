"""Opening|Inward|Sales|Other|Closing + Total Values (PRate) layout family.

Layout chrome (not stockist-named): Monthly Sales and Stock Statement with
qty-only movement columns and a 'Total Values is based on PRate' money footer.
Covers closing qty + N/E markers, printed money→totals (not qty), UI
line_*_value_sum mirroring, standalone bottom amounts, and GRAND TOTAL last.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import empty_line_item, empty_result
from services.stock_header_resolver import (
    parse_number,
    parse_qty_with_stock_marker,
    resolve_columns,
)
from services.stock_native_resolver import (
    apply_universal_stock_footer_financials,
    extract_universal_stock_footer_financials,
)
from services.stock_vision_table import (
    _apply_fields_to_item,
    _is_vision_total_row_name,
    _promote_printed_total_row_money,
    _remap_total_values_money_parked_in_qty,
    _validate_final_totals_against_printed,
)


_TOTAL_VALUES_BLOB = (
    "SHRI RAM MEDICAL AGENCIES\n"
    "Monthly Sales and Stock Statement\n"
    "Product Name  Packing  Opening  Inward  Sales  Other  Closing\n"
    "CONFIDO TABLET  60'S  86  0  31  0  55\n"
    "SHALLAKI TAB  60TAB  16  0  0  0  16 N\n"
    "Total Values is based on PRate  150334.64  67649.30  120075.24  0.00  97908.70\n"
    "* E stands for Short Expiry / Near Expiry\n"
    "* N indicates Non Moving Stock\n"
    "157618.62\n"
    "Pending Debit Note's\n"
    "G23000060  23-Oct-26  14954.00\n"
)


class StockStatusMarkerParseTests(unittest.TestCase):
    def test_parse_number_peels_non_moving_marker(self):
        self.assertEqual(parse_number("16 N"), 16.0)
        self.assertEqual(parse_number("16N"), 16.0)
        self.assertEqual(parse_number("3 E"), 3.0)

    def test_parse_qty_with_stock_marker_preserves_n(self):
        qty, marker = parse_qty_with_stock_marker("16 N")
        self.assertEqual(qty, 16.0)
        self.assertEqual(marker, "N")

    def test_unit_nos_not_treated_as_marker(self):
        qty, marker = parse_qty_with_stock_marker("1344 NOs")
        self.assertEqual(qty, 1344.0)
        self.assertIsNone(marker)

    def test_vision_apply_fields_keeps_closing_and_marker(self):
        item = _apply_fields_to_item(
            {
                "product_name": "SHALLAKI TAB",
                "pack": "60TAB",
                "opening_qty": "16",
                "purchase_qty": "0",
                "sales_qty": "0",
                "other_outward_qty": "0",
                "closing_qty": "16 N",
            },
            unreadable_cols=set(),
            col_to_canon={},
            row_index=0,
            printed_fields=[
                "opening_qty",
                "purchase_qty",
                "sales_qty",
                "other_outward_qty",
                "closing_qty",
            ],
        )
        self.assertEqual(item["opening_qty"], 16.0)
        self.assertEqual(item["sales_qty"], 0.0)
        self.assertEqual(item["closing_qty"], 16.0)
        self.assertEqual(item["extra"].get("stock_status_marker"), "N")
        self.assertTrue(item["extra"].get("non_moving_stock"))
        self.assertNotEqual(
            (item.get("extra") or {}).get("field_source", {}).get("closing_qty"),
            "missing",
        )


class OtherHeaderAliasTests(unittest.TestCase):
    def test_other_maps_to_other_outward_qty(self):
        names = [
            "Product Name",
            "Packing",
            "Opening",
            "Inward",
            "Sales",
            "Other",
            "Closing",
        ]
        cells = [
            {
                "col_index": i,
                "text": name,
                "header_text": name,
                "x_center": float(i),
            }
            for i, name in enumerate(names)
        ]
        resolved = resolve_columns(cells)
        canons = [c.get("canonical") for c in resolved.get("columns") or []]
        self.assertIn("other_outward_qty", canons)
        self.assertIn("opening_qty", canons)
        self.assertIn("purchase_qty", canons)
        self.assertIn("sales_qty", canons)
        self.assertIn("closing_qty", canons)


class TotalValuesPrateFooterTests(unittest.TestCase):
    def test_extract_maps_sales_to_sales_value_not_qty(self):
        hit = extract_universal_stock_footer_financials(_TOTAL_VALUES_BLOB)
        self.assertEqual(hit["source"], "total_values_prate_money_band")
        self.assertAlmostEqual(hit["opening_value"], 150334.64, places=2)
        self.assertAlmostEqual(hit["inward_value"], 67649.30, places=2)
        self.assertAlmostEqual(hit["sales_value"], 120075.24, places=2)
        self.assertAlmostEqual(hit["other_value"], 0.0, places=2)
        self.assertAlmostEqual(hit["closing_value"], 97908.70, places=2)

    def test_standalone_bottom_amount_preserved(self):
        hit = extract_universal_stock_footer_financials(_TOTAL_VALUES_BLOB)
        standalone = hit.get("standalone_amounts") or []
        self.assertTrue(standalone)
        amounts = [s.get("amount") for s in standalone]
        self.assertIn(157618.62, amounts)
        self.assertEqual(standalone[0].get("source_location"), "below_total_values_row")

    def test_apply_fills_totals_and_ui_line_sums(self):
        result = empty_result("monthly_ss.jpg", "jpg")
        shallaki = empty_line_item()
        shallaki["product_name"] = "SHALLAKI TAB"
        shallaki["opening_qty"] = 16.0
        shallaki["receipts_qty"] = 0.0
        shallaki["sales_qty"] = 0.0
        shallaki["closing_qty"] = 16.0
        shallaki["sales_value"] = None
        shallaki["closing_value"] = None
        confido = empty_line_item()
        confido["product_name"] = "CONFIDO TABLET"
        confido["opening_qty"] = 86.0
        confido["sales_qty"] = 31.0
        confido["closing_qty"] = 55.0
        confido["sales_value"] = None
        confido["closing_value"] = None
        result["line_items"] = [confido, shallaki]
        result["totals"]["sales_value"] = None
        result["totals"]["closing_value"] = None
        result["totals"]["extra"]["qty_only"] = True

        out = apply_universal_stock_footer_financials(
            result, text=_TOTAL_VALUES_BLOB
        )
        self.assertAlmostEqual(out["totals"]["sales_value"], 120075.24, places=2)
        self.assertAlmostEqual(out["totals"]["closing_value"], 97908.70, places=2)
        self.assertAlmostEqual(
            out["totals"]["extra"]["line_sales_value_sum"], 120075.24, places=2
        )
        self.assertAlmostEqual(
            out["totals"]["extra"]["line_closing_value_sum"], 97908.70, places=2
        )
        # Product-level money stays null on qty-only grids.
        self.assertIsNone(out["line_items"][0]["sales_value"])
        self.assertTrue(out["totals"]["extra"].get("standalone_printed_amounts"))
        # SHALLAKI recon numbers preserved (no rewrite).
        shallaki_out = next(
            i for i in out["line_items"] if i["product_name"] == "SHALLAKI TAB"
        )
        self.assertEqual(shallaki_out["opening_qty"], 16.0)
        self.assertEqual(shallaki_out["sales_qty"], 0.0)
        self.assertEqual(shallaki_out["closing_qty"], 16.0)


class TotalValuesVisionRowTests(unittest.TestCase):
    def test_total_values_prate_is_total_row_name(self):
        self.assertTrue(
            _is_vision_total_row_name("Total Values is based on PRate")
        )
        self.assertTrue(_is_vision_total_row_name("GRAND TOTAL"))
        self.assertFalse(_is_vision_total_row_name("SHALLAKI TAB"))

    def test_money_parked_in_qty_promoted_to_value(self):
        printed = {
            "product_name": "Total Values is based on PRate",
            "opening_qty": 150334.64,
            "receipts_qty": 67649.30,
            "sales_qty": 120075.24,
            "closing_qty": 97908.70,
            "sales_value": None,
            "closing_value": None,
        }
        _remap_total_values_money_parked_in_qty(printed)
        self.assertAlmostEqual(printed["sales_value"], 120075.24, places=2)
        self.assertAlmostEqual(printed["closing_value"], 97908.70, places=2)
        self.assertIsNone(printed["sales_qty"])

    def test_prefer_last_grand_total_for_promote(self):
        totals = {"sales_value": None, "closing_value": None}
        rows = [
            {
                "product_name": "TOTAL",
                "sales_value": 100.0,
                "closing_value": 200.0,
            },
            {
                "product_name": "GRAND TOTAL",
                "sales_value": 120075.24,
                "closing_value": 97908.70,
            },
        ]
        promoted = _promote_printed_total_row_money(totals, rows)
        self.assertIn("sales_value", promoted)
        self.assertAlmostEqual(totals["sales_value"], 120075.24, places=2)
        self.assertAlmostEqual(totals["closing_value"], 97908.70, places=2)

    def test_printed_total_validation_false_when_final_missing(self):
        result = empty_result("x.jpg", "jpg")
        result["line_items"] = []
        result["totals"]["sales_value"] = None
        result["totals"]["closing_value"] = None
        rows = [
            {
                "product_name": "Total Values is based on PRate",
                "opening_qty": 150334.64,
                "receipts_qty": 67649.30,
                "sales_qty": 120075.24,
                "closing_qty": 97908.70,
            }
        ]
        validation = _validate_final_totals_against_printed(result, rows)
        self.assertFalse(validation.get("ok"))
        notes = validation.get("source_footer_notes") or []
        self.assertTrue(
            any("final_sales_value_missing" in str(n) for n in notes)
            or any("final_closing_value_missing" in str(n) for n in notes)
        )

    def test_printed_total_validation_false_when_line_money_missing(self):
        """ok must stay false when printed money ≠ line sums; annotate missing lines."""
        result = empty_result("x.jpg", "jpg")
        item = empty_line_item()
        item["product_name"] = "SHALLAKI TAB"
        item["opening_qty"] = 16.0
        item["sales_qty"] = 0.0
        item["closing_qty"] = 16.0
        item["sales_value"] = 0.0  # Vision qty-only stamp
        item["closing_value"] = 0.0
        result["line_items"] = [item]
        result["totals"]["sales_value"] = 120075.24
        result["totals"]["closing_value"] = 97908.70
        result["totals"]["opening_value"] = 150334.64
        result["totals"]["extra"]["receipts_value"] = 67649.30
        result["totals"]["extra"]["inward_value"] = 67649.30
        rows = [
            {
                "product_name": "Total Values is based on PRate",
                "opening_value": 150334.64,
                "receipts_value": 67649.30,
                "sales_value": 120075.24,
                "closing_value": 97908.70,
            }
        ]
        validation = _validate_final_totals_against_printed(result, rows)
        self.assertFalse(validation.get("ok"))
        self.assertEqual(
            validation.get("line_value_status"), "missing_on_qty_only_lines"
        )
        self.assertTrue(validation.get("printed_totals_transferred"))
        notes = validation.get("source_footer_notes") or []
        self.assertIn("line_values_missing_qty_only_grid", notes)
        self.assertIn("printed_totals_extracted", notes)

    def test_promote_fills_opening_and_receipts_value(self):
        totals = {"sales_value": None, "closing_value": None, "extra": {}}
        rows = [
            {
                "product_name": "Total Values is based on PRate",
                "opening_qty": 150334.64,
                "receipts_qty": 67649.30,
                "sales_qty": 120075.24,
                "closing_qty": 97908.70,
            }
        ]
        promoted = _promote_printed_total_row_money(totals, rows)
        self.assertIn("opening_value", promoted)
        self.assertIn("receipts_value", promoted)
        self.assertAlmostEqual(totals["opening_value"], 150334.64, places=2)
        self.assertAlmostEqual(totals["receipts_value"], 67649.30, places=2)
        self.assertAlmostEqual(totals["sales_value"], 120075.24, places=2)
        self.assertAlmostEqual(totals["closing_value"], 97908.70, places=2)
        self.assertAlmostEqual(totals["extra"]["inward_value"], 67649.30, places=2)


class UiLineValueSumMirrorTests(unittest.TestCase):
    def test_mirrors_over_vision_zero_line_values(self):
        from services.stock_native_resolver import _mirror_line_value_sums_from_totals

        result = empty_result("220.jpg", "jpg")
        item = empty_line_item()
        item["product_name"] = "CONFIDO TABLET"
        item["sales_qty"] = 31.0
        item["sales_value"] = 0.0
        item["closing_value"] = 0.0
        result["line_items"] = [item]
        result["totals"]["sales_value"] = 120075.24
        result["totals"]["closing_value"] = 97908.70
        result["totals"]["extra"]["line_sales_value_sum"] = 0.0
        result["totals"]["extra"]["line_closing_value_sum"] = 0.0
        _mirror_line_value_sums_from_totals(result)
        self.assertAlmostEqual(
            result["totals"]["extra"]["line_sales_value_sum"], 120075.24, places=2
        )
        self.assertAlmostEqual(
            result["totals"]["extra"]["line_closing_value_sum"], 97908.70, places=2
        )


class PackAwareDuplicateTests(unittest.TestCase):
    def test_same_name_different_pack_not_duplicate_key(self):
        from services.stock_vision_table import _normalize_product_key

        a = _normalize_product_key("LIV 52 SYP")
        b = _normalize_product_key("LIV 52 SYP.")
        # Names alone may collide — packing must disambiguate.
        pack_a = _normalize_product_key("200ML")
        pack_b = _normalize_product_key("100ML")
        self.assertNotEqual(f"{a}|{pack_a}", f"{b}|{pack_b}")
        self.assertNotEqual(pack_a, pack_b)


class ExcelTotalValuesFamilyTests(unittest.TestCase):
    """Same layout family as Excel/CSV exports — money under movement headers."""

    def test_excel_style_total_values_blob(self):
        blob = (
            "Product Name\tPacking\tOpening\tInward\tSales\tOther\tClosing\n"
            "ABANA TAB\t60TAB\t10\t0\t2\t0\t8\n"
            "Total Values is based on PRate\t\t1000.00\t2000.00\t8516.00\t0.00\t20900.00\n"
            "33390.50\n"
        )
        hit = extract_universal_stock_footer_financials(blob)
        self.assertEqual(hit["source"], "total_values_prate_money_band")
        self.assertAlmostEqual(hit["sales_value"], 8516.0, places=2)
        self.assertAlmostEqual(hit["closing_value"], 20900.0, places=2)
        amounts = [s.get("amount") for s in (hit.get("standalone_amounts") or [])]
        self.assertIn(33390.50, amounts)


if __name__ == "__main__":
    unittest.main()
