"""Original-image Gemini fallback when structured stock OCR is unreliable."""

from __future__ import annotations

import base64
import hashlib
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.sales_statement_extractor import empty_result, extract_sales_statement
from services.stock_image_vision import (
    STOCK_IMAGE_VISION_PROMPT,
    _keep_ssa_structured_on_invalid_json,
    _reject_footer_closing_matching_line_stkval,
    apply_direct_stock_image_gemini,
    assess_stock_structured_quality,
    normalize_stock_gemini_extraction,
)

ZL_IMAGE = Path(
    "/var/www/html/splitextract/0000736197_2026_08_ZL_13_281_07092026082501 (1).jpg"
)


def _item(name: str, **fields):
    row = {
        "product_name": name,
        "packing": "10TAB",
        "opening_qty": 4,
        "receipts_qty": 1,
        "sales_qty": 2,
        "sales_value": 20,
        "closing_qty": 3,
        "closing_value": 30,
        "extra": {},
    }
    row.update(fields)
    return row


def _structured(method: str = "main_stock_sales_statement", rows: int = 4, **extra):
    result = empty_result("sheet.jpg", "jpg")
    result["line_items"] = [_item(f"ABANA {index}") for index in range(rows)]
    result["totals"]["extra"]["extraction_method"] = method
    result["totals"]["extra"]["layout"] = extra.pop(
        "layout", "opening_receive_issue_closing"
    )
    result["totals"]["extra"].update(extra)
    return result


def _gemini_response(payload: dict):
    return SimpleNamespace(
        json=lambda: {
            "candidates": [
                {"content": {"parts": [{"text": json.dumps(payload)}]}}
            ]
        }
    )


class StockImageQualityDecisionTests(unittest.TestCase):
    def test_good_structured_ocr_does_not_need_gemini(self):
        decision = assess_stock_structured_quality(_structured())
        self.assertFalse(decision["needs_direct_gemini"])
        self.assertEqual(decision["reasons"], [])

    def test_unknown_schema_requests_direct_gemini(self):
        decision = assess_stock_structured_quality(
            _structured(method="", layout=""),
            {"schema": "unknown"},
        )
        self.assertTrue(decision["needs_direct_gemini"])
        self.assertIn("schema_unknown", decision["reasons"])

    def test_missing_headers_request_direct_gemini(self):
        decision = assess_stock_structured_quality(
            _structured(),
            {"required_columns_detected": False, "detected_headers": []},
        )
        self.assertTrue(decision["needs_direct_gemini"])
        self.assertIn("required_headers_missing", decision["reasons"])

    def test_poor_ocr_quality_requests_direct_gemini(self):
        decision = assess_stock_structured_quality(
            _structured(),
            {"ocr_confidence": 0.2},
        )
        self.assertTrue(decision["needs_direct_gemini"])
        self.assertIn("poor_ocr_quality", decision["reasons"])

    def test_high_identity_failure_rate_requests_direct_gemini(self):
        result = _structured(method="geometry_probe", layout="unmapped")
        result["totals"]["extra"]["stock_identity_fail_count"] = 6
        decision = assess_stock_structured_quality(result)
        self.assertTrue(decision["needs_direct_gemini"])
        self.assertIn("identity_failure_rate", decision["reasons"])
        self.assertGreaterEqual(decision["identity_failure_rate"], 0.35)


