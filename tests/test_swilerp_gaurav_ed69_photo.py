"""Regression tests for SwilERP Sales & Stock Statement phone captures.

Covers every defect fixed for portrait smartphone captures such as
``GAURAV MEDICAL AGENCIES / Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)``:
1. ``_prefer_medica_stock_statement_chrome`` does not hijack SwilERP ``Sales & Stock
   Statement`` sheets that sit on warm/orange backgrounds.
2. ``resolve_columns`` maps ``Op.Bal.\\nQty.`` -> ``opening_qty`` and
   ``Dump\\nStock`` -> ``ignore`` while preserving ``extra['dump_qty']``.
3. ``Near\\nExpiry`` closing-stock aging metadata is kept in
   ``extra['near_expiry_qty']`` and adaptively cleared from ``expiry_damage_qty``
   when ``Op + Receipt - Issue == Closing`` holds without subtracting Near Expiry.
4. Value-scale ``TOTAL`` / ``GRAND TOTAL`` footers (``376515 | 306798 | ...``) promote
   ``opening_value / purchase_value / sales_value / closing_value`` cleanly alongside
   exact line-summed qty totals and ``01/10/2026 Upto 31/10/2026`` period parsing
   with zero ``TOTAL_MISMATCH``.
5. ``merge_reread`` updates neighbor vertical row-shifts (``DIAREX`` -> ``(0,0,0,0)``
   and ``GERIFORT`` -> ``(0,32,4,28)``) instead of rejecting all-zero rows as
   clones against unrelated zero rows.
6. ``_is_opbal_issue_closing_format`` past 80 lines, ``_parse_opbal_receipt_issue_row``
   skipping ``~ a GRAND TOTAI``, and ``_columnwise_grid_reread`` skipping balanced
   qty-only SwilERP grids.
"""

from __future__ import annotations

from io import BytesIO
import unittest
from unittest.mock import patch

from PIL import Image

from services.sales_statement_extractor import (
    _columnwise_grid_reread,
    _enrich_stock_statement_header_from_ocr,
    _is_opbal_issue_closing_format,
    _looks_like_bare_date_range_title,
    _parse_opbal_receipt_issue_row,
    _prefer_medica_stock_statement_chrome,
    _to_float,
)
from services.stock_header_resolver import resolve_columns
from services.stock_reconciliation import apply_stock_reconciliation
from services.stock_row_classifier import classify_result
from services.stock_vision_table import (
    _stamp_vision_result,
    map_vision_table,
    merge_reread,
)


