"""Tests for the scoped SSA ORIC+DUMP Flash fallback."""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from services.sales_statement_extractor import (
    _detail_op_qty_val_alignment_break_count,
    _try_ssa_oric_dump_flash_fallback,
    _wrap_result_needs_ssa_oric_fallback,
)


def _sample_jpeg_bytes() -> bytes:
    from PIL import Image

    img = Image.new("RGB", (400, 300), "white")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _item(
    name: str,
    op: float,
    rc: float,
    sl: float,
    cq: float,
    sv: float,
    cv: float,
    *,
    identity_valid: bool = True,
    stock_identity_ok: bool = True,
) -> dict:
    return {
        "product_name": name,
        "packing": "1x60",
        "opening_qty": op,
        "opening_value": op * 100.0,
        "receipts_qty": rc,
        "receipts_value": rc * 100.0,
        "sales_qty": sl,
        "sales_value": sv,
        "closing_qty": cq,
        "closing_value": cv,
        "extra": {
            "identity_valid": identity_valid,
            "stock_identity_ok": stock_identity_ok,
        },
    }


class _FakeResponse:
    def __init__(self, payload_dict: dict) -> None:
        self._payload = payload_dict

    def json(self) -> dict:
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(self._payload)}],
                    }
                }
            ]
        }


def _fake_vertex_response(payload_dict: dict) -> _FakeResponse:
    return _FakeResponse(payload_dict)


class TestSsaOricDumpFlashFallback(unittest.TestCase):
    def test_clean_detail_has_zero_breaks_and_clean_wrap_does_not_trigger(self):
        clean_items = [
            _item("SKU1", 10, 0, 2, 8, 200.0, 800.0),
            _item("SKU2", 20, 5, 5, 20, 500.0, 2000.0),
            _item("SKU3", 15, 0, 3, 12, 300.0, 1200.0),
            _item("SKU4", 8, 0, 0, 8, 0.0, 800.0),
            _item("SKU5", 12, 0, 4, 8, 400.0, 800.0),
        ]
        res = {
            "line_items": clean_items,
            "totals": {"sales_value": 1400.0, "closing_value": 5600.0},
        }
        self.assertEqual(_detail_op_qty_val_alignment_break_count(res), 0)
        self.assertFalse(_wrap_result_needs_ssa_oric_fallback(res))

    def test_wrap_mismatch_and_detail_breaks_detected(self):
        bad_items = [
            _item("SKU1", 10, 0, 2, 10, 200.0, 800.0, identity_valid=False),
            _item("SKU2", 20, 0, 0, 15, 0.0, 1500.0, identity_valid=False),
            _item("SKU3", 15, 0, 3, 10, 300.0, 1200.0, identity_valid=False),
            _item("SKU4", 8, 0, 0, 8, 0.0, 800.0),
            _item("SKU5", 12, 0, 4, 8, 400.0, 800.0),
        ]
        res = {
            "line_items": bad_items,
            "totals": {"sales_value": 25054.57, "closing_value": 205413.30},
        }
        self.assertEqual(_detail_op_qty_val_alignment_break_count(res), 3)
        self.assertTrue(_wrap_result_needs_ssa_oric_fallback(res))

    def test_fallback_rejects_non_matching_layout(self):
        fake = _fake_vertex_response({"matches_layout": False, "line_items": []})
        with patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            return_value=fake,
        ):
            out = _try_ssa_oric_dump_flash_fallback(
                _sample_jpeg_bytes(), "other.jpg", ".jpg"
            )
        self.assertIsNone(out)

    def test_fallback_accepts_clean_ssa_oric_dump_over_broken_baseline(self):
        broken_baseline = {
            "line_items": [
                _item("SKU1", 10, 0, 0, 8, 0.0, 800.0, identity_valid=False),
                _item("SKU2", 20, 0, 5, 20, 500.0, 1500.0, identity_valid=False),
                _item("SKU3", 15, 0, 3, 15, 300.0, 1200.0, identity_valid=False),
                _item("SKU4", 8, 0, 0, 8, 0.0, 800.0),
                _item("SKU5", 12, 0, 4, 8, 400.0, 800.0),
            ]
        }
        good_payload = {
            "matches_layout": True,
            "stockist_name": "V K PHARMA",
            "company_name": "HIMALAYA",
            "period_from": "2026-10-01",
            "period_to": "2026-10-23",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": f"SKU{i}",
                    "packing": "1x60",
                    "opening_qty": 10,
                    "opening_value": 1000.0,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 2,
                    "sales_value": 200.0,
                    "closing_qty": 8,
                    "closing_value": 800.0,
                }
                for i in range(1, 6)
            ],
            "totals": {
                "opening_qty": 50,
                "opening_value": 5000.0,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 10,
                "sales_value": 1000.0,
                "closing_qty": 40,
                "closing_value": 4000.0,
            },
        }
        with patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            return_value=_fake_vertex_response(good_payload),
        ):
            out = _try_ssa_oric_dump_flash_fallback(
                _sample_jpeg_bytes(), "38190.jpg", ".jpg", baseline=broken_baseline
            )
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(len(out["line_items"]), 5)
        self.assertEqual(out["totals"]["sales_value"], 1000.0)
        self.assertEqual(out["totals"]["closing_value"], 4000.0)
        self.assertTrue(out["totals"]["extra"]["ssa_oric_dump_flash_fallback"])

    def test_fallback_rejects_worse_or_drifted_totals(self):
        broken_baseline = {
            "line_items": [
                _item("SKU1", 10, 0, 0, 8, 0.0, 800.0, identity_valid=False),
                _item("SKU2", 20, 0, 5, 20, 500.0, 1500.0, identity_valid=False),
                _item("SKU3", 15, 0, 3, 15, 300.0, 1200.0, identity_valid=False),
                _item("SKU4", 8, 0, 0, 8, 0.0, 800.0),
                _item("SKU5", 12, 0, 4, 8, 400.0, 800.0),
            ]
        }
        drifted_payload = {
            "matches_layout": True,
            "line_items": [
                {
                    "product_name": f"SKU{i}",
                    "packing": "1x60",
                    "opening_qty": 10,
                    "opening_value": 1000.0,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 2,
                    "sales_value": 200.0,
                    "closing_qty": 8,
                    "closing_value": 800.0,
                }
                for i in range(1, 6)
            ],
            "totals": {"sales_value": 9999.0, "closing_value": 4000.0},
        }
        with patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            return_value=_fake_vertex_response(drifted_payload),
        ):
            out = _try_ssa_oric_dump_flash_fallback(
                _sample_jpeg_bytes(), "38190.jpg", ".jpg", baseline=broken_baseline
            )
        self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main()