class StockImageGeminiTests(unittest.TestCase):
    def test_good_structured_result_does_not_call_gemini(self):
        with patch("services.stock_image_vision.invoke_stock_gemini") as invoke:
            kept = apply_direct_stock_image_gemini(
                _structured(), b"original-bytes", "sheet.jpg", ".jpg"
            )
        invoke.assert_not_called()
        self.assertEqual(
            kept["totals"]["extra"]["final_selected_extraction"], "structured"
        )

    def test_poor_image_sends_original_bytes_and_reports_quality(self):
        original = b"original-image-bytes"
        parsed = {
            "image_quality": {
                "readable": False,
                "table_visible": False,
                "headers_readable": False,
                "numeric_cells_readable": False,
                "quality": "poor",
                "confidence": 0.1,
            },
            "detected_columns": [],
            "line_items": [_item("INVENTED ROW", opening_qty=99)],
        }
        seen = {}

        def _invoke(payload):
            seen["payload"] = payload
            return _gemini_response(parsed)

        with patch("services.stock_image_vision.invoke_stock_gemini", side_effect=_invoke):
            selected = apply_direct_stock_image_gemini(
                _structured(method="", layout=""),
                original,
                "poor.jpg",
                ".jpg",
                {"schema": "unknown", "image_readability": "poor"},
            )
        encoded = seen["payload"]["contents"][0]["parts"][1]["inline_data"]["data"]
        self.assertEqual(base64.b64decode(encoded), original)
        self.assertEqual(selected["totals"]["extra"]["image_quality"]["quality"], "poor")
        self.assertEqual(selected["line_items"], [])
        self.assertTrue(selected["totals"]["extra"].get("extraction_failed"))
        # Prompt is the fixed vision template — not an OCR text dump.
        self.assertEqual(
            seen["payload"]["contents"][0]["parts"][0]["text"],
            STOCK_IMAGE_VISION_PROMPT,
        )
        self.assertNotIn("INVENTED ROW", seen["payload"]["contents"][0]["parts"][0]["text"])

    def test_gemini_receives_original_bytes_not_ocr_text(self):
        original = b"\xff\xd8actual-jpeg"
        parsed = {
            "image_quality": {"readable": True, "quality": "good", "confidence": 0.9},
            "detected_columns": [
                {"header": "OPSTK", "semantic": "opening_qty"},
                {"header": "SALE", "semantic": "sales_qty"},
            ],
            "line_items": [_item("ABANA", opening_qty=4, sales_qty=1, closing_qty=3)],
        }
        seen = {}

        def _invoke(payload):
            seen["payload"] = payload
            return _gemini_response(parsed)

        with patch("services.stock_image_vision.invoke_stock_gemini", side_effect=_invoke):
            apply_direct_stock_image_gemini(
                _structured(method="", layout=""),
                original,
                "sheet.jpg",
                ".jpg",
                {"schema": "unknown", "ocr_text": "OPSTK 10 OCR TRANSCRIPT"},
            )
        parts = seen["payload"]["contents"][0]["parts"]
        self.assertEqual(parts[0]["text"], STOCK_IMAGE_VISION_PROMPT)
        self.assertNotIn("OCR TRANSCRIPT", parts[0]["text"])
        self.assertEqual(base64.b64decode(parts[1]["inline_data"]["data"]), original)
        self.assertIn("original stock-statement image", parts[0]["text"])

    def test_gemini_values_are_not_rewritten_to_balance_identity(self):
        raw = {
            "image_quality": {"quality": "good", "readable": True, "confidence": 0.8},
            "line_items": [
                {
                    "product_name": "ABANA",
                    "packing": "10TAB",
                    "opening_qty": 10,
                    "purchase_qty": 0,
                    "sales_qty": 1,
                    "closing_qty": 7,
                }
            ],
        }
        selected = normalize_stock_gemini_extraction(raw, "sheet.jpg", ".jpg")
        item = selected["line_items"][0]
        self.assertEqual(item["opening_qty"], 10)
        self.assertEqual(item["sales_qty"], 1)
        self.assertEqual(item["closing_qty"], 7)

    def test_product_name_numbers_do_not_become_quantities(self):
        raw = {
            "line_items": [
                {
                    "product_name": "LIV 52 TAB",
                    "packing": "60",
                    "opening_qty": 4,
                    "sales_qty": 1,
                    "closing_qty": 3,
                }
            ]
        }
        item = normalize_stock_gemini_extraction(raw, "a.jpg", ".jpg")["line_items"][0]
        self.assertIn("52", item["product_name"])
        self.assertEqual(item["opening_qty"], 4)
        self.assertEqual(item["sales_qty"], 1)

    def test_packing_numbers_do_not_become_quantities(self):
        raw = {
            "detected_columns": [{"header": "PACKING", "semantic": "packing"}],
            "line_items": [
                {
                    "product_name": "ABANA",
                    "packing": "10",
                    "opening_qty": 5,
                    "sales_qty": 2,
                    "cells": {"PACKING": "10"},
                }
            ],
        }
        item = normalize_stock_gemini_extraction(raw, "a.jpg", ".jpg")["line_items"][0]
        self.assertEqual(item["packing"], "10")
        self.assertEqual(item["opening_qty"], 5)
        self.assertEqual(item["sales_qty"], 2)

    def test_sale_val_and_stk_val_do_not_become_sales_qty(self):
        raw = {
            "detected_columns": [
                {"header": "SALE", "semantic": "sales_qty"},
                {"header": "SALE VAL", "semantic": "sales_value"},
                {"header": "STK VAL", "semantic": "stock_value"},
            ],
            "line_items": [
                {
                    "product_name": "ABANA",
                    "packing": "10TAB",
                    "opening_qty": 8,
                    "sales_qty": 880.5,
                    "sales_value": 880.5,
                    "closing_qty": 6,
                    "cells": {
                        "SALE": "2",
                        "SALE VAL": "880.5",
                        "STK VAL": "1200",
                    },
                }
            ],
        }
        item = normalize_stock_gemini_extraction(raw, "a.jpg", ".jpg")["line_items"][0]
        self.assertEqual(item["sales_qty"], 2)
        self.assertEqual(item["sales_value"], 880.5)
        self.assertEqual(item["closing_value"], 1200)
        self.assertNotEqual(item["sales_qty"], item["sales_value"])


