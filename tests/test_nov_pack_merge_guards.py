"""Sanity guards added before the origin/dilip merge push.

Each test pins one regression found when comparing local dilip with origin/dilip:
- product-wise "liquidation" statements: the "N Days" figure (incl. the 9999 sentinel)
  and the rupee stock amount are not quantities (statements 25983, 42912, 23284).
- chrome rows: "Rs.", "... Bills:", "Software @Vendor" are not products (35799,
  HIMAYA_oct26.XLS, 41345).
- a single product row never holds >= 1,000,000 units (phone numbers / codes).
- a rupee amount in the closing quantity column is left null.
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("ENABLE_EXTRACTION_CACHE", "false")
os.environ.setdefault("ENABLE_GEMINI_EXTRACTION_FALLBACK", "false")

import fitz  # noqa: E402

from services import sales_statement_extractor as sse  # noqa: E402


def _liquidation_pdf(days_values, with_days=True):
    """Synthetic 'Product wise stock statement' with a Liquidation (N Days) column."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    def put(x, y, text):
        page.insert_text((x, y + 8), text, fontsize=6)

    put(0, 20, "TEST STOCKIST, CITY")
    put(0, 33, "Product wise stock statement from 01/10/2026 to 31/10/2026")
    put(510, 46, "Closing")
    put(270, 47, "Goods")
    put(395, 47, "Stocks")
    for x, label in (
        (0, "Product"), (28, "Name"), (113, "Packing"), (146, "Opening"),
        (181, "Receipt"), (226, "Issues"), (249, "Repl."), (270, "Issue"),
        (293, "Closing"), (322, "Sh.Exp"), (352, "Liqudation"), (399, "from"),
        (510, "amount"),
    ):
        put(x, 58, label)
    put(0, 74, "HIMALAYA (OTX)")
    y = 87
    expected = []
    for i, days in enumerate(days_values):
        opening, issue = 40 + i, 10 + i
        put(0, y, f"{chr(65 + i)}CTARIL {chr(65 + i)} TAB")
        put(113, y, "60S")
        put(168, y, str(opening))
        put(240, y, str(issue))
        put(313, y, str(opening - issue))
        if with_days:
            put(372 - 3.4 * len(str(days)), y + 1, str(days))
            put(376, y + 1, "Days")
            put(392, y + 1, "28/07/2026")
        put(506, y, f"{(i + 1) * 1234.56:,.2f}")
        expected.append((opening, issue, opening - issue))
        y += 13
    return doc, expected


class ProductWiseLiquidationDaysTests(unittest.TestCase):
    def test_days_and_amount_are_not_quantities(self):
        doc, expected = _liquidation_pdf([9999, 17, 240, 9999])
        result = sse._parse_product_wise_qty_only_stock_statement(doc, "t.pdf")
        self.assertIsNotNone(result)
        items = result["line_items"]
        self.assertEqual(len(items), 4)
        for item, (opening, issue, closing) in zip(items, expected):
            self.assertEqual(item["opening_qty"], float(opening))
            self.assertEqual(item["sales_qty"], float(issue))
            self.assertEqual(item["closing_qty"], float(closing))
            self.assertNotEqual(item["sales_qty"], 9999.0)

    def test_statement_without_days_rows_does_not_engage_the_guard(self):
        # Fewer than 3 "N Days dd/mm/yyyy" rows: the skip logic must stay off, so the
        # amount column is handled exactly as before this change.
        doc, _ = _liquidation_pdf([9999, 17, 240, 9999], with_days=False)
        text = doc[0].get_text("text")
        self.assertNotIn("Days", text)
        result = sse._parse_product_wise_qty_only_stock_statement(doc, "t.pdf")
        self.assertTrue(result is None or isinstance(result.get("line_items"), list))


