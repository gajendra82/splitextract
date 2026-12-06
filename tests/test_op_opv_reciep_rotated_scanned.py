"""Regression tests for rotated/upright ITEM|OP|OPV|RECIEP|PV|ISSUE|SV|SVC|C/BAL|C/VAL scans."""

from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
from PIL import Image

from services.sales_statement_extractor import (
    _extract_marg_closing_mexp_photo,
    extract_sales_statement,
)
from services.stock_direct_vision import (
    _build_op_opv_reciep_result,
    _has_op_opv_reciep_issue_cbal_headers,
    _ocr_op_opv_reciep_rotation_probe,
    extract_ssa_analysis_mexp_scanned_pdf,
)


def _make_rotated_image_pdf_bytes(width_upright: int = 300, height_upright: int = 420) -> bytes:
    """Create a 1-page image-only PDF stored rotated 90° CW (width=height_upright, height=width_upright)."""
    raw_img = Image.new("RGB", (height_upright, width_upright), color=(235, 242, 250))
    buf = io.BytesIO()
    raw_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    doc = pymupdf.open()
    page = doc.new_page(width=height_upright, height=width_upright)
    page.insert_image(page.rect, stream=png_bytes)
    out = doc.tobytes()
    doc.close()
    return out


class TestOpOpvReciepRotatedScanned(unittest.TestCase):
    def test_header_detector_matches_clean_and_noisy_dotmatrix_and_rejects_foreign(self):
        self.assertTrue(
            _has_op_opv_reciep_issue_cbal_headers(
                "ITEM OP OPV RECIEP PV ISSUE SV SVC C/BAL C/VAL"
            )
        )
        self.assertTrue(
            _has_op_opv_reciep_issue_cbal_headers(
                "rTEM oP OPV RECIEP NV BE TSSUE wide ; ieee C/BAL C/VAL"
            )
        )
        self.assertTrue(
            _has_op_opv_reciep_issue_cbal_headers(
                "ITEM ap OPY RECIEP PV BISSUE EN SVC EyBAL cyvyal"
            )
        )
        self.assertFalse(
            _has_op_opv_reciep_issue_cbal_headers(
                "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING M.EXP"
            )
        )
        self.assertFalse(
            _has_op_opv_reciep_issue_cbal_headers(
                "Item Name Pack BOX OPSTK OPV PURC PURCV SALE SALEV STOCK STOCKV"
            )
        )
        self.assertFalse(
            _has_op_opv_reciep_issue_cbal_headers(
                "PRODUCT DESC OPENING RECEIVE ISSUE CLOSING"
            )
        )

    def test_rotation_probe_detects_upright_and_blocks_mexp_hijack(self):
        pdf_bytes = _make_rotated_image_pdf_bytes(width_upright=300, height_upright=420)

        class FakeTess:
            @staticmethod
            def image_to_string(img, config=""):
                # Stored PDF is 420x300 (horizontal); 90° CCW yields portrait 300x420.
                w, h = img.size
                if h > w:
                    return (
                        "R.K.MEDICAL STORES\n"
                        "HIMALAYA WELLNESS::\n"
                        "From 27/8/2026 Upto 28/9/2026\n"
                        "ITEM OP OPV RECIEP PV ISSUE SV SVC C/BAL C/VAL\n"
                        "TOTAL 1653 227441 474 74154. 625 101865 94675. 1501 210712\n"
                        "Cr Note 7428.6"
                    )
                return "| ! . : | |"

        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0), alpha=False)
        page_png = pix.tobytes("png")
        doc.close()

        with (
            patch("services.sales_statement_extractor._a2z_tesseract", return_value=FakeTess()),
            patch(
                "services.sales_statement_extractor._ocr_marg_closing_mexp_preview",
                return_value="| ! . : | |",
            ),
            patch(
                "services.sales_extraction_runtime.sales_generate_content_via_vertex",
                side_effect=AssertionError("M.EXP should not call Gemini on foreign layout"),
            ),
        ):
            rot, probe = _ocr_op_opv_reciep_rotation_probe(page_png)
            self.assertEqual(rot, 90)
            self.assertTrue(_has_op_opv_reciep_issue_cbal_headers(probe))
            self.assertIsNone(
                extract_ssa_analysis_mexp_scanned_pdf(pdf_bytes, "R K MEDICAL STORES.pdf")
            )
            self.assertIsNone(
                _extract_marg_closing_mexp_photo(
                    page_png, "R K MEDICAL STORES.png", ".png", skip_ocr_gate=True
                )
            )

    def test_extract_sales_statement_end_to_end_preserves_printed_totals_and_svc(self):
        pdf_bytes = _make_rotated_image_pdf_bytes(width_upright=300, height_upright=420)
        seen_sizes = []

        class FakeTess:
            @staticmethod
            def image_to_string(img, config=""):
                w, h = img.size
                if h > w:
                    return (
                        "R.K.MEDICAL STORES\n"
                        "HIMALAYA WELLNESS::\n"
                        "From 27/8/2026 Upto 28/9/2026\n"
                        "ITEM OP OPV RECIEP PV ISSUE SV SVC C/BAL C/VAL\n"
                        "TOTAL 1653 227441 474 74154. 625 101865 94675. 1501 210712\n"
                        "Cr Note 7428.6"
                    )
                return ""

        mock_payload = {
            "stockist_name": "R.K. MEDICAL STORES",
            "stockist_address": "T.R.ROAD, BTAD, UDALGURI, TANGLA (ASSAM) DL.NO: DMG-912/913",
            "company_name": "HIMALAYA WELLNESS",
            "period_from": "2026-08-27",
            "period_to": "2026-09-28",
            "report_title": "Stock & Sales Statement",
            "line_items": [
                {
                    "product_name": "BONNISAN DROP",
                    "opening_qty": 73,
                    "opening_value": 4831.8,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 8,
                    "sales_value": 558.46,
                    "svc_value": 529.52,
                    "closing_qty": 65,
                    "closing_value": 4302.3,
                },
                {
                    "product_name": "BRESOL SYP",
                    "opening_qty": 65,
                    "opening_value": 9438.6,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 38,
                    "sales_value": 5664.2,
                    "svc_value": 5242.1,
                    "closing_qty": 27,
                    "closing_value": 3920.6,
                },
                {
                    "product_name": "HIORA K M/W",
                    "opening_qty": 7,
                    "opening_value": 589.05,
                    "receipts_qty": 50,
                    "receipts_value": 3997.1,
                    "sales_qty": 10,
                    "sales_value": 901.74,
                    "svc_value": 789.32,
                    "closing_qty": 46,
                    "closing_value": 3870.9,
                },
                {
                    "product_name": "LIV-52 DS SYP",
                    "opening_qty": 157,
                    "opening_value": 37219.0,
                    "receipts_qty": 175,
                    "receipts_value": 41487.0,
                    "sales_qty": 89,
                    "sales_value": 21919.0,
                    "svc_value": 20243.0,
                    "closing_qty": 244,
                    "closing_value": 57845.0,
                },
                {
                    "product_name": "Cr Note",
                    "opening_qty": 0,
                    "opening_value": 0.0,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 7428.6,
                    "svc_value": 0.0,
                    "closing_qty": 0,
                    "closing_value": 0.0,
                },
            ],
            "totals": {
                "opening_qty": 1653,
                "opening_value": 227441.0,
                "receipts_qty": 474,
                "receipts_value": 74154.0,
                "sales_qty": 625,
                "sales_value": 101865.0,
                "svc_value": 94675.0,
                "closing_qty": 1501,
                "closing_value": 210712.0,
            },
        }

        def fake_vertex(model, payload, timeout=120, label=""):
            import base64

            for part in payload["contents"][0]["parts"]:
                if "inline_data" in part:
                    raw = base64.b64decode(part["inline_data"]["data"])
                    with Image.open(io.BytesIO(raw)) as im:
                        seen_sizes.append(im.size)
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "candidates": [
                        {"content": {"parts": [{"text": json.dumps(mock_payload)}]}}
                    ]
                },
            )

        with (
            patch("services.sales_statement_extractor._a2z_tesseract", return_value=FakeTess()),
            patch(
                "services.sales_extraction_runtime.sales_generate_content_via_vertex",
                side_effect=fake_vertex,
            ),
        ):
            res = extract_sales_statement(pdf_bytes, "R K MEDICAL STORES.pdf")

        # Exactly one oriented Gemini call, with upright rotated dimensions (height > width).
        self.assertEqual(len(seen_sizes), 1)
        self.assertGreater(seen_sizes[0][1], seen_sizes[0][0])

        self.assertEqual(res["stockist_name"], "R.K. MEDICAL STORES")
        self.assertEqual(res["company_name"], "HIMALAYA WELLNESS")
        self.assertEqual(res["period_from"], "2026-08-27")
        self.assertEqual(res["period_to"], "2026-09-28")
        # Cr Note filtered out.
        self.assertEqual(len(res["line_items"]), 4)
        self.assertNotIn(
            "CR NOTE",
            [str(i.get("product_name") or "").upper() for i in res["line_items"]],
        )
        # SVC stays separate on item.extra and never overrides sales_value.
        bresol = res["line_items"][1]
        self.assertEqual(bresol["sales_qty"], 38.0)
        self.assertEqual(bresol["sales_value"], 5664.2)
        self.assertEqual(bresol["extra"]["svc_value"], 5242.1)
        self.assertEqual(bresol["closing_qty"], 27.0)
        self.assertEqual(bresol["closing_value"], 3920.6)

        totals = res["totals"]
        self.assertEqual(totals["opening_qty"], 1653.0)
        self.assertEqual(totals["opening_value"], 227441.0)
        self.assertEqual(totals["receipts_qty"], 474.0)
        self.assertEqual(totals["receipts_value"], 74154.0)
        self.assertEqual(totals["purchase_value"], 74154.0)
        self.assertEqual(totals["sales_qty"], 625.0)
        self.assertEqual(totals["sales_value"], 101865.0)
        self.assertEqual(totals["closing_qty"], 1501.0)
        self.assertEqual(totals["closing_value"], 210712.0)
        self.assertEqual(totals["extra"]["sales_qty"], 625.0)
        self.assertEqual(totals["extra"]["closing_qty"], 1501.0)
        self.assertEqual(totals["extra"]["svc_value"], 94675.0)
        self.assertEqual(totals["extra"]["extraction_method"], "op_opv_reciep_issue_vision")

    def test_cr_note_amount_cannot_replace_printed_sales_value(self):
        parsed = {
            "stockist_name": "R.K. MEDICAL STORES",
            "company_name": "HIMALAYA WELLNESS",
            "line_items": [
                {
                    "product_name": f"ITEM {idx}",
                    "opening_qty": 100,
                    "opening_value": 20000.0,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 50,
                    "sales_value": 20000.0,
                    "svc_value": 18000.0,
                    "closing_qty": 50,
                    "closing_value": 10000.0,
                }
                for idx in range(5)
            ],
            "totals": {
                "opening_qty": 500,
                "opening_value": 100000.0,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 250,
                "sales_value": 7428.6,
                "svc_value": 90000.0,
                "closing_qty": 250,
                "closing_value": 50000.0,
            },
        }
        res = _build_op_opv_reciep_result(
            parsed, filename="test.pdf", source_format="pdf"
        )
        self.assertIsNotNone(res)
        # Rejected 7428.6 Cr Note and fell back to line sum 100000.0.
        self.assertEqual(res["totals"]["sales_value"], 100000.0)

    def test_slashed_zero_total_resolution(self):
        parsed = {
            "stockist_name": "R.K. MEDICAL STORES",
            "company_name": "HIMALAYA WELLNESS",
            "line_items": [
                {
                    "product_name": f"ITEM {idx}",
                    "opening_qty": 300,
                    "opening_value": 40000.0,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "svc_value": 0.0,
                    "closing_qty": 300 if idx < 4 else 301,
                    "closing_value": 40000.0,
                }
                for idx in range(5)
            ],
            "totals": {
                "opening_qty": 1500,
                "opening_value": 200000.0,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 0,
                "sales_value": 0.0,
                "svc_value": 0.0,
                "closing_qty": 1561,  # Slashed zero '1501' misread as '1561'
                "closing_value": 200000.0,
            },
        }
        res = _build_op_opv_reciep_result(
            parsed, filename="test.pdf", source_format="pdf"
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["totals"]["closing_qty"], 1501.0)
        self.assertEqual(res["totals"]["extra"]["closing_qty"], 1501.0)

    def test_rotation_probe_skips_rotations_on_upright_decimal_sheet(self):
        img = Image.new("RGB", (400, 300), color=(240, 240, 240))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
        calls = []

        class FakeTess:
            @staticmethod
            def image_to_string(im, config=""):
                calls.append(im.size)
                return (
                    "HIORA K MOUTH WASH 150 ML 84.15 21 1767.15 25 2103.75 9 854.28 37 3113.55\n"
                    "TOTAL 1718 256967.53 595 92523.15 940 169607.55 1373 199133.43"
                )

        with patch("services.sales_statement_extractor._a2z_tesseract", return_value=FakeTess()):
            rot, text = _ocr_op_opv_reciep_rotation_probe(png_bytes)

        self.assertEqual(rot, 0)
        self.assertEqual(len(calls), 1)
        self.assertFalse(_has_op_opv_reciep_issue_cbal_headers(text))

    def test_extract_stock_table_vision_works_without_app_fastapi(self):
        import sys
        from services.stock_vision_table import extract_stock_table_vision

        img = Image.new("RGB", (300, 200), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        sample_table = {
            "tables": [
                {
                    "table_index": 0,
                    "column_count": 3,
                    "header_rows": [[{"col_index": 0, "text": "Product"}]],
                    "rows": [{"row_index": 0, "is_total_row": False, "cells": ["A", "1", "0"]}],
                    "proposed_mapping": [
                        {"col_index": 0, "field": "product_name", "confidence": 0.9},
                        {"col_index": 1, "field": "sales_qty", "confidence": 0.9},
                        {"col_index": 2, "field": "closing_qty", "confidence": 0.9},
                    ],
                }
            ]
        }
        fake_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(sample_table)}]}}
                ]
            },
        )
        with (
            patch.dict(sys.modules, {"app": None}),
            patch(
                "services.sales_extraction_runtime.sales_generate_content_via_vertex",
                return_value=fake_resp,
            ),
        ):
            out = extract_stock_table_vision([buf.getvalue()], {"label": "test_no_app"})
        self.assertIn("tables", out)


if __name__ == "__main__":
    unittest.main()