class ZlOriginalImageRegressionTests(unittest.TestCase):
    @unittest.skipUnless(ZL_IMAGE.exists(), "ZL fixture image not present")
    def test_zl_image_gemini_gets_exact_uploaded_bytes(self):
        original = ZL_IMAGE.read_bytes()
        parsed = {
            "image_quality": {
                "readable": True,
                "table_visible": True,
                "headers_readable": True,
                "numeric_cells_readable": True,
                "quality": "good",
                "confidence": 0.91,
            },
            "detected_columns": [
                {"header": "OPSTK", "semantic": "opening_qty"},
                {"header": "PURCH", "semantic": "purchase_qty"},
                {"header": "SALE", "semantic": "sales_qty"},
                {"header": "SALE VAL", "semantic": "sales_value"},
                {"header": "EXP3M", "semantic": "expiry_damage_qty"},
            ],
            "line_items": [
                {
                    "product_name": "ABANA",
                    "packing": "60",
                    "opening_qty": 11,
                    "purchase_qty": 2,
                    "sales_qty": 4,
                    "sales_value": 350.0,
                    "closing_qty": 8,
                    "expiry_damage_qty": 1,
                    "cells": {
                        "OPSTK": "11",
                        "PURCH": "2",
                        "SALE": "4",
                        "SALE VAL": "350.0",
                        "PACKING": "60",
                    },
                }
            ],
        }
        seen = {}

        def _invoke(payload):
            seen["payload"] = payload
            return _gemini_response(parsed)

        structured = _structured(method="", layout="")
        with patch("services.stock_image_vision.invoke_stock_gemini", side_effect=_invoke):
            selected = apply_direct_stock_image_gemini(
                structured,
                original,
                ZL_IMAGE.name,
                ".jpg",
                {"schema": "unknown"},
            )
        encoded = seen["payload"]["contents"][0]["parts"][1]["inline_data"]["data"]
        sent = base64.b64decode(encoded)
        digest = hashlib.sha256(original).hexdigest()
        self.assertEqual(sent, original)
        self.assertEqual(selected["totals"]["extra"]["gemini_input"]["original_sha256"], digest)
        self.assertEqual(
            selected["totals"]["extra"]["gemini_input"]["gemini_input_sha256"], digest
        )
        self.assertFalse(selected["totals"]["extra"]["gemini_input"]["normalized"])
        self.assertEqual(
            selected["totals"]["extra"]["final_selected_extraction"], "gemini"
        )
        self.assertEqual(
            selected["totals"]["extra"]["GEMINI_RAW_EXTRACTION"]["line_items"][0]["closing_qty"],
            8,
        )
        item = selected["line_items"][0]
        self.assertEqual(item["sales_qty"], 4)
        self.assertEqual(item["sales_value"], 350.0)
        self.assertEqual(item["opening_qty"], 11)
        self.assertEqual(item["extra"]["expiry_damage_qty"], 1)
        self.assertEqual(
            selected["totals"]["extra"]["detected_columns"][0]["header"], "OPSTK"
        )

    @unittest.skipUnless(ZL_IMAGE.exists(), "ZL fixture image not present")
    def test_extract_sales_statement_hook_uses_original_image(self):
        original = ZL_IMAGE.read_bytes()
        parsed = {
            "image_quality": {"quality": "acceptable", "readable": True, "confidence": 0.7},
            "detected_columns": [{"header": "OPSTK", "semantic": "opening_qty"}],
            "line_items": [_item("ABANA", opening_qty=3, closing_qty=3)],
        }
        seen = {}

        def _invoke(payload):
            seen["payload"] = payload
            return _gemini_response(parsed)

        with patch(
            "services.sales_statement_extractor._parse_image",
            return_value=_structured(method="", layout=""),
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini", side_effect=_invoke
        ):
            result = extract_sales_statement(original, ZL_IMAGE.name)
        encoded = seen["payload"]["contents"][0]["parts"][1]["inline_data"]["data"]
        self.assertEqual(base64.b64decode(encoded), original)
        self.assertEqual(result["totals"]["extra"]["extraction_method"], "stock_image_gemini")
        self.assertNotIn("OCR", seen["payload"]["contents"][0]["parts"][0]["text"][:80])


