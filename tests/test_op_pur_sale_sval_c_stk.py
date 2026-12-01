"""Op.|Pur|Sale|SVal|C Stk|C Val Stock and Sales report — SSA dump skip + headers."""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _lstsl_result_looks_like_sale_sval_wipe,
    _peek_suggests_ssa_qty_value,
    _ssa_dump_result_looks_like_op_pur_sval_c_stk_misfile,
    _text_looks_like_op_pur_sale_sval_c_stk_chrome,
)
from services.stock_header_resolver import resolve_columns
from services.stock_vision_table import _repair_sval_money_from_physical_cells


def _item(
    *,
    packing="60TAB",
    sales_qty=10.0,
    sales_value=0.0,
    opening=5.0,
    receipts=0.0,
    closing=0.0,
):
    return {
        "product_name": "SAMPLE SKU",
        "packing": packing,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "sales_qty": sales_qty,
        "closing_qty": closing,
        "sales_value": sales_value,
        "closing_value": 0.0,
        "extra": {"field_source": {}, "flags": []},
    }


class OpPurSaleSvalCStkTests(unittest.TestCase):
    def test_chrome_detects_sale_sval_c_stk(self):
        text = (
            "VIJAY AGENCIES\nStock and Sales report\n"
            "Item Pack Op. Pur Other Total Sale SVal Other Total C Stk C Val"
        )
        self.assertTrue(_text_looks_like_op_pur_sale_sval_c_stk_chrome(text))

    def test_chrome_skips_ssa_analysis(self):
        self.assertFalse(
            _text_looks_like_op_pur_sale_sval_c_stk_chrome(
                "STOCK & SALES ANALYSIS\nOPENING RECEIPT ISSUE CLOSING DUMP"
            )
        )

    def test_peek_excludes_ssa_qty_value_claim(self):
        text = (
            "Stock and Sales report\n"
            "Item Pack Op. Pur Sale SVal C Stk C Val Exp.60"
        )
        self.assertFalse(_peek_suggests_ssa_qty_value(text))

    def test_misfile_when_sale_present_sval_wiped(self):
        items = [
            _item(sales_qty=180.0, sales_value=0.0, packing="60TAB"),
            _item(sales_qty=28.0, sales_value=0.0, packing="100ML"),
            _item(sales_qty=12.0, sales_value=0.0, packing="200ML"),
            _item(sales_qty=5.0, sales_value=0.0, packing="30TAB"),
            _item(sales_qty=8.0, sales_value=0.0, packing="15GM"),
            _item(sales_qty=3.0, sales_value=100.0, packing="60TAB"),
            _item(sales_qty=7.0, sales_value=0.0, packing="100ML"),
            _item(sales_qty=9.0, sales_value=0.0, packing="200ML"),
        ]
        result = {
            "report_title": "Stock and Sales report",
            "line_items": items,
        }
        self.assertTrue(_ssa_dump_result_looks_like_op_pur_sval_c_stk_misfile(result))

    def test_title_alone_flags_misfile(self):
        items = [_item(sales_qty=1.0, sales_value=50.0) for _ in range(8)]
        result = {
            "report_title": "Stock and Sales report",
            "line_items": items,
        }
        self.assertTrue(_ssa_dump_result_looks_like_op_pur_sval_c_stk_misfile(result))

    def test_real_ssa_analysis_not_misfile(self):
        items = []
        for i in range(8):
            items.append(
                _item(
                    packing="60",
                    sales_qty=2.0 + i,
                    sales_value=200.0 + i,
                    opening=10.0,
                    closing=8.0,
                )
            )
            items[-1]["opening_value"] = 1000.0 + i
            items[-1]["closing_value"] = 800.0 + i
            items[-1]["extra"]["dump_qty"] = 8.0
            items[-1]["extra"]["opening_value"] = 1000.0 + i
        result = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": items,
        }
        self.assertFalse(_ssa_dump_result_looks_like_op_pur_sval_c_stk_misfile(result))

    def test_forged_analysis_quiet_money_shells_misfile(self):
        """Empty-OCR Gemini invents ANALYSIS while parking SVal under C Val."""
        items = []
        for i in range(10):
            items.append(
                _item(
                    packing="60TAB",
                    sales_qty=0.0,
                    sales_value=0.0,
                    opening=20.0 + i,
                    closing=20.0 + i,
                )
            )
            items[-1]["closing_value"] = 4000.0 + i * 10
            items[-1]["opening_value"] = 0.0
        # A few shifted sale rows (not enough to look like a real dump).
        items[0]["sales_qty"] = 180.0
        items[0]["sales_value"] = 40337.0
        items[0]["closing_qty"] = 0.0
        items[0]["closing_value"] = 0.0
        result = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": items,
        }
        self.assertTrue(_ssa_dump_result_looks_like_op_pur_sval_c_stk_misfile(result))

    def test_lstsl_wipe_detects_dense_sale_no_sval(self):
        items = [
            _item(sales_qty=float(10 + i), sales_value=0.0, packing="60TAB")
            for i in range(10)
        ]
        result = {"line_items": items}
        self.assertTrue(_lstsl_result_looks_like_sale_sval_wipe(result))

    def test_lstsl_with_sval_not_wipe(self):
        items = [
            _item(sales_qty=float(10 + i), sales_value=1000.0 + i, packing="60TAB")
            for i in range(10)
        ]
        result = {"line_items": items}
        self.assertFalse(_lstsl_result_looks_like_sale_sval_wipe(result))

    def test_sval_recovered_from_physical_cells(self):
        item = {
            "product_name": "LASUNA TAB",
            "opening_qty": 120.0,
            "sales_qty": 120.0,
            "sales_value": 0.0,
            "closing_qty": 0.0,
            "extra": {
                "field_source": {},
                "physical_cells": {
                    "0": "LASUNA TAB",
                    "1": "1*60",
                    "3": "120.",
                    "6": "120.",
                    "7": "120.",
                    "8": "26892",
                    "9": "120.",
                    "10": "0",
                    "11": "120",
                },
            },
        }
        self.assertTrue(_repair_sval_money_from_physical_cells(item))
        self.assertEqual(item["sales_value"], 0.0)
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "sval_from_physical_cells"
        )
        self.assertEqual(cand["fields"]["sales_value"], 26892.0)

    def test_sval_not_recovered_when_sale_qty_zero(self):
        item = {
            "product_name": "BONNISAN DROP",
            "sales_qty": 0.0,
            "sales_value": 0.0,
            "closing_qty": 100.0,
            "extra": {
                "field_source": {},
                "physical_cells": {"8": "100", "11": "6288"},
            },
        }
        self.assertFalse(_repair_sval_money_from_physical_cells(item))
        self.assertEqual(item["sales_value"], 0.0)

    def test_sval_replaces_qty_sized_placeholder(self):
        item = {
            "product_name": "BRESOL SYP 200 ML",
            "sales_qty": 28.0,
            "sales_value": 56.0,
            "closing_qty": 0.0,
            "extra": {
                "field_source": {},
                "physical_cells": {
                    "3": "56.",
                    "6": "28.",
                    "7": "56.",
                    "8": "4174",
                    "9": "28.",
                },
            },
        }
        self.assertTrue(_repair_sval_money_from_physical_cells(item))
        self.assertEqual(item["sales_value"], 56.0)
        cand = next(
            c
            for c in item["extra"]["candidates"]
            if c.get("source") == "sval_from_physical_cells"
        )
        self.assertEqual(cand["fields"]["sales_value"], 4174.0)

    def test_resolve_sale_sval_c_stk_c_val(self):
        cells = [
            {
                "text": t,
                "x_center": float(i),
                "col_index": i,
                "subheader_text": None,
            }
            for i, t in enumerate(
                ["Item", "Pack", "Op.", "Pur", "Sale", "SVal", "C Stk", "C Val"]
            )
        ]
        resolved = resolve_columns(cells)
        by = {c["col_index"]: c for c in resolved["columns"]}
        self.assertEqual(by[2]["canonical"], "opening_qty")
        self.assertEqual(by[3]["canonical"], "purchase_qty")
        self.assertEqual(by[4]["canonical"], "sales_qty")
        self.assertEqual(by[5]["canonical"], "sales_value")
        self.assertEqual(by[6]["canonical"], "closing_qty")
        self.assertEqual(by[7]["canonical"], "closing_value")


if __name__ == "__main__":
    unittest.main()
