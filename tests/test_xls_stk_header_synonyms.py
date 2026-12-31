"""OPENSTK/SALESTK/CLOSESTK and Sale vs Net Sale header synonyms.

SALESTK and CLOSESTK are printed qty. Net Sale beside a Sale column is money.
NET SALE-1 with no Sale column stays sales qty.
"""

from __future__ import annotations

import unittest

from services.sales_statement_extractor import (
    _xls_fill_from_rows,
    _xls_header_colmap,
    empty_result,
)


def _fill(rows):
    width = max(len(row) for row in rows)
    padded = [list(row) + [None] * (width - len(row)) for row in rows]
    formats = [[None] * width for _ in padded]
    result = empty_result("statement.xlsx", "xlsx")
    return _xls_fill_from_rows(result, padded, formats, "Sheet1")


class TestXlsStkHeaderSynonyms(unittest.TestCase):
    def test_salestk_closestk_keep_printed_qty_and_values(self):
        rows = [
            ["NAME","PACK","OPENSTK","PURSTK","PURSCM","CRESTK","SALESTK","SLSCM","UCSTK","UCSCM","CLMSTK","DBSTK","CLOSESTK","OPENVAL","PURVAL","SALEVAL","CLSVAL"],
            ["BONNISAN DROPS","30 ML",43,0,0,0,3,0,0,0,0,0,40,2846.17,0,223.98,2647.6],
        ]
        item = _fill(rows)["line_items"][0]
        self.assertEqual(item.get("opening_qty"), 43.0)
        self.assertEqual(item.get("purchase_qty") or item.get("receipts_qty"), 0.0)
        self.assertEqual(item.get("sales_qty"), 3.0)
        self.assertEqual(item.get("closing_qty"), 40.0)
        self.assertAlmostEqual(item.get("sales_value"), 223.98, places=2)
        self.assertAlmostEqual(item.get("closing_value"), 2647.6, places=2)
        self.assertAlmostEqual((item.get("extra") or {}).get("opening_value"), 2846.17, places=2)

    def test_net_sale_beside_sale_is_value_and_cls_stk_is_closing(self):
        rows = [
            ["CompCode","Company","Code","Item","Pack","Sep","Aug","Op.","Pur.","Sale","SRet","Cls.Stk","Net Sale"],
            [666,"HIMALAYA-ZINDEL","3147","ASHWAGANDHA CAP","60 CAP",84,87,192,0,71,0,121,13720.49],
        ]
        item = _fill(rows)["line_items"][0]
        self.assertEqual(item.get("sales_qty"), 71.0)
        self.assertEqual(item.get("closing_qty"), 121.0)
        self.assertAlmostEqual(item.get("sales_value"), 13720.49, places=2)
        self.assertEqual(item.get("opening_qty"), 192.0)

    def test_net_sale_alone_stays_sales_qty(self):
        colmap = _xls_header_colmap(["ITEM", "NET SALE-1", "CLOSING QTY"])
        self.assertEqual(colmap.get("sale"), 1)
        self.assertNotIn("sval", colmap)