def _invalid_json_gemini_response():
    return SimpleNamespace(
        json=lambda: {
            "candidates": [{"content": {"parts": [{"text": "not-json"}]}}]
        }
    )


def _prepare_image_stub():
    return (
        b"img",
        "image/jpeg",
        {
            "original_sha256": "a",
            "gemini_input_sha256": "a",
            "normalized": False,
            "byte_length": 3,
        },
    )


def _soft_header_mismatch_decision(rows: int = 8):
    return {
        "needs_direct_gemini": True,
        "reasons": ["header_total_mismatch"],
        "schema": "ssa_opening_receipt_issue_value",
        "header_confidence": 0.8,
        "numeric_coverage": 0.9,
        "identity_failure_rate": 0.0,
        "extraction_confidence": 0.35,
        "trusted_structured_reader": False,
        "row_count": rows,
    }


def _ssa_geometry_structured(rows: int = 8, *, would_fallback=False, shadow=True):
    result = _structured(
        method="ssa_qty_value_geometry",
        layout="ssa_opening_receipt_issue_value",
        rows=rows,
    )
    if shadow:
        result["totals"]["extra"]["shadow_row_classification"] = {
            "row_status_counts": {
                "VALID": rows,
                "MINOR_DISCREPANCY": 0,
                "CLOSING_DERIVED": 0,
                "COLUMN_ASSIGNMENT_SUSPECTED": 0,
                "OCR_VALUE_SUSPECTED": 0,
                "MISSING_VALUE": 0,
                "STRUCTURAL_ERROR": 0,
            },
            "valid_ratio": 1.0,
            "valid_like_ratio": 1.0,
            "classified_rows": rows,
            "would_fallback": would_fallback,
        }
    return result


