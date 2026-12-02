"""PharmAssist Op.|Pur|Sale|Bal.|BVal|SVal must keep header columns.

SP resolves to free_in_qty. That used to force cell_layout qty|value pairing,
which parked BVal in sales_qty and ignored Bal / BVal / SVal.
"""

from __future__ import annotations

import unittest

from services.stock_vision_table import (
    _apply_cell_layout_qty_value_repair,
    _headers_look_like_pharmassist_op_pur_bal,
    _map_single_table,
)
from services.stock_header_resolver import resolve_columns

HEADERS = [
    "Item",
    "Pack",
    "Sep",
    "Aug",
    "Op.",
    "Pur",
    "SP",
    "Sale",
    "SS",
    "BrBsc qt",
    "Cr",
    "Db",
    "Bal.",
    "BVal",
    "SVal",
]


def _resolved_columns():
    cells = [
        {"text": header, "col_index": index, "x_center": float(index)}
        for index, header in enumerate(HEADERS)
    ]
    return resolve_columns(cells)["columns"]


class PharmAssistBvalCellLayoutTests(unittest.TestCase):
    def test_detects_op_pur_sale_bal_bval_sval(self):
        self.assertTrue(_headers_look_like_pharmassist_op_pur_bal(_resolved_columns()))

    def test_rejects_plain_qty_value_grid(self):
        cols = [
            {"header_text": "Item"},
            {"header_text": "Opening"},
            {"header_text": "Opening Value"},
            {"header_text": "Receipt"},
            {"header_text": "Receipt Value"},
            {"header_text": "Sales"},
            {"header_text": "Sales Value"},
        ]
        self.assertFalse(_headers_look_like_pharmassist_op_pur_bal(cols))

    def test_free_in_does_not_force_qty_value_repair(self):
        errors = ["DUPLICATE_CANONICAL"]
        resolved = _resolved_columns()
        by_header = {c["header_text"]: c["canonical"] for c in resolved}
        # Sep|Aug are calendar LMS aliases — must not remap Pur → purchase_return.
        self.assertEqual(by_header["Pur"], "purchase_qty")
        out = _apply_cell_layout_qty_value_repair(
            resolved,
            rows=[
                {
                    "cells": [
                        "RUMALAYA LINIMENT 60",
                        "60ML",
                        "0",
                        "0",
                        "0",
                        "0",
                        "0",
                        "5",
                        "0",
                        "0",
                        "0",
                        "0",
                        "49",
                        "4900",
                        "500",
                    ]
                }
            ],
            column_count=15,
            errors=errors,
            force=True,
        )
        by_header = {c["header_text"]: c["canonical"] for c in out}
        self.assertEqual(by_header["Op."], "opening_qty")
        self.assertEqual(by_header["Pur"], "purchase_qty")
        self.assertEqual(by_header["Sale"], "sales_qty")
        self.assertEqual(by_header["Bal."], "closing_qty")
        self.assertEqual(by_header["BVal"], "closing_value")
        self.assertEqual(by_header["SVal"], "sales_value")
        self.assertNotIn("CELL_LAYOUT_QTY_VALUE_REPAIR", errors)

    def test_mapped_rows_keep_printed_bal_bval_sval(self):
        table = {
            "column_count": 15,
            "header_rows": [
                [
                    {"col_index": index, "text": header}
                    for index, header in enumerate(HEADERS)
                ]
            ],
            "rows": [
                {
                    "row_index": 0,
                    "cells": [
                        "RUMALAYA GEL 30GM",
                        "30GM",
                        "0",
                        "0",
                        "1",
                        "17",
                        "54",
                        "5",
                        "0",
                        "0",
                        "0",
                        "0",
                        "0",
                        "0",
                        "0",
                    ],
                },
                {
                    "row_index": 1,
                    "cells": [
                        "RUMALAYA LINIMENT 60",
                        "60ML",
                        "0",
                        "0",
                        "0",
                        "0",
                        "0",
                        "5",
                        "0",
                        "0",
                        "0",
                        "0",
                        "49",
                        "4900",
                        "500",
                    ],
                },
            ],
            "proposed_mapping": [],
        }
        mapped = _map_single_table(table, request_id="pharmassist-bval")
        self.assertNotIn("CELL_LAYOUT_QTY_VALUE_REPAIR", mapped.get("errors") or [])
        items = {
            item.get("product_name"): item for item in (mapped.get("line_items") or [])
        }
        gel = items["RUMALAYA GEL 30GM"]
        self.assertEqual(gel.get("opening_qty"), 1.0)
        self.assertEqual(gel.get("receipts_qty") or gel.get("purchase_qty"), 17.0)
        self.assertEqual(gel.get("sales_qty"), 5.0)
        self.assertEqual(gel.get("closing_qty"), 0.0)
        liniment = items["RUMALAYA LINIMENT 60"]
        self.assertEqual(liniment.get("sales_qty"), 5.0)
        self.assertEqual(liniment.get("closing_qty"), 49.0)
        self.assertEqual(liniment.get("closing_value"), 4900.0)
        self.assertEqual(liniment.get("sales_value"), 500.0)


if __name__ == "__main__":
    unittest.main()
