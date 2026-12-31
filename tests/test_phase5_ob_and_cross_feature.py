"""Ob/Primary/Cb stays behind earlier parsers, and later repairs stay candidates."""

from __future__ import annotations

import inspect
import unittest
from unittest.mock import patch


_STRONG_OB = (
    "Secondary Rate  Mat Name  Customer Code  Ob (Qty)  Cb (Qty)  Secondary Qty"
)
_OP_PUR = "PRODUCT UNIT OP QNTY PUR-QNTY SALE-QNTY BAL-QNTY"
_HEADERLESS = "Qty Value Opening Receipt Sales Closing Value"
_MARG = "OPENING STOCK PURCHASES SALES CLOSING STOCK RATE"
_SSA = "Opening Receipt Sales Closing Stock and Sales Analysis"


class ObPrimaryCbPrecedenceTests(unittest.TestCase):
    def test_strong_header_reads_printed_cells_and_leaves_blank_qty(self):
        from services.sales_statement_extractor import _extract_ob_primary_cb_photo

        calls = []
        body = (
            '{"customer_name":"TRUST","rows":['
            '{"mat_name":"ABANA","ob":10,"primary":4,"cb":6,'
            '"secondary_qty":3,"secondary_value":300,"secondary_rate":100},'
            '{"mat_name":"LIV 52","ob":10,"primary":4,"cb":6,'
            '"secondary_qty":null,"secondary_value":null,"secondary_rate":40},'
            '{"mat_name":"CONFIDO","ob":4,"primary":1,"cb":2,'
            '"secondary_qty":9,"secondary_value":100,"secondary_rate":50}'
            "]}"
        )

        def _once(*_args, **_kwargs):
            calls.append(1)

            class _Response:
                def json(self):
                    return {
                        "candidates": [
                            {"content": {"parts": [{"text": body}]}}
                        ]
                    }

            return _Response()

        with patch(
            "services.sales_statement_extractor._ob_primary_cb_header_ocr",
            return_value=_STRONG_OB,
        ), patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=0,
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            _once,
        ):
            parsed = _extract_ob_primary_cb_photo(b"jpeg", "t.jpg", "jpg")
        self.assertEqual(len(calls), 1)
        self.assertEqual(parsed["totals"]["extra"]["extraction_method"], "ob_primary_cb_photo")
        self.assertEqual(parsed["totals"]["extra"]["gemini_calls"], 1)
        abana, liv, confido = parsed["line_items"]
        self.assertEqual(abana["opening_qty"], 10.0)
        self.assertEqual(abana["receipts_qty"], 4.0)
        self.assertEqual(abana["closing_qty"], 6.0)
        self.assertEqual(abana["sales_qty"], 3.0)
        self.assertEqual(abana["sales_value"], 300.0)
        self.assertIsNone(liv["sales_qty"])
        self.assertIsNone(liv["sales_value"])
        identity = [
            c
            for c in liv["extra"]["candidates"]
            if c["source"] == "ob_primary_cb_identity"
        ]
        self.assertEqual(identity[0]["fields"]["sales_qty"], 8.0)
        self.assertEqual(confido["sales_qty"], 9.0)
        self.assertEqual(confido["sales_value"], 100.0)
        self.assertFalse(confido["extra"]["rate_value_gap"]["applied"])

    def test_unrelated_headers_do_not_call_gemini(self):
        from services.sales_statement_extractor import (
            _extract_ob_primary_cb_photo,
            _ob_primary_cb_header_hits,
        )

        for text in (_OP_PUR, _HEADERLESS, _MARG, _SSA, "STK STKVAL Opening"):
            self.assertLess(_ob_primary_cb_header_hits(text), 4)

        def _boom(*_a, **_k):
            raise AssertionError("gemini called")

        for text in (_OP_PUR, _HEADERLESS, _MARG):
            with patch(
                "services.sales_statement_extractor._ob_primary_cb_header_ocr",
                return_value=text,
            ), patch(
                "services.sales_extraction_runtime.sales_generate_content_via_vertex",
                _boom,
            ):
                self.assertIsNone(_extract_ob_primary_cb_photo(b"x", "t.jpg", "jpg"))

    def test_one_remaining_budget_allows_one_call_and_a_spent_budget_allows_none(self):
        from services.sales_statement_extractor import _extract_ob_primary_cb_photo

        calls = []

        def _once(*_a, **_k):
            calls.append(1)

            class _Response:
                def json(self):
                    return {
                        "candidates": [
                            {"content": {"parts": [{"text": "{}"}]}}
                        ]
                    }

            return _Response()

        with patch(
            "services.sales_statement_extractor._ob_primary_cb_header_ocr",
            return_value=_STRONG_OB,
        ), patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=1,
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            _once,
        ):
            self.assertIsNone(_extract_ob_primary_cb_photo(b"x", "t.jpg", "jpg"))
        self.assertEqual(calls, [1])

        def _boom(*_a, **_k):
            raise AssertionError("gemini called")

        with patch(
            "services.sales_statement_extractor._ob_primary_cb_header_ocr",
            return_value=_STRONG_OB,
        ), patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=2,
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            _boom,
        ):
            self.assertIsNone(_extract_ob_primary_cb_photo(b"x", "t.jpg", "jpg"))

    def test_image_probe_order_keeps_op_pur_and_vision_table_ahead_of_ob(self):
        from services.sales_statement_extractor import _parse_image

        src = inspect.getsource(_parse_image)
        op = src.index("_extract_op_pur_sale_bal_qnty_photo(")
        vision = src.index("outcome = run_vision_table_path(")
        ob = src.index("_extract_ob_primary_cb_photo(")
        self.assertLess(op, vision)
        self.assertLess(vision, ob)
        late_op = src.index("_extract_op_pur_sale_bal_qnty_photo(", op + 1)
        self.assertLess(vision, late_op)
        self.assertLess(late_op, ob)