class StockImageFailClosedTests(unittest.TestCase):
    def test_untrusted_structured_fail_closed_on_invalid_gemini_json(self):
        """Garbage OCR + failed Gemini must not return HTTP-200 false success."""
        result = _structured(method="tesseract_heuristic", layout="", rows=8)
        result["totals"]["extra"]["stock_identity_fail_count"] = 7
        with patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ):
            out = apply_direct_stock_image_gemini(
                result,
                b"img",
                "bad.png",
                ".png",
                {"schema": "unknown"},
            )
        self.assertTrue(out["totals"]["extra"].get("extraction_failed"))
        self.assertEqual(
            out["totals"]["extra"].get("extraction_failed_reason"),
            "gemini_invalid_json",
        )

    def test_ssa_soft_header_mismatch_keeps_structured_on_invalid_json(self):
        result = _ssa_geometry_structured(rows=8, would_fallback=False)
        original_items = [dict(row) for row in result["line_items"]]
        decision = _soft_header_mismatch_decision(8)
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=decision,
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.stock_image_vision._stock_image_footer_band_enabled",
            return_value=False,
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "1000774329.jpg", ".jpg"
            )
        extra = out["totals"]["extra"]
        self.assertFalse(extra.get("extraction_failed"))
        self.assertIsNone(extra.get("extraction_failed_reason"))
        self.assertEqual(extra.get("final_selected_extraction"), "structured")
        self.assertEqual(
            extra.get("stock_image_gemini_status"),
            "invalid_json_keep_ssa_structured",
        )
        self.assertEqual(len(out["line_items"]), len(original_items))
        self.assertEqual(
            out["line_items"][0]["product_name"], original_items[0]["product_name"]
        )
        self.assertEqual(
            out["line_items"][0]["sales_qty"], original_items[0]["sales_qty"]
        )

    def test_ssa_hard_identity_veto_fail_closed_on_invalid_json(self):
        result = _ssa_geometry_structured(rows=8, would_fallback=False)
        decision = {
            "needs_direct_gemini": True,
            "reasons": ["header_total_mismatch", "identity_failure_rate"],
            "schema": "ssa_opening_receipt_issue_value",
            "extraction_confidence": 0.2,
            "trusted_structured_reader": False,
            "row_count": 8,
            "identity_failure_rate": 0.5,
        }
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=decision,
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.stock_image_vision._stock_image_footer_band_enabled",
            return_value=False,
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "ssa-hard.jpg", ".jpg"
            )
        self.assertTrue(out["totals"]["extra"].get("extraction_failed"))
        self.assertEqual(
            out["totals"]["extra"].get("extraction_failed_reason"),
            "gemini_invalid_json",
        )
        self.assertEqual(out["totals"]["extra"].get("final_selected_extraction"), "failed")

    def test_ssa_additional_hard_quality_reason_fail_closed_on_invalid_json(self):
        result = _ssa_geometry_structured(rows=8, would_fallback=False)
        decision = {
            "needs_direct_gemini": True,
            "reasons": ["header_total_mismatch", "schema_unknown"],
            "schema": "unknown",
            "extraction_confidence": 0.2,
            "trusted_structured_reader": False,
            "row_count": 8,
        }
        self.assertFalse(_keep_ssa_structured_on_invalid_json(result, decision))
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=decision,
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.stock_image_vision._stock_image_footer_band_enabled",
            return_value=False,
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "ssa-schema.jpg", ".jpg"
            )
        self.assertTrue(out["totals"]["extra"].get("extraction_failed"))
        self.assertEqual(
            out["totals"]["extra"].get("stock_image_gemini_status"),
            "gemini_invalid_json",
        )

    def test_ssa_missing_rows_fail_closed_on_invalid_json(self):
        result = _ssa_geometry_structured(rows=0, would_fallback=False)
        result["line_items"] = []
        decision = _soft_header_mismatch_decision(0)
        self.assertFalse(_keep_ssa_structured_on_invalid_json(result, decision))
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=decision,
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.stock_image_vision._stock_image_footer_band_enabled",
            return_value=False,
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "ssa-empty.jpg", ".jpg"
            )
        self.assertTrue(out["totals"]["extra"].get("extraction_failed"))
        self.assertEqual(
            out["totals"]["extra"].get("extraction_failed_reason"),
            "gemini_invalid_json",
        )

    def test_other_parser_invalid_json_still_fail_closed(self):
        result = _structured(method="vision_table", layout="opening_receipts_sales_closing", rows=8)
        result["totals"]["extra"]["shadow_row_classification"] = {
            "would_fallback": False,
            "valid_ratio": 1.0,
            "valid_like_ratio": 1.0,
            "classified_rows": 8,
            "row_status_counts": {"VALID": 8},
        }
        decision = _soft_header_mismatch_decision(8)
        self.assertFalse(_keep_ssa_structured_on_invalid_json(result, decision))
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=decision,
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.stock_image_vision._stock_image_footer_band_enabled",
            return_value=False,
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "other-parser.jpg", ".jpg"
            )
        self.assertTrue(out["totals"]["extra"].get("extraction_failed"))
        self.assertEqual(
            out["totals"]["extra"].get("final_selected_extraction"), "failed"
        )

    def test_opbal_invalid_json_keep_behavior_unchanged(self):
        result = _structured(method="opbal_issue_closing_photo", layout="opbal_issue_closing", rows=6)
        result["totals"]["sales_qty"] = 42.0
        result["totals"]["extra"]["shadow_row_classification"] = {
            "would_fallback": False,
            "valid_ratio": 1.0,
            "classified_rows": 6,
            "row_status_counts": {"VALID": 6},
        }
        decision = _soft_header_mismatch_decision(6)
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=decision,
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=_invalid_json_gemini_response(),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=_prepare_image_stub(),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.stock_image_vision._stock_image_footer_band_enabled",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._opbal_issue_closing_photo_usable",
            return_value=True,
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "opbal.jpg", ".jpg"
            )
        extra = out["totals"]["extra"]
        self.assertFalse(extra.get("extraction_failed"))
        self.assertEqual(extra.get("final_selected_extraction"), "structured")
        self.assertEqual(
            extra.get("stock_image_gemini_status"),
            "invalid_json_keep_opbal_structured",
        )
        self.assertEqual(len(out["line_items"]), 6)

    def test_normalize_peels_sales_value_double_colon_footer_text(self):
        """Opstk/CurStk/StkVal photos: Sales Value:: in footer_text → totals."""
        raw = {
            "image_quality": {"quality": "good", "readable": True},
            "detected_columns": [
                {"header": "Opstk", "semantic": "opening_qty"},
                {"header": "Sale", "semantic": "sales_qty"},
                {"header": "CurStk", "semantic": "closing_qty"},
                {"header": "StkVal", "semantic": "closing_value"},
            ],
            "line_items": [
                {
                    "product_name": "BRESOL SYP 200ML",
                    "packing": "200ML",
                    "opening_qty": 21,
                    "sales_qty": 6,
                    "sales_value": None,
                    "closing_qty": 15,
                    "closing_value": 2457.0,
                }
            ],
            "totals": {
                "sales_value": None,
                "closing_value": None,
                "extra": {
                    "opening_value": "390961.60",
                    "purchase_value": "0.00",
                    "footer_text": (
                        "Opg.Stk Val: 390961.60 Purc.Value: : 0.00 "
                        "Sales Value:: 297121.61\n"
                        "Cl.Stk Val: 33802.20"
                    ),
                },
            },
        }
        out = normalize_stock_gemini_extraction(raw, "304.jpg", ".jpg")
        self.assertEqual(out["totals"]["sales_value"], 297121.61)
        self.assertEqual(out["totals"]["closing_value"], 33802.20)
        # No SalVal column → line sales_value stays empty/zero, not the footer.
        self.assertIn(out["line_items"][0]["sales_value"], (None, 0.0))
        self.assertNotEqual(out["line_items"][0]["sales_value"], 297121.61)

    def test_reject_footer_closing_matching_line_stkval(self):
        result = empty_result("304.jpg", "jpg")
        result["line_items"] = [
            _item("A", closing_value=2457.0, sales_value=None),
            _item("B", closing_value=23139.92, sales_value=None),
        ]
        result["totals"]["sales_value"] = 297121.61
        result["totals"]["closing_value"] = 23139.92
        out = _reject_footer_closing_matching_line_stkval(result)
        self.assertIsNone(out["totals"]["closing_value"])
        self.assertEqual(out["totals"]["sales_value"], 297121.61)
        self.assertEqual(
            out["totals"]["extra"].get("closing_value_rejected"),
            "matched_line_stkval",
        )


