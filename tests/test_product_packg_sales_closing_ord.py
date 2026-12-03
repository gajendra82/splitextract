"""PRODUCT NAME|PACKG|SALES|CLOSING|ORD QTY DAY layout (sale_closing_only).

AS ON terminal screens print only SALES / CLOSING / ORD — never Opening/Receipt.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _finalize_product_packg_sales_closing_ord,
    _is_product_packg_sales_closing_ord_text,
    _normalize_pack_ascii_lookalikes,
    _sanitize_compute_totals,
    empty_result,
    _apply_parsed_sales_json,
)


HEADER = (
    "ABIRAMI AGENCIES, DINDIGUL.\n"
    "STOCK & SALES STATEMENT AS ON 31/10/2026\n"
    "HIMALAYA ZANDRA DIVISION\n"
    "PRODUCT NAME          PACKG     SALES   CLOSING   ORD QTY DAY\n"
)

ORIC = (
    "STOCK & SALES ANALYSIS\n"
    "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
    "QTY VALUE QTY VALUE\n"
)


class ProductPackgSalesClosingOrdTests(unittest.TestCase):
    def test_header_fingerprint(self):
        self.assertTrue(_is_product_packg_sales_closing_ord_text(HEADER))
        self.assertFalse(_is_product_packg_sales_closing_ord_text(ORIC))
        self.assertFalse(_is_product_packg_sales_closing_ord_text(""))

    def test_cyrillic_pack_normalized(self):
        self.assertEqual(_normalize_pack_ascii_lookalikes("200 м"), "200 M")
        self.assertEqual(_normalize_pack_ascii_lookalikes("100ML"), "100ML")

    def test_finalize_maps_sales_closing_only_and_keeps_grand_total(self):
        parsed = {
            "stockist_name": "ABIRAMI AGENCIES, DINDIGUL.",
            "company_name": "HIMALAYA ZANDRA DIVISION",
            "period_from": "2026-10-31",
            "period_to": "2026-10-31",
            "report_title": "STOCK & SALES STATEMENT",
            "line_items": [
                {
                    "product_name": "BONNISAN LIQ",
                    "packing": "100ML",
                    "sales_qty": 103,
                    "closing_qty": 18,
                    "extra": {"order_qty": 255},
                },
                {
                    "product_name": "BONNISAN LIQ 200 M",
                    "packing": "200 м",
                    "sales_qty": 0,
                    "closing_qty": 0,
                    "extra": {"order_qty": None},
                },
                {
                    "product_name": "CYSTONE TAB",
                    "packing": "60'S",
                    "sales_qty": 11,
                    "closing_qty": 90,
                    "extra": {"order_qty": 26},
                },
                {
                    "product_name": "EVECARE SYR",
                    "packing": "200ML",
                    "sales_qty": 50,
                    "closing_qty": 62,
                    "extra": {"order_qty": 28},
                },
                {
                    "product_name": "GASEX TAB",
                    "packing": "100'S",
                    "sales_qty": 26,
                    "closing_qty": 76,
                    "extra": {"order_qty": 26},
                },
                {
                    "product_name": "MENTAT SY",
                    "packing": "200ML",
                    "sales_qty": 3,
                    "closing_qty": 23,
                    "extra": {"order_qty": 59},
                },
                {
                    "product_name": "RUMALAYA LINIMENT",
                    "packing": "60ML",
                    "sales_qty": 0,
                    "closing_qty": 0,
                    "extra": {},
                },
                {
                    "product_name": "SEPTILIN SY",
                    "packing": "200ML",
                    "sales_qty": 6,
                    "closing_qty": 14,
                    "extra": {"order_qty": 9},
                },
                {
                    "product_name": "SEPTILIN TAB",
                    "packing": "60'S",
                    "sales_qty": 2,
                    "closing_qty": 73,
                    "extra": {"order_qty": 255},
                },
            ],
            "totals": {
                "sales_value": 23497.52,
                "closing_value": 55335.50,
                "extra": {},
            },
        }
        result = empty_result("1000495410.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_product_packg_sales_closing_ord(result, parsed)
        result = _sanitize_compute_totals(result)

        by_name = {i["product_name"]: i for i in result["line_items"]}
        bon = by_name["BONNISAN LIQ"]
        self.assertEqual(bon["sales_qty"], 103.0)
        self.assertEqual(bon["closing_qty"], 18.0)
        self.assertIsNone(bon["opening_qty"])
        self.assertIsNone(bon["receipts_qty"])
        self.assertEqual((bon["extra"] or {}).get("order_qty"), 255.0)
        fs = (bon["extra"] or {}).get("field_source") or {}
        self.assertEqual(fs.get("opening_qty"), "missing")
        self.assertEqual(fs.get("sales_qty"), "printed")

        bon200 = by_name["BONNISAN LIQ 200 M"]
        self.assertEqual(bon200["packing"], "200 M")
        self.assertEqual(bon200["sales_qty"], 0.0)
        self.assertEqual(bon200["closing_qty"], 0.0)

        mentat = by_name["MENTAT SY"]
        self.assertEqual(mentat["sales_qty"], 3.0)
        self.assertEqual(mentat["closing_qty"], 23.0)
        self.assertEqual((mentat["extra"] or {}).get("order_qty"), 59.0)

        extra = result["totals"]["extra"]
        self.assertEqual(extra.get("stock_identity_kind"), "sale_closing_only")
        self.assertEqual(
            extra.get("extraction_method"), "product_packg_sales_closing_ord_vision"
        )
        self.assertEqual(result["totals"]["sales_value"], 23497.52)
        self.assertEqual(result["totals"]["closing_value"], 55335.50)
        overrides = extra.get("sanitize_top_level_overrides") or []
        self.assertFalse(
            any(
                o.get("field") == "sales_value"
                and o.get("reason") == "implausible_or_concatenated_sales_total"
                for o in overrides
                if isinstance(o, dict)
            )
        )

    def test_order_qty_unparked_from_dash_row(self):
        parsed = {
            "line_items": [
                {
                    "product_name": "RUMALAYA LINIMENT",
                    "packing": "60ML",
                    "sales_qty": 0,
                    "closing_qty": 0,
                    "extra": {"order_qty": 9},
                },
                {
                    "product_name": "SEPTILIN SY",
                    "packing": "200ML",
                    "sales_qty": 6,
                    "closing_qty": 14,
                    "extra": {},
                },
                {
                    "product_name": "SEPTILIN TAB",
                    "packing": "60'S",
                    "sales_qty": 2,
                    "closing_qty": 73,
                    "extra": {"order_qty": 255},
                },
            ],
            "totals": {"sales_value": 23497.52, "closing_value": 55335.50, "extra": {}},
        }
        result = empty_result("x.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_product_packg_sales_closing_ord(result, parsed)
        by_name = {i["product_name"]: i for i in result["line_items"]}
        self.assertIsNone((by_name["RUMALAYA LINIMENT"]["extra"] or {}).get("order_qty"))
        self.assertEqual((by_name["SEPTILIN SY"]["extra"] or {}).get("order_qty"), 9.0)
        self.assertEqual((by_name["SEPTILIN TAB"]["extra"] or {}).get("order_qty"), 255.0)

    def test_order_qty_left_shift_past_blank_non_moving_rows(self):
        """Vision skips blank ORD on dash rows and packs later digits upward."""
        parsed = {
            "line_items": [
                {
                    "product_name": "BONNISAN LIQ",
                    "packing": "100ML",
                    "sales_qty": 103,
                    "closing_qty": 18,
                    "extra": {"order_qty": 255},
                },
                {
                    "product_name": "BONNISAN LIQ 200 M",
                    "packing": "200 M",
                    "sales_qty": 0,
                    "closing_qty": 0,
                    "extra": {"order_qty": 26},
                },
                {
                    "product_name": "CYSTONE TAB",
                    "packing": "60'S",
                    "sales_qty": 11,
                    "closing_qty": 90,
                    "extra": {"order_qty": 28},
                },
                {
                    "product_name": "EVECARE SYR",
                    "packing": "200ML",
                    "sales_qty": 50,
                    "closing_qty": 62,
                    "extra": {"order_qty": 26},
                },
                {
                    "product_name": "GASEX TAB",
                    "packing": "100'S",
                    "sales_qty": 26,
                    "closing_qty": 76,
                    "extra": {"order_qty": 59},
                },
                {
                    "product_name": "MENTAT SY",
                    "packing": "200ML",
                    "sales_qty": 3,
                    "closing_qty": 23,
                    "extra": {},
                },
                {
                    "product_name": "RUMALAYA LINIMENT",
                    "packing": "60ML",
                    "sales_qty": 0,
                    "closing_qty": 0,
                    "extra": {"order_qty": 9},
                },
                {
                    "product_name": "SEPTILIN SY",
                    "packing": "200ML",
                    "sales_qty": 6,
                    "closing_qty": 14,
                    "extra": {"order_qty": 255},
                },
                {
                    "product_name": "SEPTILIN TAB",
                    "packing": "60'S",
                    "sales_qty": 2,
                    "closing_qty": 73,
                    "extra": {},
                },
            ],
            "totals": {"sales_value": 23497.52, "closing_value": 55335.50, "extra": {}},
        }
        result = empty_result("1000495410.jpg", "jpg")
        result = _apply_parsed_sales_json(result, parsed)
        result = _finalize_product_packg_sales_closing_ord(result, parsed)
        expected = {
            "BONNISAN LIQ": 255.0,
            "BONNISAN LIQ 200 M": None,
            "CYSTONE TAB": 26.0,
            "EVECARE SYR": 28.0,
            "GASEX TAB": 26.0,
            "MENTAT SY": 59.0,
            "RUMALAYA LINIMENT": None,
            "SEPTILIN SY": 9.0,
            "SEPTILIN TAB": 255.0,
        }
        for name, ord_qty in expected.items():
            item = next(i for i in result["line_items"] if i["product_name"] == name)
            self.assertEqual(
                (item.get("extra") or {}).get("order_qty"),
                ord_qty,
                msg=name,
            )


if __name__ == "__main__":
    unittest.main()