class CrossFeatureCandidateTests(unittest.TestCase):
    def test_write_gates_and_model_defaults_stay_closed(self):
        from pathlib import Path

        from services.sales_statement_extractor import (
            _item_movement_qty_write_enabled,
            _op_stk_identity_sales_write_enabled,
            _zl_secondary_write_derived_sales_enabled,
        )
        from services.stock_native_resolver import sahil_repairs_write_printed_qty
        from services.stock_row_classifier import gemini_call_budget
        from services.stock_vision_table import (
            _zl_opening_primary_closing_rate_value_enabled,
        )

        self.assertFalse(sahil_repairs_write_printed_qty())
        self.assertFalse(_op_stk_identity_sales_write_enabled())
        self.assertFalse(_item_movement_qty_write_enabled())
        self.assertFalse(_zl_secondary_write_derived_sales_enabled())
        self.assertFalse(_zl_opening_primary_closing_rate_value_enabled())
        self.assertEqual(gemini_call_budget({}), 2)
        runtime = Path("services/sales_extraction_runtime.py").read_text()
        self.assertIn('"GEMINI_PROVIDER_429_MAX_RETRIES", 3', runtime)
        extractor = Path("services/sales_statement_extractor.py").read_text()
        self.assertIn(
            'os.getenv("ORIC_COLUMNWISE_VISION_MODEL", "gemini-2.5-pro")',
            extractor,
        )
        self.assertIn(
            'os.getenv("TOTAL_ROW_VISION_MODEL", "gemini-2.5-pro")',
            extractor,
        )
        vision = Path("services/stock_vision_table.py").read_text()
        self.assertIn(
            '"STOCK_VISION_RECOVERY_MODEL", "gemini-2.5-flash"',
            vision,
        )

    def test_clqty_reslot_then_sahil_keeps_printed_sales(self):
        from services.stock_native_resolver import apply_sahil_identity_repairs
        from services.stock_vision_table import (
            _apply_printed_clqty_clval_header_reslot,
            _stamp_physical_header_provenance,
        )

        column_map = [
            {"col_index": 0, "header_text": "Product", "canonical": "product_name"},
            {"col_index": 1, "header_text": "Op", "canonical": "opening_qty"},
            {"col_index": 2, "header_text": "Purc", "canonical": "receipts_qty"},
            {"col_index": 3, "header_text": "Sale", "canonical": "sales_qty"},
            {"col_index": 7, "header_text": "Sa Val", "canonical": "sales_value"},
            {"col_index": 8, "header_text": "Cl Qty", "canonical": "sales_value"},
            {"col_index": 9, "header_text": "Cl Val", "canonical": "closing_qty"},
        ]
        item = {
            "product_name": "AMOX",
            "opening_qty": 20.0,
            "receipts_qty": 2.0,
            "sales_qty": 9.0,
            "sales_value": 12.0,
            "closing_qty": 2400.0,
            "closing_value": None,
            "extra": {
                "physical_cells": {
                    "3": "4",
                    "7": "100.50",
                    "8": "12",
                    "9": "2400.00",
                }
            },
        }
        _stamp_physical_header_provenance(item, column_map)
        result = {
            "line_items": [item],
            "totals": {"extra": {"column_map": column_map}},
        }
        self.assertEqual(_apply_printed_clqty_clval_header_reslot(result), 1)
        repaired = apply_sahil_identity_repairs(result)
        row = repaired["line_items"][0]
        self.assertEqual(row["sales_qty"], 9.0)
        self.assertEqual(row["sales_value"], 12.0)
        self.assertEqual(row["closing_qty"], 12.0)
        self.assertEqual(row["closing_value"], 2400.0)

    def test_item_movement_identity_stays_a_candidate(self):
        from services.sales_statement_extractor import (
            _apply_item_movement_live,
            empty_line_item,
            empty_result,
        )

        item = empty_line_item()
        item.update(
            product_name="PLATENZA",
            opening_qty=5.0,
            receipts_qty=0.0,
            sales_qty=2.0,
            sales_value=0.0,
            closing_qty=7.0,
            extra={"sale_amt": None},
        )
        result = empty_result("movement.xls", "xls")
        result["report_title"] = "Item Movement () Report"
        result["line_items"] = [item]
        result["totals"] = {"sales_value": None, "extra": {}}
        _apply_item_movement_live(
            result, {"report_title": "Item Movement () Report", "totals": {}}
        )
        self.assertEqual(item["sales_qty"], 2.0)
        proposed = [
            c
            for c in item["extra"]["candidates"]
            if c["source"] == "item_movement_qty"
        ]
        self.assertEqual(proposed[0]["fields"]["sales_qty"], 0.0)

    def test_marg_others_out_candidate_survives_sahil(self):
        from services.sales_statement_extractor import (
            _parse_marg_sale_purchase_analysis_text,
        )
        from services.stock_native_resolver import apply_sahil_identity_repairs

        header = (
            "STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS) 01-10-2026 - 31-10-2026\n"
            "ITEM DESCRIPTION                              OPENING               SALE  REPL./    TOTAL          PURCHASE   REPL./  CLOSING\n"
            "                                               STOCK   PURCHASES  RETURN  OTHERS    STOCK    SALES   RETURN   OTHERS   STOCK    RATE\n"
        )
        body = (
            "ABANA TAB                      60TAB             10        5        0        0       15        0        0        4       11   100.00\n"
            "BONNISAN SYP                   200ML              6        0        0        0        6        0        0        5        1    50.00\n"
        )
        parsed = _parse_marg_sale_purchase_analysis_text(header + body, "x.pdf", "pdf")
        repaired = apply_sahil_identity_repairs(parsed)
        abana = repaired["line_items"][0]
        self.assertEqual(abana["sales_qty"], 0.0)
        self.assertEqual(abana.get("others_out_qty"), 4.0)
        note = repaired["totals"]["extra"]["others_out_sales_candidate"]
        self.assertFalse(note["written_to_sales_qty"])

    def test_headerless_tie_does_not_replace_a_read_that_already_has_closing(self):
        from services.stock_vision_table import _headerless_second_read_replaces_first

        self.assertFalse(
            _headerless_second_read_replaces_first(
                prior_flagged=1,
                prior_valid_ratio=0.8,
                prior_has_closing_qty=True,
                new_flagged=1,
                new_valid_ratio=0.8,
                new_has_closing_qty=True,
            )
        )


if __name__ == "__main__":
    unittest.main()