def _ssa_geometry_result(**extra):
    payload = {
        "line_items": [
            {
                "product_name": "AMOX 500",
                "opening_qty": 10,
                "purchase_qty": 4,
                "sales_qty": 3,
                "closing_qty": 11,
            }
        ],
        "totals": {
            "extra": {
                "extraction_method": "ssa_qty_value_geometry",
                "shadow_row_classification": {"would_fallback": False},
            }
        },
    }
    payload["totals"]["extra"].update(extra)
    return payload


def _mismatch_decision(reasons=None):
    return {
        "needs_direct_gemini": True,
        "reasons": reasons if reasons is not None else ["header_total_mismatch"],
        "schema": "ssa_qty_value",
        "extraction_confidence": 0.4,
        "row_count": 1,
    }


class SsaInvalidJsonKeepTests(unittest.TestCase):
    def test_keeps_ssa_rows_when_only_header_total_mismatches(self):
        result = _ssa_geometry_result()
        self.assertTrue(
            _keep_ssa_structured_on_invalid_json(result, _mismatch_decision())
        )

    def test_rejects_hard_reason_even_with_header_mismatch(self):
        result = _ssa_geometry_result()
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(
                result,
                _mismatch_decision(
                    ["header_total_mismatch", "identity_failure_rate"]
                ),
            )
        )

    def test_missing_or_empty_shadow_does_not_keep(self):
        missing = _ssa_geometry_result()
        missing["totals"]["extra"].pop("shadow_row_classification")
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(missing, _mismatch_decision())
        )
        empty = _ssa_geometry_result()
        empty["totals"]["extra"]["shadow_row_classification"] = {}
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(empty, _mismatch_decision())
        )
        none_flag = _ssa_geometry_result()
        none_flag["totals"]["extra"]["shadow_row_classification"] = {
            "would_fallback": None
        }
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(none_flag, _mismatch_decision())
        )

    def test_live_assess_does_not_emit_keep_for_geometry_parser(self):
        """Alignment soft-fail is not attached to ssa_qty_value_geometry.

        The keep therefore does not turn a live invalid-JSON call into success.
        """
        items = []
        for index in range(22):
            items.append(
                {
                    "product_name": f"PROD {index}",
                    "opening_qty": 10,
                    "receipts_qty": 2,
                    "sales_qty": 1,
                    "closing_qty": 11,
                    "sales_value": 10,
                    "closing_value": 20,
                }
            )
        result = _ssa_geometry_result()
        result["line_items"] = items
        result["totals"]["sales_value"] = 5000
        result["totals"]["closing_value"] = 8000
        result["totals"]["extra"]["layout"] = "ssa_qty_value_geometry"
        decision = assess_stock_structured_quality(result, {})
        self.assertNotIn("header_total_mismatch", decision.get("reasons") or [])
        self.assertFalse(_keep_ssa_structured_on_invalid_json(result, decision))

    def test_rejects_other_parser_and_fallback_and_blank_names(self):
        other = _ssa_geometry_result()
        other["totals"]["extra"]["extraction_method"] = "tesseract_heuristic"
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(other, _mismatch_decision())
        )
        falling = _ssa_geometry_result()
        falling["totals"]["extra"]["shadow_row_classification"] = {
            "would_fallback": True
        }
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(falling, _mismatch_decision())
        )
        blank = _ssa_geometry_result()
        blank["line_items"] = [{"product_name": "  "}]
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(blank, _mismatch_decision())
        )
        self.assertFalse(_keep_ssa_structured_on_invalid_json([], _mismatch_decision()))
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(_ssa_geometry_result(), "nope")
        )

    def test_shadow_without_flag_uses_would_fallback(self):
        healthy = _ssa_geometry_result()
        healthy["totals"]["extra"]["shadow_row_classification"] = {
            "classified_rows": 1,
            "row_status_counts": {"VALID": 1},
            "valid_like_ratio": 1.0,
        }
        self.assertTrue(
            _keep_ssa_structured_on_invalid_json(healthy, _mismatch_decision())
        )
        weak = _ssa_geometry_result()
        weak["totals"]["extra"]["shadow_row_classification"] = {
            "classified_rows": 2,
            "row_status_counts": {"STRUCTURAL_ERROR": 2},
        }
        self.assertFalse(
            _keep_ssa_structured_on_invalid_json(weak, _mismatch_decision())
        )

    def test_apply_keeps_structured_ssa_on_invalid_json(self):
        result = _ssa_geometry_result(extraction_failed=True)
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=_mismatch_decision(),
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=SimpleNamespace(
                json=lambda: {
                    "candidates": [{"content": {"parts": [{"text": "not-json"}]}}]
                }
            ),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=(
                b"img",
                "image/jpeg",
                {
                    "original_sha256": "a",
                    "gemini_input_sha256": "a",
                    "normalized": False,
                    "byte_length": 3,
                },
            ),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.sales_statement_extractor._opbal_issue_closing_photo_usable",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._is_opbal_issue_closing_format",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._is_swilerp_sales_stock_statement",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._ocr_image_to_text",
            return_value="",
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "ssa.jpg", ".jpg", {"schema": "ssa_qty_value"}
            )
        extra = out["totals"]["extra"]
        self.assertEqual(extra.get("stock_image_gemini_status"), "invalid_json_keep_ssa_structured")
        self.assertNotIn("extraction_failed", extra)
        self.assertEqual(out["line_items"][0]["product_name"], "AMOX 500")
        self.assertEqual(out["line_items"][0]["closing_qty"], 11)

    def test_apply_still_fail_closes_when_keep_rules_miss(self):
        result = _ssa_geometry_result()
        result["totals"]["extra"]["extraction_method"] = "native_words"
        with patch(
            "services.stock_image_vision.assess_stock_structured_quality",
            return_value=_mismatch_decision(["identity_failure_rate"]),
        ), patch(
            "services.stock_image_vision.invoke_stock_gemini",
            return_value=SimpleNamespace(
                json=lambda: {
                    "candidates": [{"content": {"parts": [{"text": "not-json"}]}}]
                }
            ),
        ), patch(
            "services.stock_image_vision.prepare_original_image",
            return_value=(
                b"img",
                "image/jpeg",
                {
                    "original_sha256": "a",
                    "gemini_input_sha256": "a",
                    "normalized": False,
                    "byte_length": 3,
                },
            ),
        ), patch(
            "services.stock_image_vision._enabled",
            return_value=True,
        ), patch(
            "services.sales_statement_extractor._opbal_issue_closing_photo_usable",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._is_opbal_issue_closing_format",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._is_swilerp_sales_stock_statement",
            return_value=False,
        ), patch(
            "services.sales_statement_extractor._ocr_image_to_text",
            return_value="",
        ):
            out = apply_direct_stock_image_gemini(
                result, b"img", "other.jpg", ".jpg", {"schema": "unknown"}
            )
        self.assertTrue(out["totals"]["extra"].get("extraction_failed"))
        self.assertEqual(
            out["totals"]["extra"].get("extraction_failed_reason"),
            "gemini_invalid_json",
        )


if __name__ == "__main__":
    unittest.main()
