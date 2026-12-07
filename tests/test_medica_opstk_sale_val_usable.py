"""Medica OPSTK|SALE|SALE VAL usable gate + empty-OCR SSA dump skip."""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch

from services.sales_statement_extractor import (
    _medica_red_header_plausible,
    _medica_result_looks_usable,
    _ssa_dump_portrait_noise_candidate,
    _ssa_dump_result_looks_like_oric_qty_value,
    _ssa_dump_result_missing_sale_value,
)


def _row(
    opening: float,
    receipts: float,
    sales: float,
    closing: float,
    *,
    sales_value: float = 0.0,
) -> dict:
    return {
        "product_name": "SKU",
        "opening_qty": opening,
        "receipts_qty": receipts,
        "sales_qty": sales,
        "sales_value": sales_value,
        "closing_qty": closing,
        "closing_value": closing * 100.0,
    }


def _orange_header_jpeg_bytes() -> bytes:
    """Wide orange Excel header band over white body (OPSTK|SALE VAL family)."""
    from PIL import Image

    img = Image.new("RGB", (400, 300), "white")
    # Orange table header spanning most of the width.
    for y in range(40, 58):
        for x in range(20, 380):
            img.putpixel((x, y), (220, 120, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class TestMedicaSaleValUsable(unittest.TestCase):
    def test_rejects_when_sale_and_sale_val_dropped(self):
        # Printed SALE implied by open+purch-closing, but both sales fields 0.
        items = [
            _row(9, 0, 0, 7),
            _row(38, 0, 0, 37),
            _row(7, 50, 0, 49),
            _row(14, 0, 0, 9),
            _row(9, 100, 0, 83),
            _row(28, 50, 0, 74),
            _row(36, 0, 0, 26),
            _row(70, 210, 0, 197),
        ]
        result = {"line_items": items}
        self.assertFalse(_medica_result_looks_usable(result))

    def test_accepts_when_sale_and_sale_val_present(self):
        items = [
            _row(9, 0, 2, 7, sales_value=470),
            _row(38, 0, 1, 37, sales_value=186),
            _row(7, 50, 8, 49, sales_value=1018),
            _row(14, 0, 5, 9, sales_value=582),
            _row(9, 100, 16, 83, sales_value=2896),
            _row(28, 50, 4, 74, sales_value=834),
        ]
        result = {"line_items": items}
        self.assertTrue(_medica_result_looks_usable(result))

    def test_portrait_noise_skips_medica_red_header_on_empty_peek(self):
        with patch(
            "services.sales_statement_extractor._medica_red_header_plausible",
            return_value=True,
        ):
            self.assertFalse(
                _ssa_dump_portrait_noise_candidate(b"fake-jpeg-bytes", "")
            )

    def test_orange_excel_header_band_is_plausible(self):
        self.assertTrue(_medica_red_header_plausible(_orange_header_jpeg_bytes()))

    def test_ssa_dump_missing_sale_value_rejects_oric_lock(self):
        items = [
            {
                "sales_qty": 7,
                "sales_value": 0,
                "closing_value": 0,
                "extra": {"opening_value": 1554},
            },
            {
                "sales_qty": 31,
                "sales_value": 0,
                "closing_value": 0,
                "extra": {"opening_value": 149},
            },
            {
                "sales_qty": 5,
                "sales_value": 0,
                "closing_value": 0,
                "extra": {"opening_value": 1834},
            },
            {
                "sales_qty": 2,
                "sales_value": 0,
                "closing_value": 0,
                "extra": {"opening_value": 100},
            },
            {
                "sales_qty": 33,
                "sales_value": 0,
                "closing_value": 0,
                "extra": {"opening_value": 5745},
            },
            {
                "sales_qty": 18,
                "sales_value": 0,
                "closing_value": 0,
                "extra": {"opening_value": 200},
            },
        ]
        result = {"line_items": items}
        self.assertTrue(_ssa_dump_result_missing_sale_value(result))
        self.assertFalse(_ssa_dump_result_looks_like_oric_qty_value(result))


@unittest.skipUnless(
    os.getenv("STOCK_TEST_ALLOW_LIVE_GEMINI", "").strip().lower()
    in {"1", "true", "yes", "on"},
    "live Gemini gated",
)
class TestMedicaOrangeHeaderLive(unittest.TestCase):
    def test_seven_hills_sale_val_when_present(self):
        path = os.getenv("STOCK_TEST_ORANGE_OPSTK_JPG", "").strip()
        if not path or not os.path.isfile(path):
            self.skipTest("STOCK_TEST_ORANGE_OPSTK_JPG not set")
        from services.sales_statement_extractor import extract_sales_statement

        with open(path, "rb") as fh:
            result = extract_sales_statement(fh.read(), os.path.basename(path))
        items = result.get("line_items") or []
        self.assertGreaterEqual(len(items), 5)
        sale_val_rows = sum(
            1 for i in items if abs(float(i.get("sales_value") or 0)) > 0.05
        )
        self.assertGreaterEqual(sale_val_rows, 5)
        by_name = {str(i.get("product_name") or ""): i for i in items}
        aact = by_name.get("AACTARIL SOAP") or next(
            (i for i in items if "AACTARIL" in str(i.get("product_name") or "").upper()),
            None,
        )
        if aact is not None:
            self.assertAlmostEqual(float(aact.get("sales_value") or 0), 544.0, delta=2.0)


if __name__ == "__main__":
    unittest.main()
