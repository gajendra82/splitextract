"""Sahil repairs and Anuja paths stay available without rewriting printed qty."""

import unittest
from unittest.mock import AsyncMock, patch

from services.stock_image_vision import (
    oric_cell_counts_as_absent_legacy,
    oric_cell_is_missing,
)
from services.stock_native_resolver import (
    apply_sahil_identity_repairs,
    repair_missing_closing_from_identity,
    repair_missing_opening_receipts,
    repair_opening_leaked_into_name,
    repair_phantom_receipts,
    repair_price_in_opening_column,
    repair_sales_column_mismatch,
    repair_sparse_identity_failures,
    repair_totals_from_line_items,
    repair_zero_sales_from_stock_identity,
    sahil_repairs_write_printed_qty,
)
from services.stock_reconciliation import (
    legacy_replace_sales_qty_with_line_sum,
    note_sales_qty_value_leak,
    sales_qty_total_looks_like_money,
)


def _item(name, opening, receipts, sales, closing, **extra):
    row = {
        "product_name": name,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "sales_qty": sales,
        "closing_qty": closing,
        "sales_value": extra.pop("sales_value", None),
        "closing_value": extra.pop("closing_value", None),
        "extra": {"field_source": {}},
    }
    row.update(extra)
    return row


class TestSahilRepairsIsolated(unittest.TestCase):
    def test_write_switch_stays_off(self):
        self.assertFalse(sahil_repairs_write_printed_qty())

    def test_zero_sales_calculation_still_runs_on_its_own_dict(self):
        items = [
            _item(f"P{i}", 10, 0, 0, 4) for i in range(12)
        ]
        result = {
            "line_items": items,
            "totals": {"sales_qty": 0, "extra": {}},
        }
        repair_zero_sales_from_stock_identity(result)
        self.assertEqual(result["line_items"][0]["sales_qty"], 6)

    def test_protected_path_keeps_printed_zero_and_negative(self):
        items = [_item(f"P{i}", 10, 0, 0, 4) for i in range(12)]
        items.append(_item("SHUDDHA GUG", 35, 0, -35, 0))
        result = {
            "line_items": items,
            "totals": {"sales_qty": 0, "sales_value": 283984.01, "extra": {}},
        }
        apply_sahil_identity_repairs(result)
        self.assertEqual(result["line_items"][0]["sales_qty"], 0)
        shud = result["line_items"][-1]
        self.assertEqual(shud["sales_qty"], -35)
        self.assertEqual(shud["closing_qty"], 0)
        self.assertEqual(result["totals"]["sales_value"], 283984.01)
        candidates = result["line_items"][0]["extra"].get("candidates") or []
        self.assertTrue(any(c.get("source") == "repair_zero_sales_from_stock_identity" for c in candidates))

    def test_missing_closing_and_mismatch_functions_still_calculate(self):
        closing_rows = [_item(f"C{i}", 8, 2, 3, 0) for i in range(8)]
        closing = {"line_items": closing_rows, "totals": {"extra": {}}}
        repair_missing_closing_from_identity(closing)
        self.assertEqual(closing["line_items"][0]["closing_qty"], 7)

        bad = [_item(f"S{i}", 20, 10, 1, 20) for i in range(12)]
        mismatch = {"line_items": bad, "totals": {"extra": {}}}
        repair_sales_column_mismatch(mismatch)
        self.assertEqual(mismatch["line_items"][0]["sales_qty"], 10)

    def test_totals_price_phantom_and_sparse_still_calculate(self):
        totals = {"sales_qty": 5000, "sales_value": 9000, "extra": {}}
        lines = [_item(f"T{i}", 1, 0, 2, 0, sales_value=3) for i in range(6)]
        repair_totals_from_line_items({"line_items": lines, "totals": totals})
        self.assertEqual(totals["sales_qty"], 12)
        # Latest Sahil threshold keeps a large value total when the line sum is under 10000.
        self.assertEqual(totals["sales_value"], 9000)
        big = {"sales_qty": 1, "sales_value": 200000, "extra": {}}
        big_lines = [_item(f"B{i}", 1, 0, 1, 0, sales_value=2000) for i in range(8)]
        repair_totals_from_line_items({"line_items": big_lines, "totals": big})
        self.assertEqual(big["sales_value"], 16000)

        priced = [_item(f"R{i}", 48.5, 3, 1, 2) for i in range(12)]
        price_result = {"line_items": priced, "totals": {"extra": {}}}
        repair_price_in_opening_column(price_result)
        self.assertEqual(price_result["line_items"][0]["opening_qty"], 3)
        self.assertIsNone(price_result["line_items"][0]["receipts_qty"])
        self.assertEqual(price_result["line_items"][0]["extra"]["rate_mrp"], 48.5)

        phantom_rows = [_item(f"H{i}", 5, 99, 2, 3) for i in range(8)]
        phantom = {"line_items": phantom_rows, "totals": {"extra": {}}}
        repair_phantom_receipts(phantom)
        self.assertIsNone(phantom["line_items"][0]["receipts_qty"])
        self.assertEqual(phantom["line_items"][0]["extra"]["phantom_receipt"], 99)

        sparse_rows = [_item(f"K{i}", 10, 1, 4, 7) for i in range(9)]
        sparse_rows.append(_item("OFF", 10, 9, 1, 4))
        sparse = {
            "line_items": sparse_rows,
            "totals": {
                "extra": {
                    "stock_reconciliation_pass_count": 9,
                    "stock_reconciliation_fail_count": 1,
                }
            },
        }
        repair_sparse_identity_failures(sparse)
        self.assertEqual(sparse["line_items"][-1]["receipts_qty"], 0)
        self.assertNotEqual(sparse["line_items"][-1]["opening_qty"], 10)

    def test_leaked_name_and_missing_opening_still_calculate(self):
        leaked_items = []
        for i in range(8):
            leaked_items.append(_item(f"LIV {i} 4", 6, 0, 1, 5))
        leaked = {
            "line_items": leaked_items,
            "totals": {"opening_qty": 32, "receipts_qty": 48, "extra": {}},
        }
        repair_opening_leaked_into_name(leaked)
        self.assertEqual(leaked["line_items"][0]["opening_qty"], 4)
        self.assertEqual(leaked["line_items"][0]["product_name"], "LIV 0")

        missing_items = []
        for i in range(12):
            row = _item(f"M{i}", None, None, 3, 4)
            missing_items.append(row)
        missing = {
            "line_items": missing_items,
            "totals": {
                "extra": {
                    "stock_identity_kind": "opening_receipts_sales_closing",
                    "stock_reconciliation_pass_count": 12,
                    "stock_reconciliation_fail_count": 0,
                }
            },
        }
        repair_missing_opening_receipts(missing)
        self.assertEqual(missing["line_items"][0]["opening_qty"], 7)
        self.assertEqual(missing["line_items"][0]["receipts_qty"], 0)


