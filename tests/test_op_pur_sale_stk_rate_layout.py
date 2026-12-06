"""Op.|Pur|Sale|Stk|Rate Stock and Sales Report layout family.

Synthetic checks for header aliases + Rate-not-closing_value repair.
Does not call live Gemini.
"""

from __future__ import annotations

import unittest

from services.stock_header_resolver import resolve_columns
from services.stock_image_vision import (
    normalize_stock_gemini_extraction,
    repair_op_pur_sale_stk_rate_misfile,
)
from services.sales_statement_extractor import empty_line_item, empty_result


def _cells(*headers):
    return [
        {"col_index": i, "text": h, "x0": float(i * 40), "x1": float(i * 40 + 30)}
        for i, h in enumerate(headers)
    ]


class OpPurSaleStkRateHeaderTests(unittest.TestCase):
    def test_headers_map_stk_rate_months_ins(self):
        result = resolve_columns(
            _cells(
                "Item Name",
                "Op.",
                "Pur",
                "SP",
                "Aug",
                "Sep",
                "Sale",
                "SFree",
                "Ins Sale",
                "Ins Free",
                "Stk",
                "Rate",
                "Sh.E",
            )
        )
        by = {c["header_text"]: c["canonical"] for c in result["columns"]}
        self.assertEqual(by["Op."], "opening_qty")
        self.assertEqual(by["Pur"], "purchase_qty")
        self.assertEqual(by["Aug"], "lms")
        self.assertEqual(by["Sep"], "lms")
        self.assertEqual(by["Sale"], "sales_qty")
        self.assertEqual(by["SFree"], "free_out_qty")
        self.assertEqual(by["Ins Sale"], "ignore")
        self.assertEqual(by["Ins Free"], "ignore")
        self.assertEqual(by["Stk"], "closing_qty")
        self.assertEqual(by["Rate"], "rate")
        self.assertEqual(by["Sh.E"], "ignore")


class OpPurSaleStkRateRepairTests(unittest.TestCase):
    def test_rate_cleared_from_closing_value_and_stk_restored(self):
        result = empty_result("stk-rate.jpg", "jpg")
        result["report_title"] = "Stock and Sales Report"
        result["totals"]["extra"]["detected_columns"] = [
            {"header": "Op.", "semantic": "opening_qty"},
            {"header": "Pur", "semantic": "receipts_qty"},
            {"header": "Aug", "semantic": "aug"},
            {"header": "Sep", "semantic": "sep"},
            {"header": "Sale", "semantic": "sales_qty"},
            {"header": "Stk", "semantic": "closing_qty"},
            {"header": "Rate", "semantic": "rate"},
        ]
        diabecon = empty_line_item()
        diabecon["product_name"] = "DIABECON DS TAB - 60'S"
        diabecon["opening_qty"] = 22.0
        diabecon["receipts_qty"] = 5.0  # wrongly Aug
        diabecon["sales_qty"] = 12.0  # wrongly Sep
        diabecon["closing_qty"] = 0.0
        diabecon["closing_value"] = 217.14  # wrongly Rate
        diabecon["extra"] = {
            "cells": {
                "Op.": 22,
                "Pur": None,
                "Aug": 5,
                "Sep": 12,
                "Sale": 13,
                "Stk": 9,
                "Rate": 217.14,
            }
        }
        cold = empty_line_item()
        cold["product_name"] = "COLD BALM - 10 GM"
        cold["closing_qty"] = 0.0
        cold["closing_value"] = 27.50
        cold["extra"] = {"cells": {"Rate": 27.50}}
        banner = empty_line_item()
        banner["product_name"] = "068 HIMALAYA ZEAL DIV"
        banner["closing_value"] = 27.50
        result["line_items"] = [banner, cold, diabecon]

        out = repair_op_pur_sale_stk_rate_misfile(result)
        names = [i["product_name"] for i in out["line_items"]]
        self.assertNotIn("068 HIMALAYA ZEAL DIV", names)
        by = {i["product_name"]: i for i in out["line_items"]}
        self.assertEqual(by["COLD BALM - 10 GM"]["extra"].get("rate"), 27.50)
        self.assertIsNone(by["COLD BALM - 10 GM"]["closing_value"])
        dia = by["DIABECON DS TAB - 60'S"]
        self.assertEqual(dia["closing_qty"], 9.0)
        self.assertEqual(dia["sales_qty"], 13.0)
        self.assertEqual(dia["extra"].get("rate"), 217.14)
        self.assertIsNone(dia["closing_value"])
        self.assertEqual(dia["extra"].get("aug_qty"), 5.0)
        self.assertEqual(dia["extra"].get("sep_qty"), 12.0)

    def test_normalize_keeps_rate_out_of_closing_value(self):
        raw = {
            "stockist_name": "SREE SP.A PHARMACEUTICALS",
            "stockist_address": "217, NAICKER NEW STREET, MADURAI - 625001",
            "company_name": "068 HIMALAYA ZEAL DIV",
            "period_from": "2026-10-01",
            "period_to": "2026-10-31",
            "report_title": "Stock and Sales Report",
            "detected_columns": [
                {"header": "Stk", "semantic": "stk"},
                {"header": "Rate", "semantic": "rate"},
                {"header": "Sale", "semantic": "sales_qty"},
            ],
            "line_items": [
                {
                    "product_name": "GASEX SYR - 200 ML",
                    "opening_qty": 26,
                    "sales_qty": 12,
                    "closing_qty": 0,
                    "closing_value": 114.28,
                    "cells": {"Op.": 26, "Sale": 12, "Stk": 15, "Rate": 114.28},
                }
            ],
            "totals": {
                "sales_value": 30065.56,
                "closing_value": 34723.88,
                "extra": {"opening_value": 46659.08, "purchase_value": 14860.0},
            },
        }
        out = normalize_stock_gemini_extraction(raw, "wa0145.jpg", ".jpg")
        self.assertEqual(out["stockist_name"], "SREE SP.A PHARMACEUTICALS")
        self.assertIn("NAICKER", out["stockist_address"] or "")
        item = out["line_items"][0]
        self.assertEqual(item["closing_qty"], 15.0)
        self.assertEqual(item["extra"].get("rate"), 114.28)
        self.assertIsNone(item["closing_value"])
        self.assertEqual(out["totals"]["closing_value"], 34723.88)


if __name__ == "__main__":
    unittest.main()
