"""totals_mismatch: informational flag, printed TOTAL row vs column sums (#42143).

User decision 2026-12-23: a NEW separate flag; source_verified and every
existing status stay as they are.
"""
import copy
import unittest

from services.sales_statement_extractor import _printed_total_mismatch_flag


def _row(name, o, r, s, c, sv=0.0, cv=0.0):
    return {"product_name": name, "opening_qty": o, "receipts_qty": r, "sales_qty": s,
            "closing_qty": c, "sales_value": sv, "closing_value": cv}


def _result(rows, printed, **extra):
    e = {"printed_total_row": printed, "validation_result": "source_verified"}
    e.update(extra)
    return {"line_items": rows, "totals": {"sales_value": printed.get("sales_value"), "extra": e}}


ROWS = [_row("A", 10, 5, 3, 12, 300.0, 1200.0), _row("B", 4, 0, 4, 0, 80.0, 0.0)]
PRINTED = {"opening_qty": 14, "receipts_qty": 5, "sales_qty": 7, "closing_qty": 12,
           "sales_value": 380.0, "closing_value": 1200.0}


class TotalsMismatchFlagTest(unittest.TestCase):
    def test_matching_columns_flag_false(self):
        r = _printed_total_mismatch_flag(_result(copy.deepcopy(ROWS), dict(PRINTED)), "t")
        e = r["totals"]["extra"]
        self.assertIs(e["totals_mismatch"], False)
        self.assertEqual(e["totals_mismatch_detail"]["mismatches"], {})

    def test_shifted_rows_flag_true_with_differences(self):
        rows = copy.deepcopy(ROWS)
        rows[1]["sales_qty"] = 40
        r = _printed_total_mismatch_flag(_result(rows, dict(PRINTED)), "t")
        e = r["totals"]["extra"]
        self.assertIs(e["totals_mismatch"], True)
        self.assertEqual(e["totals_mismatch_detail"]["mismatches"]["sales_qty"],
                         {"printed": 7.0, "columns": 43.0, "diff": 36.0})

    def test_nothing_else_changes(self):
        res = _result(copy.deepcopy(ROWS), dict(PRINTED, sales_qty=99))
        before = copy.deepcopy(res)
        _printed_total_mismatch_flag(res, "t")
        e = res["totals"]["extra"]
        self.assertEqual(e["validation_result"], "source_verified")
        e.pop("totals_mismatch")
        e.pop("totals_mismatch_detail")
        self.assertEqual(res, before)

    def test_no_printed_total_row_no_flag(self):
        res = {"line_items": copy.deepcopy(ROWS), "totals": {"extra": {}}}
        _printed_total_mismatch_flag(res, "t")
        self.assertNotIn("totals_mismatch", res["totals"]["extra"])

    def test_qty_only_rows_skip_money(self):
        rows = [_row("A", 10, 5, 3, 12), _row("B", 4, 0, 4, 0)]
        r = _printed_total_mismatch_flag(_result(rows, dict(PRINTED)), "t")
        d = r["totals"]["extra"]["totals_mismatch_detail"]
        self.assertNotIn("sales_value", d["compared_fields"])
        self.assertIs(r["totals"]["extra"]["totals_mismatch"], False)

    def test_total_labelled_row_excluded(self):
        rows = copy.deepcopy(ROWS) + [_row("TOTAL", 14, 5, 7, 12, 380.0, 1200.0)]
        r = _printed_total_mismatch_flag(_result(rows, dict(PRINTED)), "t")
        self.assertIs(r["totals"]["extra"]["totals_mismatch"], False)

    def test_pair_grid_remap_total_used(self):
        res = _result(copy.deepcopy(ROWS), {"sales_qty": 5, "sales_value": 1.0},
                      letter_header_pair_grid_remap={"total_row": [14, 0, 5, 0, 7, 380.0, 12, 1200.0]})
        _printed_total_mismatch_flag(res, "t")
        d = res["totals"]["extra"]["totals_mismatch_detail"]
        self.assertEqual(d["source"], "letter_header_pair_grid_remap")
        self.assertIs(res["totals"]["extra"]["totals_mismatch"], False)


if __name__ == "__main__":
    unittest.main()