class TestAnujaGuardedPaths(unittest.TestCase):
    def test_printed_total_is_kept_and_legacy_replace_still_exists(self):
        self.assertTrue(sales_qty_total_looks_like_money(264624.5, 3510))
        totals = {"sales_qty": 264624.5, "extra": {}}
        items = [_item("A", 1, 0, 10, 0), _item("B", 1, 0, 20, 0)]
        self.assertTrue(note_sales_qty_value_leak(totals, items))
        self.assertEqual(totals["sales_qty"], 264624.5)
        self.assertTrue(totals["extra"]["sales_qty_value_leak_candidate"]["would_replace"])
        legacy_replace_sales_qty_with_line_sum(totals, 30)
        self.assertEqual(totals["sales_qty"], 30)
        self.assertTrue(totals["extra"]["final_sales_qty_value_guard"])

    def test_printed_zero_is_not_an_absent_oric_cell(self):
        self.assertTrue(oric_cell_counts_as_absent_legacy(0))
        self.assertTrue(oric_cell_counts_as_absent_legacy(None))
        self.assertFalse(oric_cell_is_missing(0))
        self.assertFalse(oric_cell_is_missing(-35))
        self.assertTrue(oric_cell_is_missing(None))

    def test_header_htm_reads_printed_cells(self):
        from services.sales_statement_extractor import _parse_htm

        html = """
        <table>
          <tr><td>Product</td><td>Pack</td><td>Op</td><td>Purc</td><td>Sale</td><td>Sa val</td><td>Cl qty</td><td>Cl val</td></tr>
          <tr><td>LIV 52</td><td>100ML</td><td>4</td><td>1</td><td>2</td><td>50.5</td><td>3</td><td>70</td></tr>
          <tr><td>TAB 10</td><td>10</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          <tr><td></td><td>Total</td><td></td><td></td><td></td><td>50.5</td><td></td><td>70</td></tr>
        </table>
        """
        result = _parse_htm(html.encode(), "parakh.htm")
        self.assertTrue((result["totals"]["extra"] or {}).get("htm_header_aware"))
        liv = result["line_items"][0]
        self.assertEqual(liv["sales_qty"], 2.0)
        self.assertEqual(liv["sales_value"], 50.5)
        self.assertEqual(liv["opening_qty"], 4.0)
        self.assertEqual(result["line_items"][1]["product_name"], "TAB 10")
        self.assertEqual(result["line_items"][1]["sales_qty"], 0.0)

    def test_division_banner_prompt_lists_zeal_names(self):
        from services.sales_statement_extractor import _SSA_ORIC_QTY_ONLY_VISION_PROMPT

        text = _SSA_ORIC_QTY_ONLY_VISION_PROMPT
        self.assertIn("HIMALAYA-ZEAL", text)
        self.assertIn("068 HIMALAYA ZEAL DIV", text)

    def test_url_login_has_no_stored_password(self):
        from app import statement_url_login_credentials

        self.assertIsNone(
            statement_url_login_credentials("https://himalaya.globalspace.in/file.pdf")
        )

    def test_download_posts_login_only_when_credentials_are_passed(self):
        import asyncio
        from app import download_statement_url

        class _Resp:
            def __init__(self, text="", content=b"%PDF", content_type="application/pdf", status=200):
                self.text = text
                self.content = content
                self.headers = {"content-type": content_type}
                self.status_code = status

            def raise_for_status(self):
                return None

        client = AsyncMock()
        client.get = AsyncMock(side_effect=[
            _Resp(text='<input name="_token" value="tok">'),
            _Resp(),
        ])
        client.post = AsyncMock(return_value=_Resp(text="ok"))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)

        with patch("httpx.AsyncClient", return_value=client):
            upload = asyncio.run(download_statement_url(
                "https://himalaya.globalspace.in/files/stmt.pdf",
                credentials={"login_name": "tester", "password": "secret"},
            ))
        self.assertEqual(upload.filename, "stmt.pdf")
        posted = client.post.call_args.kwargs["data"]
        self.assertEqual(posted["login_name"], "tester")
        self.assertEqual(posted["password"], "secret")
        self.assertEqual(posted["_token"], "tok")
        self.assertEqual(posted["timezone"], "Asia/Kolkata")