def _orange_table_photo_bytes() -> bytes:
    img = Image.new("RGB", (400, 500), color=(240, 240, 240))
    for y in range(25):
        for x in range(400):
            img.putpixel((x, y), (185, 110, 55))
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class SwilERPGauravPhotoRegressionTests(unittest.TestCase):
    def test_medica_chrome_rejects_swilerp_sales_and_stock_statement(self):
        ocr = (
            "GAURAV MEDICAL AGENCIES\n"
            "37-PATEL NAGAR RANTHAMBHORE ROAD\n"
            "Page No.1\n"
            "Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)\n"
            "HIMALAYA WELLNESS COMAPANY\n"
            "PRODUCT NAME PACKING Op.Bal. Qty. Receipt Qty. Total Qty. Issue Qty. Closing Balance Dump Stock Near Expiry\n"
        )
        self.assertFalse(
            _prefer_medica_stock_statement_chrome(ocr, _orange_table_photo_bytes())
        )

    def test_header_resolver_maps_opbal_qty_and_dump_stock(self):
        headers = [
            "PRODUCT NAME",
            "PACKING",
            "Op.Bal.\nQty.",
            "Receipt\nQty.",
            "Total\nQty",
            "Issue\nQty.",
            "Closing\nBalance",
            "Dump\nStock",
            "Near\nExpiry",
        ]
        cells = [{"text": h, "col_index": i} for i, h in enumerate(headers)]
        cols = resolve_columns(cells)["columns"]
        by_idx = {c["col_index"]: c["canonical"] for c in cols}
        self.assertEqual(by_idx[0], "product_name")
        self.assertEqual(by_idx[1], "pack")
        self.assertEqual(by_idx[2], "opening_qty")
        self.assertIn(by_idx[3], {"purchase_qty", "receipts_qty"})
        self.assertEqual(by_idx[4], "total_qty")
        self.assertEqual(by_idx[5], "sales_qty")
        self.assertEqual(by_idx[6], "closing_qty")
        self.assertEqual(by_idx[7], "ignore")
        self.assertEqual(by_idx[8], "expiry_damage_qty")

    def test_map_and_stamp_swilerp_near_expiry_and_money_footer(self):
        raw_table = {
            "stockist_name": "GAURAV MEDICAL AGENCIES",
            "stockist_address": "37-PATEL NAGAR RANTHAMBHORE ROAD",
            "company_name": "HIMALAYA WELLNESS COMAPANY",
            "statement_period": "01/10/2026 Upto 31/10/2026",
            "tables": [
                {
                    "table_index": 0,
                    "column_count": 9,
                    "header_rows": [
                        [
                            {"col_index": 0, "text": "PRODUCT NAME"},
                            {"col_index": 1, "text": "PACKING"},
                            {"col_index": 2, "text": "Op.Bal.\nQty."},
                            {"col_index": 3, "text": "Receipt\nQty."},
                            {"col_index": 4, "text": "Total\nQty"},
                            {"col_index": 5, "text": "Issue\nQty."},
                            {"col_index": 6, "text": "Closing\nBalance"},
                            {"col_index": 7, "text": "Dump\nStock"},
                            {"col_index": 8, "text": "Near\nExpiry"},
                        ]
                    ],
                    "rows": [
                        {
                            "row_index": 0,
                            "cells": ["CLARINA ANTI ACN", "30GM", "45", "50", "95", "11", "84", "34", "0"],
                        },
                        {
                            "row_index": 1,
                            "cells": ["CONFIDO TAB", "1*60", "200", "0", "200", "14", "186", "186", "2"],
                        },
                        {
                            "row_index": 2,
                            "cells": ["GERIFORT SYP.", "1*200ML", "0", "32", "32", "4", "28", "0", "0"],
                        },
                        {
                            "row_index": 3,
                            "cells": ["DIAREX SYP. 100 ML", "1*100ML", "0", "0", "0", "0", "0", "0", "0"],
                        },
                        {
                            "row_index": 4,
                            "is_total_row": True,
                            "cells": ["TOTAL", "", "376515", "306798", "683313", "429851", "313401", "185354", "1188"],
                        },
                    ],
                }
            ]
        }
        mapped = map_vision_table(raw_table)
        products = mapped["line_items"]
        self.assertEqual(len(products), 4)
        confido = products[1]
        self.assertEqual(confido["closing_qty"], 186.0)
        self.assertIsNone(confido["extra"].get("exp_damage"))
        self.assertEqual(confido["extra"]["dump_qty"], 186.0)
        self.assertEqual(confido["extra"]["near_expiry_qty"], 2.0)
        self.assertTrue(confido["extra"].get("near_expiry_non_deduct"))

        classified = classify_result({"line_items": products})
        stamped = _stamp_vision_result(
            filename="ed69f9e2.jpg",
            ext=".jpg",
            line_items=products,
            column_map=mapped["column_map"],
            classified=classified,
            errors=[],
            gemini_calls=1,
            gemini_budget=2,
            stockist_name=mapped.get("stockist_name"),
            stockist_address=mapped.get("stockist_address"),
            company_name=mapped.get("company_name"),
            statement_period=mapped.get("statement_period"),
            totals_rows=mapped["totals_rows"],
        )
        self.assertEqual(stamped["period_from"], "2026-10-01")
        self.assertEqual(stamped["period_to"], "2026-10-31")
        self.assertEqual(stamped["report_title"], "Sales & Stock Statement")
        self.assertEqual(stamped["stockist_address"], "37-PATEL NAGAR RANTHAMBHORE ROAD")
        totals = stamped["totals"]
        extra = totals["extra"]
        self.assertEqual(totals["opening_qty"], 245.0)
        self.assertEqual(totals["receipts_qty"], 82.0)
        self.assertEqual(totals["sales_qty"], 29.0)
        self.assertEqual(totals["closing_qty"], 298.0)
        self.assertEqual(totals["opening_value"], 376515.0)
        self.assertEqual(totals["purchase_value"], 306798.0)
        self.assertEqual(totals["sales_value"], 429851.0)
        self.assertEqual(totals["closing_value"], 313401.0)
        self.assertEqual(totals["dump_qty"], 220.0)
        self.assertEqual(totals["near_expiry_qty"], 2.0)
        self.assertFalse(bool(extra.get("TOTAL_MISMATCH")))
        self.assertEqual(extra.get("stock_identity_kind"), "opening_receipts_sales_closing")
        self.assertEqual(extra.get("total_value_row_source"), "footer_total_as_value")

        reconciled = apply_stock_reconciliation(stamped, page=1)
        rex = reconciled["totals"]["extra"]
        self.assertTrue(rex["stock_validation"]["is_valid"])
        self.assertEqual(rex["stock_validation"]["row_discrepancy_count"], 0)
        self.assertTrue(rex["financial_validation"]["is_valid"])

    def test_near_expiry_preserved_when_deducted_from_closing(self):
        deduct_table = {
            "tables": [
                {
                    "table_index": 0,
                    "column_count": 7,
                    "header_rows": [
                        [
                            {"col_index": 0, "text": "PRODUCT NAME"},
                            {"col_index": 1, "text": "Op.Bal. Qty."},
                            {"col_index": 2, "text": "Receipt Qty."},
                            {"col_index": 3, "text": "Issue Qty."},
                            {"col_index": 4, "text": "Closing Balance"},
                            {"col_index": 5, "text": "Dump Stock"},
                            {"col_index": 6, "text": "Near Expiry"},
                        ]
                    ],
                    "rows": [
                        {
                            "row_index": 0,
                            "cells": ["SAMPLE ITEM", "100", "0", "10", "85", "0", "5"],
                        }
                    ],
                }
            ]
        }
        mapped = map_vision_table(deduct_table)
        row = mapped["line_items"][0]
        self.assertEqual(row["extra"].get("exp_damage"), 5.0)
        self.assertFalse(bool(row["extra"].get("near_expiry_non_deduct")))

    def test_merge_reread_resolves_neighbor_shift_and_all_zero_row(self):
        def _row(idx, name, pack, op, pur, tot, sl, cl, dump=0, near=0):
            return {
                "product_name": name,
                "packing": pack,
                "opening_qty": float(op),
                "receipts_qty": float(pur),
                "purchase_qty": float(pur),
                "sales_qty": float(sl),
                "closing_qty": float(cl),
                "extra": {
                    "vision_row_index": idx,
                    "total_qty": float(tot),
                    "dump_qty": float(dump),
                    "near_expiry_qty": float(near),
                    "physical_cells": {
                        "0": name,
                        "1": pack,
                        "2": str(op),
                        "3": str(pur),
                        "4": str(tot),
                        "5": str(sl),
                        "6": str(cl),
                        "7": str(dump),
                        "8": str(near),
                    },
                    "field_source": {
                        "opening_qty": "printed",
                        "purchase_qty": "printed",
                        "total_qty": "printed",
                        "sales_qty": "printed",
                        "closing_qty": "printed",
                    },
                },
            }

        first = [
            _row(6, "DIAREX SYP. 100 ML", "1*100ML", 0, 32, 32, 4, 28),
            _row(7, "GERIFORT SYP.", "1*200ML", 0, 0, 0, 5, 5, dump=5, near=1),
            _row(11, "LIV 52 HB CAP", "1*10", 0, 0, 0, 0, 0),
        ]
        # Force GERIFORT closing to fail first pass as observed on live scan
        first[1]["closing_qty"] = None
        first[1]["extra"]["physical_cells"]["6"] = ""

        reread = [
            _row(6, "DIAREX SYP. 100 ML", "1*100ML", 0, 0, 0, 0, 0),
            _row(7, "GERIFORT SYP.", "1*200ML", 0, 32, 32, 4, 28),
        ]
        merged = merge_reread(first, reread, prefer_reconciled=True)
        self.assertEqual(merged[0]["receipts_qty"], 0.0)
        self.assertEqual(merged[0]["sales_qty"], 0.0)
        self.assertEqual(merged[0]["closing_qty"], 0.0)
        self.assertEqual(merged[1]["receipts_qty"], 32.0)
        self.assertEqual(merged[1]["sales_qty"], 4.0)
        self.assertEqual(merged[1]["closing_qty"], 28.0)

    def test_opbal_helpers_past_80_lines_and_grand_totai_and_upto_title(self):
        lines = ["PRODUCT LINE NOISE"] * 95 + [
            "Op.Bal.",
            "Qty.",
            "Receipt",
            "Qty.",
            "Total",
            "Qty.",
            "Issue",
            "Qty.",
            "Closing",
            "Balance",
        ]
        self.assertTrue(_is_opbal_issue_closing_format("\n".join(lines)))
        self.assertIsNone(
            _parse_opbal_receipt_issue_row(
                "~ a GRAND TOTAI 376515 306798 683313 429851 313401 185354 1188"
            )
        )
        self.assertTrue(_looks_like_bare_date_range_title("01/10/2026 Upto 31/10/2026"))
        res = {"report_title": "01/10/2026 Upto 31/10/2026"}
        _enrich_stock_statement_header_from_ocr(
            res,
            "GAURAV MEDICAL AGENCIES\nSales & Stock Statement(From 01/10/2026 Upto 31/10/2026)",
        )
        self.assertEqual(res["report_title"], "Sales & Stock Statement")

    def test_columnwise_reread_skips_balanced_vision_table(self):
        res = {
            "line_items": [
                {
                    "opening_qty": 10.0,
                    "receipts_qty": 5.0,
                    "sales_qty": 3.0,
                    "closing_qty": 12.0,
                }
                for _ in range(20)
            ],
            "totals": {
                "sales_value": 1000.0,
                "extra": {
                    "extraction_method": "vision_table",
                    "product_rows_qty_only": True,
                    "stock_reconciliation_fail_count": 0,
                },
            },
        }
        with patch("services.sales_statement_extractor._grid_columnwise_slices") as mock_slices:
            out = _columnwise_grid_reread(res, b"img", "test.jpg", ".jpg")
        mock_slices.assert_not_called()
        self.assertIs(out, res)


if __name__ == "__main__":
    unittest.main()
