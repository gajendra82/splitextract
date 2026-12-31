"""Printed Cl Qty / Cl Val cells move by header index, not by magnitude."""

import unittest

from services.stock_vision_table import (
    _apply_printed_clqty_clval_header_reslot,
    _apply_qty_payload_to_item,
    _peel_pack_rate_total_absorbed_into_last_sku,
    _repair_sales_value_parked_in_closing,
    _reslot_printed_clqty_clval_from_headers,
    _stamp_physical_header_provenance,
)


def _item(**kwargs):
    extra = kwargs.pop("extra", {})
    row = {
        "product_name": "AMOX",
        "opening_qty": 20.0,
        "receipts_qty": 2.0,
        "sales_qty": 9.0,
        "sales_value": 12.0,
        "closing_qty": 2400.0,
        "closing_value": None,
        "extra": extra,
    }
    row.update(kwargs)
    return row


_MEDEECO_MAP = [
    {"col_index": 0, "header_text": "Product", "canonical": "product_name"},
    {"col_index": 1, "header_text": "Op", "canonical": "opening_qty"},
    {"col_index": 2, "header_text": "Purc", "canonical": "receipts_qty"},
    {"col_index": 3, "header_text": "Sale", "canonical": "sales_qty"},
    {"col_index": 4, "header_text": "WSale", "canonical": "sales_qty"},
    {"col_index": 5, "header_text": "Sep Sa", "canonical": "ignore"},
    {"col_index": 6, "header_text": "Aug Sa", "canonical": "ignore"},
    {"col_index": 7, "header_text": "Sa Val", "canonical": "sales_value"},
    {"col_index": 8, "header_text": "Cl Qty", "canonical": "sales_value"},
    {"col_index": 9, "header_text": "Cl Val", "canonical": "closing_qty"},
]