class ChromeNameTests(unittest.TestCase):
    def test_label_only_names_are_chrome(self):
        for name in ("Rs.", "Rs", "STYPLON TAB Bills:", "Total", "Qty:", "Software @BlueFox Systems"):
            self.assertTrue(sse._is_footer_chrome_product_name(name), name)

    def test_real_products_are_kept(self):
        for name in ("LIV 52 TAB", "TOTAL CARE SOAP", "RS PLUS CAPS", "BILLS CREAM 50G", "HIMCOLIN GEL"):
            self.assertFalse(sse._is_footer_chrome_product_name(name), name)

    def test_final_filter_drops_rs_rows(self):
        result = sse.empty_result("x.xls", "xls")
        result["line_items"] = [
            {"product_name": "LIV 52 TAB", "opening_qty": 5.0, "closing_qty": 5.0},
            {"product_name": "Rs.", "opening_qty": 1025971.0, "closing_qty": 1025971.0},
        ]
        out = sse._drop_footer_chrome_line_items(result)
        self.assertEqual([i["product_name"] for i in out["line_items"]], ["LIV 52 TAB"])


class AbsurdQuantityTests(unittest.TestCase):
    def test_phone_number_like_qty_is_rejected_not_zeroed(self):
        result = sse.empty_result("x.pdf", "pdf")
        result["line_items"] = [
            {"product_name": "STYPLON TAB", "opening_qty": 48.0, "receipts_qty": 0.0,
             "sales_qty": 5016116168.0, "closing_qty": 5333.0},
            {"product_name": "LIV 52 TAB", "opening_qty": 20.0, "receipts_qty": 0.0,
             "sales_qty": 5.0, "closing_qty": 15.0},
        ]
        out = sse._drop_footer_chrome_line_items(result)
        first, second = out["line_items"]
        self.assertIsNone(first["sales_qty"])
        self.assertEqual(first["opening_qty"], 48.0)
        self.assertEqual(second["sales_qty"], 5.0)
        self.assertEqual(out["totals"]["extra"]["absurd_qty_rejected"], 1)

    def test_normal_quantities_are_untouched(self):
        result = sse.empty_result("x.pdf", "pdf")
        result["line_items"] = [
            {"product_name": "A", "opening_qty": 999999.0, "sales_qty": 10.0, "closing_qty": 999989.0},
        ]
        out = sse._reject_absurd_line_quantities(result)
        self.assertEqual(out["line_items"][0]["opening_qty"], 999999.0)


class AmountInClosingQtyTests(unittest.TestCase):
    def _result(self, rows):
        result = sse.empty_result("x.pdf", "pdf")
        result["line_items"] = [
            {"product_name": f"P{i}", "opening_qty": o, "receipts_qty": r,
             "sales_qty": s, "closing_qty": c}
            for i, (o, r, s, c) in enumerate(rows)
        ]
        return result

    def test_rupee_amounts_in_closing_are_nulled(self):
        rows = [(10.0, 0.0, 3.0, 4139.47), (5.0, 0.0, 1.0, 3842.24), (8.0, 0.0, 2.0, 6367.7),
                (1.0, 0.0, 0.0, 65.49), (2.0, 0.0, 1.0, 1227.8), (4.0, 0.0, 4.0, 0.0)]
        out = sse._reject_amount_in_closing_qty(self._result(rows))
        closings = [i["closing_qty"] for i in out["line_items"]]
        self.assertEqual(closings[:5], [None] * 5)
        self.assertEqual(closings[5], 0.0)
        self.assertEqual(out["totals"]["extra"]["closing_qty_amount_rejected"], 5)

    def test_balanced_decimal_quantities_are_untouched(self):
        # Fractional quantities that balance (kg packs): not an amount column.
        rows = [(10.5, 0.0, 3.5, 7.0), (5.5, 1.0, 1.5, 5.0), (8.0, 0.0, 2.5, 5.5),
                (1.5, 0.0, 0.5, 1.0), (2.5, 0.0, 1.0, 1.5)]
        before = [dict(i) for i in self._result(rows)["line_items"]]
        out = sse._reject_amount_in_closing_qty(self._result(rows))
        self.assertEqual(out["line_items"], before)

    def test_fewer_than_five_rows_untouched(self):
        rows = [(10.0, 0.0, 3.0, 4139.47), (5.0, 0.0, 1.0, 3842.24)]
        out = sse._reject_amount_in_closing_qty(self._result(rows))
        self.assertEqual(out["line_items"][0]["closing_qty"], 4139.47)


if __name__ == "__main__":
    unittest.main()
