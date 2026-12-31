"""Regression tests for continuation page with leading Rate + cumulative TOTAL (page_1.jpg)."""

from __future__ import annotations

import unittest


def _sample_rows():
    return [
        {
            "row_index": 0,
            "is_total_row": False,
            "cells": ["HIORA K MOUTH WASH", "150 ML", "84.15", "21", "1767.15", "25", "2103.75", "9", "854.28", "37", "3113.55", "12", "2/28"],
        },
        {
            "row_index": 1,
            "is_total_row": False,
            "cells": ["HIORA K TOOTH PASTE", "100 GM", "108.06", "26", "2809.56", "50", "5403.00", "16", "1950.40", "60", "6483.60", "10", "1/29"],
        },
        {
            "row_index": 2,
            "is_total_row": False,
            "cells": ["HIORA K TOOTH PASTE", "50 GM", "71.59", "3", "214.77", "50", "3579.50", "3", "242.28", "50", "3579.50", "2", "5/27"],
        },
        {
            "row_index": 3,
            "is_total_row": False,
            "cells": ["HIORA PAIN GEL", "10 GM", "33.52", None, "0.00", None, "0.00", None, "0.00", None, "0.00", None, None],
        },
        {
            "row_index": 4,
            "is_total_row": False,
            "cells": ["HIORA SG GEL", "10 GM", "75.65", "24", "1815.60", None, "0.00", "10", "853.40", "14", "1059.10", "14", "5/28"],
        },
        {
            "row_index": 5,
            "is_total_row": False,
            "cells": ["LIV 52 DROP", "60 ML", "97.94", "8", "783.52", "100", "9794.00", "61", "6739.28", "47", "4603.18", None, "6/29"],
        },
        {
            "row_index": 6,
            "is_total_row": False,
            "cells": ["MENTAT SYP", "200 ML", "173.58", "22", "3818.76", None, "0.00", "14", "2741.20", "8", "1388.64", "8", "11/27"],
        },
    ]


class Page1RateCumulativeFooterTests(unittest.TestCase):
    def test_cell_layout_detects_rate_before_four_qty_value_pairs(self):
        from services.stock_vision_table import _infer_qty_value_canons_from_rows

        canons = _infer_qty_value_canons_from_rows(_sample_rows(), 13)
        self.assertEqual(
            canons,
            [
                "product_name",
                "pack",
                "rate",
                "opening_qty",
                "opening_value",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
                "ignore",
                "ignore",
            ],
        )

    def test_map_vision_table_carries_map_to_trailing_cumulative_total_table(self):
        from services.stock_vision_table import map_vision_table

        rows = _sample_rows() + [
            {
                "row_index": 7,
                "is_total_row": True,
                "cells": ["TOTAL", None, None, "804", "96532.02", "225", "20880.25", "358", "43832.43", "671", "78555.09", "0", None],
            }
        ]
        t0_hdr = [
            {"col_index": i, "text": txt}
            for i, txt in enumerate(rows[0]["cells"])
        ]
        t1_cells = ["TOTAL", None, None, "1718", "256967.53", "595", "92523.15", "940", "169607.55", "1373", "199133.43", "0", None]
        t1_hdr = [
            {"col_index": i, "text": txt or ""}
            for i, txt in enumerate(t1_cells)
        ]
        doc = {
            "tables": [
                {"table_index": 0, "column_count": 13, "header_rows": [t0_hdr], "rows": rows},
                {
                    "table_index": 1,
                    "column_count": 13,
                    "header_rows": [t1_hdr],
                    "rows": [{"row_index": 0, "is_total_row": True, "cells": t1_cells}],
                },
            ]
        }
        mapped = map_vision_table(doc, request_id="page1-test")
        tots = mapped.get("totals_rows") or []
        self.assertEqual(len(tots), 2)
        grand = tots[-1]
        self.assertEqual(grand["opening_qty"], 1718.0)
        self.assertEqual(grand["receipts_qty"], 595.0)
        self.assertEqual(grand["sales_qty"], 940.0)
        self.assertEqual(grand["sales_value"], 169607.55)
        self.assertEqual(grand["closing_qty"], 1373.0)
        self.assertEqual(grand["closing_value"], 199133.43)


if __name__ == "__main__":
    unittest.main()