class ClQtyClValHeaderReslotTests(unittest.TestCase):
    def test_shifted_clqty_clval_headers_move_printed_closing_only(self):
        item = _item(
            extra={
                "physical_cells": {
                    "3": "4",
                    "4": "9",
                    "7": "100.50",
                    "8": "12",
                    "9": "2400.00",
                }
            }
        )
        _stamp_physical_header_provenance(item, _MEDEECO_MAP)
        result = {
            "line_items": [item],
            "totals": {"extra": {"column_map": _MEDEECO_MAP}},
        }
        self.assertEqual(_apply_printed_clqty_clval_header_reslot(result), 1)
        self.assertEqual(item["closing_qty"], 12.0)
        self.assertEqual(item["closing_value"], 2400.0)
        self.assertEqual(item["sales_qty"], 9.0)
        self.assertEqual(item["sales_value"], 12.0)
        raw = item["extra"]["clqty_header_reslot_raw"]
        self.assertEqual(raw["closing_qty"], 2400.0)
        self.assertEqual(raw["sales_qty"], 9.0)
        self.assertEqual(raw["sales_value"], 12.0)
        candidates = item["extra"]["candidates"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["source"], "clqty_header_reslot")
        self.assertEqual(candidates[0]["fields"]["sales_qty"], 10.0)
        self.assertEqual(item["sales_qty"], 9.0)

    def test_large_closing_without_cl_headers_is_unchanged(self):
        item = _item(
            opening_qty=10.0,
            closing_qty=80000.0,
            sales_qty=4.0,
            sales_value=500.0,
            extra={"physical_cells": {"2": "4", "3": "80000"}},
        )
        column_map = [
            {"col_index": 0, "header_text": "Opening", "canonical": "opening_qty"},
            {"col_index": 1, "header_text": "Purchase", "canonical": "receipts_qty"},
            {"col_index": 2, "header_text": "Sales", "canonical": "sales_qty"},
            {"col_index": 3, "header_text": "Closing", "canonical": "closing_qty"},
        ]
        _stamp_physical_header_provenance(item, column_map)
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(item, column_map))
        self.assertEqual(item["closing_qty"], 80000.0)
        self.assertEqual(item["sales_qty"], 4.0)
        self.assertEqual(item["sales_value"], 500.0)
        self.assertNotIn("candidates", item["extra"])

    def test_similar_magnitudes_with_other_headers_are_unchanged(self):
        item = _item(
            sales_qty=3.0,
            sales_value=80.0,
            closing_qty=9000.0,
            closing_value=40.0,
            extra={"physical_cells": {"1": "80", "2": "9000", "3": "40"}},
        )
        column_map = [
            {"col_index": 0, "header_text": "Sale", "canonical": "sales_qty"},
            {"col_index": 1, "header_text": "Sales Value", "canonical": "sales_value"},
            {"col_index": 2, "header_text": "Closing", "canonical": "closing_qty"},
            {"col_index": 3, "header_text": "Rate", "canonical": "rate"},
        ]
        _stamp_physical_header_provenance(item, column_map)
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(item, column_map))
        self.assertEqual(item["sales_qty"], 3.0)
        self.assertEqual(item["sales_value"], 80.0)
        self.assertEqual(item["closing_qty"], 9000.0)
        self.assertEqual(item["closing_value"], 40.0)

    def test_missing_or_ambiguous_headers_do_not_change_values(self):
        item = _item(extra={"physical_cells": {"8": "12", "9": "2400"}})
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(item, []))
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(item, None))
        ambiguous = list(_MEDEECO_MAP) + [
            {"col_index": 10, "header_text": "Cl Qty", "canonical": "closing_qty"},
        ]
        _stamp_physical_header_provenance(item, ambiguous)
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(item, ambiguous))
        self.assertEqual(item["closing_qty"], 2400.0)
        self.assertEqual(item["sales_qty"], 9.0)
        self.assertEqual(item["sales_value"], 12.0)
        self.assertNotIn("clqty_header_reslot_raw", item["extra"])

    def test_groupwise_closing_repair_is_not_reversed(self):
        """Cl.Stock holds sales money and ClValue holds the closing qty.

        The Group Wise field repair must survive the later header reslot.
        The reversed state (closing_qty 5000.5, closing_value 8) is the defect.
        """
        item = {
            "product_name": "LIV",
            "opening_qty": 10.0,
            "receipts_qty": 0.0,
            "sales_qty": 2.0,
            "sales_value": None,
            "closing_qty": 5000.5,
            "closing_value": 8.0,
            "extra": {
                "field_source": {
                    "sales_value": "missing",
                    "closing_qty": "printed",
                    "closing_value": "printed",
                },
                "physical_cells": {"6": "5000.50", "7": "8"},
            },
        }
        column_map = [
            {"col_index": 6, "header_text": "Cl.Stock", "canonical": "closing_qty"},
            {"col_index": 7, "header_text": "ClValue", "canonical": "closing_value"},
        ]
        _stamp_physical_header_provenance(item, column_map)
        self.assertTrue(_repair_sales_value_parked_in_closing(item))
        self.assertEqual(item["sales_value"], 5000.5)
        self.assertEqual(item["closing_qty"], 8.0)
        self.assertIsNone(item["closing_value"])
        result = {
            "line_items": [item],
            "totals": {"extra": {"column_map": column_map}},
        }
        _apply_printed_clqty_clval_header_reslot(result)
        self.assertEqual(item["sales_qty"], 2.0)
        self.assertEqual(item["sales_value"], 5000.5)
        self.assertEqual(item["closing_qty"], 8.0)
        self.assertIsNone(item["closing_value"])

    def test_statement_without_column_map_is_skipped(self):
        item = _item()
        result = {"line_items": [item], "totals": {"extra": {}}}
        self.assertEqual(_apply_printed_clqty_clval_header_reslot(result), 0)
        self.assertEqual(item["sales_qty"], 9.0)
        self.assertEqual(item["sales_value"], 12.0)
        self.assertEqual(item["closing_qty"], 2400.0)

    def test_blank_and_malformed_cells_fail_closed(self):
        blank = _item(extra={"physical_cells": {"8": "", "9": "2400"}})
        _stamp_physical_header_provenance(blank, _MEDEECO_MAP)
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(blank, _MEDEECO_MAP))
        malformed = _item(extra={"physical_cells": {"8": "12", "9": "n/a"}})
        _stamp_physical_header_provenance(malformed, _MEDEECO_MAP)
        self.assertFalse(
            _reslot_printed_clqty_clval_from_headers(malformed, _MEDEECO_MAP)
        )
        self.assertEqual(blank["sales_qty"], 9.0)
        self.assertEqual(blank["sales_value"], 12.0)
        self.assertEqual(malformed["closing_qty"], 2400.0)
        self.assertEqual(malformed["sales_value"], 12.0)

    def test_banner_reattach_invalidates_old_indexes(self):
        item = _item(
            extra={"physical_cells": {"8": "12", "9": "2400.00"}},
        )
        _stamp_physical_header_provenance(item, _MEDEECO_MAP)
        payload = {
            "packing": "10S",
            "opening_qty": 20.0,
            "receipts_qty": 2.0,
            "sales_qty": 9.0,
            "closing_qty": 2400.0,
            "sales_value": 12.0,
            "closing_value": None,
            "physical_cells": {
                "0": "AMOX",
                "1": "10S",
                "2": "20",
                "3": "2",
                "4": "9",
                "5": "2400",
            },
            "field_source": {},
            "vision_raw_cells": [],
        }
        self.assertTrue(_apply_qty_payload_to_item(item, payload))
        self.assertFalse(item["extra"]["physical_header_provenance"]["valid"])
        item["closing_qty"] = 2400.0
        item["closing_value"] = None
        item["sales_qty"] = 9.0
        item["sales_value"] = 12.0
        self.assertFalse(_reslot_printed_clqty_clval_from_headers(item, _MEDEECO_MAP))
        self.assertEqual(item["closing_qty"], 2400.0)
        self.assertEqual(item["sales_qty"], 9.0)
        self.assertEqual(item["sales_value"], 12.0)

    def test_reread_row_uses_its_own_header_map(self):
        statement_map = [
            {"col_index": 1, "header_text": "Closing", "canonical": "closing_qty"},
        ]
        reread = _item(extra={"physical_cells": {"8": "12", "9": "2400"}})
        _stamp_physical_header_provenance(reread, _MEDEECO_MAP)
        result = {
            "line_items": [reread],
            "totals": {"extra": {"column_map": statement_map}},
        }
        self.assertEqual(_apply_printed_clqty_clval_header_reslot(result), 1)
        self.assertEqual(reread["closing_qty"], 12.0)
        self.assertEqual(reread["closing_value"], 2400.0)
        self.assertEqual(reread["sales_qty"], 9.0)
        self.assertEqual(reread["sales_value"], 12.0)

    def test_other_table_map_is_not_applied_to_incompatible_row(self):
        other_map = [
            {"col_index": 8, "header_text": "Rate", "canonical": "rate"},
            {"col_index": 9, "header_text": "Amount", "canonical": "sales_value"},
        ]
        compatible = _item(
            product_name="AMOX",
            extra={"physical_cells": {"8": "12", "9": "2400"}},
        )
        incompatible = _item(
            product_name="BEE",
            closing_qty=50.0,
            closing_value=60.0,
            sales_qty=3.0,
            sales_value=70.0,
            extra={"physical_cells": {"8": "12", "9": "2400"}},
        )
        _stamp_physical_header_provenance(compatible, _MEDEECO_MAP)
        _stamp_physical_header_provenance(incompatible, other_map)
        result = {
            "line_items": [compatible, incompatible],
            "totals": {"extra": {"column_map": _MEDEECO_MAP}},
        }
        self.assertEqual(_apply_printed_clqty_clval_header_reslot(result), 1)
        self.assertEqual(compatible["closing_qty"], 12.0)
        self.assertEqual(incompatible["closing_qty"], 50.0)
        self.assertEqual(incompatible["closing_value"], 60.0)
        self.assertEqual(incompatible["sales_qty"], 3.0)
        self.assertEqual(incompatible["sales_value"], 70.0)

    def test_pack_rate_peel_does_not_reuse_scrubbed_cells(self):
        rows = []
        for i in range(7):
            rows.append(
                {
                    "product_name": f"P{i}",
                    "opening_qty": 1.0,
                    "receipts_qty": 0.0,
                    "sales_qty": 0.0,
                    "closing_qty": 1.0,
                    "extra": {"vision_raw_cells": ["1"]},
                }
            )
        last = _item(
            product_name="LAST",
            opening_qty=59400.0,
            receipts_qty=100.0,
            sales_qty=200.0,
            closing_qty=59300.0,
            closing_value=None,
            sales_value=12.0,
            extra={
                "physical_cells": {"8": "12", "9": "800"},
                "vision_raw_cells": ["59400", "100", "200", "59300"],
            },
        )
        _stamp_physical_header_provenance(last, _MEDEECO_MAP)
        rows.append(last)
        peeled, _total = _peel_pack_rate_total_absorbed_into_last_sku(rows)
        cleared = peeled[-1]
        self.assertFalse(cleared["extra"]["physical_header_provenance"]["valid"])
        cleared["closing_qty"] = 59300.0
        cleared["closing_value"] = None
        cleared["sales_qty"] = 200.0
        cleared["sales_value"] = 12.0
        self.assertFalse(
            _reslot_printed_clqty_clval_from_headers(cleared, _MEDEECO_MAP)
        )
        self.assertEqual(cleared["closing_qty"], 59300.0)
        self.assertEqual(cleared["sales_qty"], 200.0)
        self.assertEqual(cleared["sales_value"], 12.0)


if __name__ == "__main__":
    unittest.main()