class TestNewSahilAnujaRepairsStayCandidates(unittest.TestCase):
    def test_missing_totals_sum_is_candidate_only(self):
        from services.stock_native_resolver import repair_estimate_sales_value

        items = [_item(f"P{i}", 5, 0, 2, 3, sales_value=100.0) for i in range(6)]
        result = {"line_items": items, "totals": {"sales_qty": 0, "sales_value": 0, "extra": {}}}
        isolated = repair_totals_from_line_items({
            "line_items": [dict(it) for it in items],
            "totals": {"sales_qty": 0, "sales_value": 0, "extra": {}},
        })
        self.assertEqual(isolated["totals"]["sales_qty"], 12)
        self.assertEqual(isolated["totals"]["sales_value"], 600)
        kept = apply_sahil_identity_repairs(result)
        self.assertEqual(kept["totals"]["sales_qty"], 0)
        self.assertEqual(kept["totals"]["sales_value"], 0)
        notes = (kept["totals"].get("extra") or {}).get("sahil_repair_total_candidates") or []
        self.assertTrue(any(n.get("source") == "repair_totals_from_line_items" for n in notes))
        self.assertTrue(callable(repair_estimate_sales_value))

    def test_jindutt_identity_does_not_overwrite_printed_sales(self):
        from services.sales_statement_extractor import (
            _note_op_stk_identity_sales_qty,
            _op_stk_identity_sales_write_enabled,
            _repair_op_stk_identity_sales_qty,
        )

        self.assertFalse(_op_stk_identity_sales_write_enabled())
        items = []
        for i in range(6):
            items.append({
                "product_name": f"SKU {i}",
                "opening_qty": 10,
                "receipts_qty": 0,
                "sales_qty": 1,
                "closing_qty": 4,
                "extra": {},
            })
        result = {"filename": "j.pdf", "line_items": items, "totals": {"extra": {}}}
        isolated = _repair_op_stk_identity_sales_qty({
            "filename": "j.pdf",
            "line_items": [dict(it) for it in items],
            "totals": {"extra": {}},
        })
        self.assertEqual(isolated["line_items"][0]["sales_qty"], 6)
        kept = _note_op_stk_identity_sales_qty(result)
        self.assertEqual(kept["line_items"][0]["sales_qty"], 1)
        cands = kept["line_items"][0]["extra"]["candidates"]
        self.assertEqual(cands[0]["source"], "op_stk_identity_sales")
        self.assertEqual(cands[0]["fields"]["sales_qty"], 6)

    def test_primary_closing_decimal_swap_exchanges_printed_tokens(self):
        from services.stock_vision_table import (
            _repair_cells_primary_closing_decimal_swap,
        )

        columns = [
            {"col_index": 0, "canonical": "opening_qty", "header_text": "Opening"},
            {"col_index": 1, "canonical": "purchase_qty", "header_text": "Primary"},
            {"col_index": 2, "canonical": "closing_qty", "header_text": "Closing"},
            {"col_index": 3, "canonical": "rate", "header_text": "Secondaryrate"},
        ]
        out, _width = _repair_cells_primary_closing_decimal_swap(
            ["38", "30", "0.00", "176.51"], columns, 4
        )
        self.assertEqual(out[:3], ["38", "0.00", "30"])
        blank, _width = _repair_cells_primary_closing_decimal_swap(
            ["38", "30", None, "176.51"], columns, 4
        )
        self.assertEqual(blank[1], "30")
        self.assertIsNone(blank[2])

    def test_zl_derived_sales_writer_stays_off(self):
        from services.stock_vision_table import (
            _repair_zl_item_primary_holds_closing,
            _zl_opening_primary_closing_rate_value_enabled,
        )

        self.assertFalse(_zl_opening_primary_closing_rate_value_enabled())
        item = {
            "opening_qty": 38,
            "receipts_qty": 30,
            "closing_qty": 0,
            "extra": {},
        }
        self.assertTrue(_repair_zl_item_primary_holds_closing(item))
        self.assertEqual(item["closing_qty"], 30)
        self.assertEqual(item["receipts_qty"], 0)


if __name__ == "__main__":
    unittest.main()
