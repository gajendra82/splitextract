"""MFR Wise Stock and Sales: Packing|Op|PQ|SQ|Cl Qty layout (qty-only + footer).

SSA dump falsely claims "Stock and Sales" titles and parks Op under receipts_qty.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _apply_parsed_sales_json,
    _finalize_mfr_wise_stock_sales,
    _is_mfr_wise_stock_sales_text,
    _is_ssa_opening_receipt_issue_dump_text_fuzzy,
    _mfr_wise_fix_product_name,
    _peek_suggests_ssa_qty_value,
    _sanitize_compute_totals,
    empty_result,
)


MFR_HEADER = (
    "SUN ENTERPRISES\n"
    "MFR Wise Stock and Sales From 01/10/26 To 31/10/26\n"
    "Product Name Packing Op PQ Fr Rp SQ Fr Rp SR PR Adj ST Cl Qty Order Exp Code\n"
    "HIMALAYA ZEAL DIVISION\n"
    "Open Stock Value 334190.87\n"
    "Purchase Value 153751.12\n"
    "Sale Value 171923.18\n"
    "Closing Stock Value 337729.36\n"
)

SSA_ANALYSIS = (
    "STOCK & SALES ANALYSIS\n"
    "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
    "QTY VALUE QTY VALUE QTY VALUE QTY VALUE DUMP\n"
)


class MfrWiseStockSalesVisionTests(unittest.TestCase):
    def test_header_fingerprint_and_ssa_exclusion(self):
        self.assertTrue(_is_mfr_wise_stock_sales_text(MFR_HEADER))
        self.assertFalse(_is_mfr_wise_stock_sales_text(SSA_ANALYSIS))
        self.assertFalse(_is_ssa_opening_receipt_issue_dump_text_fuzzy(MFR_HEADER))
        self.assertFalse(_peek_suggests_ssa_qty_value(MFR_HEADER))

    def test_finalize_maps_op_pq_sq_cl_and_footer_money(self):
        parsed = {
            "stockist_name": "SUN ENTERPRISES",
            "company_name": "HIMALAYA ZEAL DIVISION",
            "period_from": "2026-10-01",
            "period_to": "2026-10-31",
            "report_title": "MFR Wise Stock and Sales From 01/10/26 To 31/10/26",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS 30ML",
                    "packing": "30ML",
                    "opening_qty": 45,
                    "receipts_qty": 0,
                    "sales_qty": 10,
                    "closing_qty": 35,
                },
                {
                    "product_name": "CYSTONE FORTE TAB 30S",
                    "packing": "10",
                    "opening_qty": 56,
                    "receipts_qty": 0,
                    "sales_qty": 50,
                    "closing_qty": 16,
                },
                {
                    "product_name": "CYSTONE TAB 60'S",
                    "packing": "60'S",
                    "opening_qty": 0,
                    "receipts_qty": 200,
                    "sales_qty": 200,
                    "closing_qty": 0,
                },
                {
                    "product_name": "LIV 52 DS SYP 100ML",
                    "packing": "10",
                    "opening_qty": 62,
                    "receipts_qty": 70,
                    "sales_qty": 22,
                    "closing_qty": 110,
                },
                {
                    "product_name": "SEPTILIN TAB 60S",
                    "packing": "60S",
                    "opening_qty": 48,
                    "receipts_qty": 100,
                    "sales_qty": 70,
                    "closing_qty": 78,
                },
                {
                    "product_name": "SPEMANTAB60S",
                    "packing": "5",
                    "opening_qty": 0,
                    "receipts_qty": 100,
                    "sales_qty": 20,
                    "closing_qty": 80,
                },
                {
                    "product_name": "V-GEL 30GM",
                    "packing": "30GM",
                    "opening_qty": 44,
                    "receipts_qty": 0,
                    "sales_qty": 0,
                    "closing_qty": 44,
                },
            ],
            "totals": {
                "sales_value": 171923.18,
                "closing_value": 337729.36,
                "extra": {
                    "opening_value": 334190.87,
                    "purchase_value": 153751.12,
                },
            },
        }
        result = empty_result("sun_enterprises.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_mfr_wise_stock_sales(result, parsed)
        result = _sanitize_compute_totals(result)

        by_name = {i["product_name"]: i for i in result["line_items"]}
        bon = by_name["BONNISAN DROPS 30ML"]
        self.assertEqual(bon["opening_qty"], 45.0)
        self.assertEqual(bon["receipts_qty"], 0.0)
        self.assertEqual(bon["sales_qty"], 10.0)
        self.assertEqual(bon["closing_qty"], 35.0)
        self.assertIsNone(bon["sales_value"])
        fs = (bon["extra"] or {}).get("field_source") or {}
        self.assertEqual(fs.get("opening_qty"), "printed")
        self.assertEqual(fs.get("sales_qty"), "printed")

        cystone = by_name["CYSTONE FORTE TAB 30S"]
        self.assertEqual(cystone["packing"], "10")
        self.assertEqual(cystone["opening_qty"], 56.0)
        # Packing 10 is case pack — never promoted to PQ.
        self.assertEqual(cystone["receipts_qty"], 0.0)

        # Packing digits must NOT be reassigned as PQ on this family.
        pack_gap = {
            "line_items": [
                {
                    "product_name": "CYSTONE FORTE TAB 30S",
                    "packing": "10",
                    "opening_qty": 56,
                    "receipts_qty": 0,
                    "sales_qty": 50,
                    "closing_qty": 16,
                },
                {
                    "product_name": "ABANA TABS",
                    "packing": "60'S",
                    "opening_qty": 100,
                    "receipts_qty": 0,
                    "sales_qty": 80,
                    "closing_qty": 20,
                },
                {
                    "product_name": "CONFIDO TAB",
                    "packing": "60'S",
                    "opening_qty": 0,
                    "receipts_qty": 0,
                    "sales_qty": 20,
                    "closing_qty": 0,
                },
            ],
            "totals": {"sales_value": 1.0, "closing_value": 2.0, "extra": {}},
        }
        gap_result = empty_result("gap.jpg", "jpg")
        gap_result = _apply_parsed_sales_json(gap_result, pack_gap)
        gap_result = _finalize_mfr_wise_stock_sales(gap_result, pack_gap)
        gap_cys = next(
            i
            for i in gap_result["line_items"]
            if i["product_name"] == "CYSTONE FORTE TAB 30S"
        )
        self.assertEqual(gap_cys["receipts_qty"], 0.0)
        self.assertEqual(gap_cys["packing"], "10")

        active = by_name["CYSTONE TAB 60'S"]
        self.assertEqual(active["receipts_qty"], 200.0)
        self.assertEqual(active["sales_qty"], 200.0)
        self.assertEqual(active["closing_qty"], 0.0)

        liv = by_name["LIV 52 DS SYP 100ML"]
        self.assertEqual(liv["opening_qty"], 62.0)
        self.assertEqual(liv["receipts_qty"], 70.0)
        self.assertEqual(liv["closing_qty"], 110.0)

        extra = result["totals"]["extra"]
        self.assertEqual(extra.get("layout"), "mfr_wise_stock_sales")
        self.assertEqual(
            extra.get("extraction_method"), "mfr_wise_stock_sales_vision"
        )
        self.assertEqual(extra.get("total_row_source"), "printed_footer")
        self.assertEqual(result["totals"]["sales_value"], 171923.18)
        self.assertEqual(result["totals"]["closing_value"], 337729.36)
        self.assertEqual(extra.get("purchase_value"), 153751.12)
        self.assertEqual(extra.get("opening_value"), 334190.87)
        overrides = extra.get("sanitize_top_level_overrides") or []
        self.assertFalse(
            any(
                o.get("field") == "sales_value"
                and o.get("reason") == "implausible_or_concatenated_sales_total"
                for o in overrides
                if isinstance(o, dict)
            )
        )

    def test_rejects_footer_labels_as_products(self):
        parsed = {
            "line_items": [
                {
                    "product_name": "ABANA TABS",
                    "packing": "60'S",
                    "opening_qty": 100,
                    "receipts_qty": 0,
                    "sales_qty": 80,
                    "closing_qty": 20,
                },
                {
                    "product_name": "Open Stock Value",
                    "opening_qty": 0,
                    "receipts_qty": 0,
                    "sales_qty": 0,
                    "closing_qty": 0,
                },
                {
                    "product_name": "GRAND TOTAL",
                    "opening_qty": 0,
                    "receipts_qty": 0,
                    "sales_qty": 0,
                    "closing_qty": 0,
                },
            ],
            "totals": {"sales_value": 86897.6, "closing_value": 39780.16, "extra": {}},
        }
        result = empty_result("x.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_mfr_wise_stock_sales(result, parsed)
        names = [i["product_name"] for i in result["line_items"]]
        self.assertEqual(names, ["ABANA TABS"])
        self.assertEqual(result["totals"]["sales_value"], 86897.6)

    def test_blank_pq_left_shift_unparked(self):
        parsed = {
            "company_name": "HIMALAYA (ZANDRA) (025)",
            "line_items": [
                {
                    "product_name": "BONNISAN LIQUID 100ML",
                    "packing": "56",
                    "opening_qty": 768,
                    "receipts_qty": 336,
                    "sales_qty": 432,
                    "closing_qty": 72,
                    "extra": {"order_qty": -20.0, "expiry": "05/29"},
                },
                {
                    "product_name": "CYSTONE SYP 200 ML",
                    "packing": "10",
                    "opening_qty": 26,
                    "receipts_qty": 0,
                    "sales_qty": 0,
                    "closing_qty": 26,
                    "extra": {"sale_return": 12.0, "order_qty": -38.0, "expiry": "03/28"},
                },
                {
                    "product_name": "CYSTONE FORTE TAB 305",
                    "packing": "10",
                    "opening_qty": 56,
                    "receipts_qty": 10,
                    "sales_qty": 50,
                    "closing_qty": 0,
                    "extra": {"order_qty": 59},
                },
                {
                    "product_name": "RENALKASYP 100ML",
                    "packing": "5",
                    "opening_qty": 34,
                    "receipts_qty": 56,
                    "sales_qty": 0,
                    "closing_qty": 84,
                    "extra": {"order_qty": -4.0},
                },
                {
                    "product_name": "SEPTILIN SYP 200ML",
                    "packing": "200ML",
                    "opening_qty": 0,
                    "receipts_qty": 0,
                    "sales_qty": 0,
                    "closing_qty": 0,
                    "extra": {"expiry": "7442", "order_qty": 84},
                },
            ],
            "totals": {
                "sales_value": 171923.18,
                "closing_value": 337729.36,
                "extra": {"opening_value": 334190.87, "purchase_value": 153751.12},
            },
        }
        result = empty_result("sun.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_mfr_wise_stock_sales(result, parsed)
        by_name = {i["product_name"]: i for i in result["line_items"]}

        bon = by_name["BONNISAN LIQUID 100ML"]
        self.assertEqual(bon["opening_qty"], 768.0)
        self.assertEqual(bon["receipts_qty"], 0.0)
        self.assertEqual(bon["sales_qty"], 336.0)
        self.assertEqual(bon["closing_qty"], 432.0)
        self.assertEqual((bon["extra"] or {}).get("order_qty"), 72.0)
        self.assertTrue((bon["extra"] or {}).get("stock_identity_ok"))

        cys = by_name["CYSTONE SYP 200 ML"]
        self.assertEqual(cys["closing_qty"], 38.0)
        self.assertEqual((cys["extra"] or {}).get("sale_return"), 12.0)
        self.assertTrue((cys["extra"] or {}).get("stock_identity_ok"))

        # SR parked in sales_qty, Cl parked as Op, Order holds true Cl.
        sr_shift = {
            "report_title": "MFR Wise Stock and Sales",
            "line_items": [
                {
                    "product_name": "CYSTONE SYP 200 ML",
                    "packing": "10",
                    "opening_qty": 26,
                    "receipts_qty": 0,
                    "sales_qty": 12,
                    "closing_qty": 26,
                    "extra": {"order_qty": -38.0, "expiry": "03/28"},
                },
                {
                    "product_name": "MENTAT SYRUP 200ML",
                    "packing": "200ML",
                    "opening_qty": 6,
                    "receipts_qty": 28,
                    "sales_qty": 0,
                    "closing_qty": 6,
                    "extra": {"order_qty": 19.0},
                },
                {
                    "product_name": "ABANA TABS",
                    "packing": "60'S",
                    "opening_qty": 10,
                    "receipts_qty": 0,
                    "sales_qty": 0,
                    "closing_qty": 10,
                },
            ],
            "totals": {"sales_value": 1.0, "closing_value": 2.0, "extra": {}},
        }
        sr_result = empty_result("sr.jpg", "jpg")
        sr_result = _apply_parsed_sales_json(sr_result, sr_shift)
        sr_result = _finalize_mfr_wise_stock_sales(sr_result, sr_shift)
        sr_by = {i["product_name"]: i for i in sr_result["line_items"]}
        cys2 = sr_by["CYSTONE SYP 200 ML"]
        self.assertEqual(cys2["sales_qty"], 0.0)
        self.assertEqual(cys2["closing_qty"], 38.0)
        self.assertEqual((cys2["extra"] or {}).get("sale_return"), 12.0)
        ment = sr_by["MENTAT SYRUP 200ML"]
        self.assertEqual(ment["closing_qty"], 19.0)

        self.assertEqual(
            _mfr_wise_fix_product_name("CYSTONE FORTE TAB 305"),
            "CYSTONE FORTE TAB 30S",
        )
        forte = by_name["CYSTONE FORTE TAB 30S"]
        # Cl Qty unread (0) → derived from Op+PQ-SQ; Packing stays case pack.
        self.assertEqual(forte["receipts_qty"], 10.0)
        self.assertEqual(forte["closing_qty"], 16.0)
        self.assertEqual(
            ((forte["extra"] or {}).get("field_source") or {}).get("closing_qty"),
            "derived",
        )
        self.assertTrue((forte["extra"] or {}).get("stock_identity_ok"))

        renal = by_name["RENALKASYP 100ML"]
        self.assertEqual(renal["receipts_qty"], 0.0)
        # Stolen SEPTILIN Order/PQ removed; true SQ/Cl need Vision retry.
        self.assertNotEqual(renal["closing_qty"], 84.0)

        sept = by_name["SEPTILIN SYP 200ML"]
        self.assertEqual(sept["receipts_qty"], 56.0)
        self.assertEqual(sept["sales_qty"], 56.0)
        self.assertEqual(sept["closing_qty"], 0.0)
        self.assertEqual(sept.get("product_code"), "7442")
        self.assertIsNone((sept["extra"] or {}).get("expiry"))
        self.assertEqual(result.get("company_name"), "HIMALAYA ZANDRA")

    def test_unsold_op_copied_to_sales_and_mirrored_flag(self):
        parsed = {
            "report_title": "MFR Wise Stock and Sales",
            "line_items": [
                {
                    "product_name": "GERIFORTE SYP 200ML",
                    "packing": "5",
                    "opening_qty": 28,
                    "receipts_qty": 0,
                    "sales_qty": 28,
                    "closing_qty": 0,
                    "extra": {"order_qty": -28.0},
                },
                {
                    "product_name": "LIV 52 DS SYP 100ML",
                    "packing": "10",
                    "opening_qty": 62,
                    "receipts_qty": 70,
                    "sales_qty": 70,
                    "closing_qty": 62,
                    "extra": {"order_qty": -77.0},
                },
                {
                    "product_name": "V-GEL 30GM",
                    "packing": "4",
                    "opening_qty": 44,
                    "receipts_qty": 0,
                    "sales_qty": 44,
                    "closing_qty": 0,
                    "extra": {"order_qty": -44.0},
                },
            ],
            "totals": {"sales_value": 1.0, "closing_value": 2.0, "extra": {}},
        }
        result = empty_result("unsold.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_mfr_wise_stock_sales(result, parsed)
        by_name = {i["product_name"]: i for i in result["line_items"]}

        geri = by_name["GERIFORTE SYP 200ML"]
        self.assertEqual(geri["sales_qty"], 0.0)
        self.assertEqual(geri["closing_qty"], 28.0)
        self.assertTrue((geri["extra"] or {}).get("stock_identity_ok"))

        vgel = by_name["V-GEL 30GM"]
        self.assertEqual(vgel["sales_qty"], 0.0)
        self.assertEqual(vgel["closing_qty"], 44.0)

        # Mirrored PQ=SQ / Op=Cl must not report identity_ok (forces Vision retry).
        liv = by_name["LIV 52 DS SYP 100ML"]
        self.assertFalse((liv["extra"] or {}).get("stock_identity_ok"))
        self.assertEqual(
            result["totals"]["extra"].get("mfr_mirrored_pq_sq"),
            1,
        )

    def test_company_default_when_banner_missing(self):
        parsed = {
            "report_title": "MFR Wise Stock and Sales",
            "company_name": None,
            "line_items": [
                {
                    "product_name": "LIV 52 DS SYP 100ML",
                    "packing": "10",
                    "opening_qty": 62,
                    "receipts_qty": 70,
                    "sales_qty": 22,
                    "closing_qty": 110,
                },
                {
                    "product_name": "BONNISAN DROPS 30ML",
                    "packing": "30ML",
                    "opening_qty": 45,
                    "receipts_qty": 0,
                    "sales_qty": 10,
                    "closing_qty": 35,
                },
                {
                    "product_name": "SEPTILIN TAB 60S",
                    "packing": "60S",
                    "opening_qty": 48,
                    "receipts_qty": 100,
                    "sales_qty": 70,
                    "closing_qty": 78,
                },
            ],
            "totals": {"sales_value": 1.0, "closing_value": 2.0, "extra": {}},
        }
        result = empty_result("x.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_mfr_wise_stock_sales(result, parsed)
        self.assertEqual(result.get("company_name"), "HIMALAYA ZANDRA")


if __name__ == "__main__":
    unittest.main()
