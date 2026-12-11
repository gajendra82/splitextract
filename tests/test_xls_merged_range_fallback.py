"""BIFF merged-range retry runs only when a header emitted no products."""
from __future__ import annotations

import unittest
import zipfile
from pathlib import Path

from services.sales_statement_extractor import _parse_xls

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "himalya9_marg_qty_value_rate.xls"
)
PACK = Path("/root/extraction_issues/fix_pack/extraction_fix_pack")


def _load_28006():
    if not PACK.is_dir():
        return None, None
    for zip_path in sorted(PACK.glob("*.zip")):
        with zipfile.ZipFile(zip_path) as archive:
            for name in archive.namelist():
                if name.startswith("28006_") and not name.endswith(".json"):
                    return name, archive.read(name)
    return None, None


class XlsMergedRangeFallbackTests(unittest.TestCase):
    def test_existing_parse_does_not_use_the_fallback(self):
        raw = FIXTURE.read_bytes()
        result = _parse_xls(raw, FIXTURE.name, ".xls")
        self.assertGreater(len(result.get("line_items") or []), 0)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertNotIn("xls_merged_range_fallback", extra)

    @unittest.skipUnless(_load_28006()[1], "statement 28006 is not in the fix pack")
    def test_28006_merged_item_header_emits_products(self):
        name, raw = _load_28006()
        result = _parse_xls(raw, name, ".xls")
        items = result.get("line_items") or []
        self.assertGreater(len(items), 0)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertTrue(extra.get("xls_merged_range_fallback"))
        drops = [
            item
            for item in items
            if "BONNISAN" in str(item.get("product_name") or "").upper()
            and "DROP" in str(item.get("product_name") or "").upper()
        ]
        self.assertTrue(drops)
        row = drops[0]
        self.assertEqual(row.get("opening_qty"), 2)
        self.assertEqual(row.get("receipts_qty") or row.get("purchase_qty"), 50)
        self.assertEqual(row.get("sales_qty"), 2)
        self.assertEqual(row.get("closing_qty"), 50)

    def test_header_with_no_products_retries_formatting_and_keeps_printed_qty(self):
        from unittest.mock import patch

        calls = []
        header = ["Product", "Opening", "Receipt", "Sales", "Closing"]
        blank = [("Sheet1", [header], [[None] * 5], False)]
        printed = [
            (
                "Sheet1",
                [header, ["BONNISAN DROPS", 2, 50, 7, 50]],
                [[None] * 5, [None] * 5],
                False,
            )
        ]

        def fake(_file_bytes, _ext, formatting_info=False):
            calls.append(bool(formatting_info))
            return printed if formatting_info else blank

        ole = b"\xd0\xcf\x11\xe0" + b"\x00" * 32
        with patch(
            "services.sales_statement_extractor._xls_iter_sheets", fake
        ):
            result = _parse_xls(ole, "merged.xls", ".xls")
        self.assertEqual(calls, [False, True])
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertTrue(extra.get("xls_merged_range_fallback"))
        row = result["line_items"][0]
        self.assertEqual(row.get("product_name"), "BONNISAN DROPS")
        self.assertEqual(row.get("opening_qty"), 2)
        self.assertEqual(row.get("receipts_qty") or row.get("purchase_qty"), 50)
        self.assertEqual(row.get("sales_qty"), 7)
        self.assertEqual(row.get("closing_qty"), 50)

    def test_workbook_that_already_has_products_does_not_retry(self):
        from unittest.mock import patch

        calls = []
        header = ["Product", "Opening", "Receipt", "Sales", "Closing"]
        printed = [
            (
                "Sheet1",
                [header, ["LIV 52", 4, 1, 3, 2]],
                [[None] * 5, [None] * 5],
                False,
            )
        ]

        def fake(_file_bytes, _ext, formatting_info=False):
            calls.append(bool(formatting_info))
            return printed

        ole = b"\xd0\xcf\x11\xe0" + b"\x00" * 32
        with patch(
            "services.sales_statement_extractor._xls_iter_sheets", fake
        ):
            result = _parse_xls(ole, "plain.xls", ".xls")
        self.assertEqual(calls, [False])
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertNotIn("xls_merged_range_fallback", extra)
        row = result["line_items"][0]
        self.assertEqual(row.get("sales_qty"), 3)
        self.assertEqual(row.get("closing_qty"), 2)
