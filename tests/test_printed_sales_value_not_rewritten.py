"""Printed sales totals stay when the line-item sum drifts."""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.sales_statement_extractor import extract_sales_statement  # noqa: E402
from tests.test_xls_sale_closing_qty_value_offset import (  # noqa: E402
    _sale_closing_rows,
    _xlsx_bytes,
)


class TestPrintedSalesValueNotRewritten(unittest.TestCase):
    def test_item_sum_drift_keeps_printed_sales_value(self):
        data = _xlsx_bytes(_sale_closing_rows())
        with patch.dict(
            os.environ, {"STOCK_XLS_MOVEMENT_QTY_VALUE_FANOUT_OFFSET": "true"}
        ):
            result = extract_sales_statement(data, "sale-closing.xlsx")
        extra = result["totals"]["extra"]
        self.assertEqual(result["totals"]["sales_value"], 238502.0)
        self.assertNotIn("sv_auto_corrected", extra)
        candidates = extra.get("candidates") or []
        drift = [c for c in candidates if c.get("reason") == "sv_item_sum_drift"]
        self.assertTrue(drift)
        self.assertEqual(drift[0]["printed"], 238502.0)
        self.assertNotEqual(drift[0]["item_sum"], 238502.0)
