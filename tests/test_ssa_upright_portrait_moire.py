"""Tests for upright portrait SSA tables with noisy/moiré OCR.

Covers:
1. Horizontal text-row projection check keeps upright portrait photos upright
   while still rotating sideways portrait photos and blank synthetic buffers.
2. SSA dump repair does not rewrite static opening==closing rows to receipts
   on multi-movement OPENING|RECEIPT|ISSUE|CLOSING sheets, and does not infer
   opening_qty that contradicts printed opening_value vs closing unit rate.
3. Noisy/unreadable portrait photos flagged by _ssa_dump_portrait_noise_candidate
   must not be hijacked by LstSL/Op_Stk before _extract_ssa_opening_receipt_issue_dump_image.
4. _extract_ssa_opening_receipt_issue_dump_image retries and escalates to
   gemini-2.5-flash (thinkingBudget=0) when footer drift/identity breaks persist.
"""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from services import sales_statement_extractor as sse
from tests.gemini_offline import ensure_gemini_offline_guard


def _render_portrait_table_jpeg(*, sideways: bool = False, with_moire: bool = True) -> bytes:
    """Render a synthetic portrait JPEG with horizontal (or sideways) text rows."""
    w, h = (900, 1200) if not sideways else (1200, 900)
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)
    # Draw crisp dark horizontal text-like bands and numbers
    for y in range(180, h - 140, 38):
        draw.rectangle([70, y, 260, y + 12], fill=(20, 20, 20))
        for x in range(320, w - 80, 75):
            draw.rectangle([x, y, x + 36, y + 12], fill=(30, 30, 30))
    if with_moire and not sideways:
        # Vertical subpixel moiré bars across the frame
        for x in range(0, w, 9):
            draw.line([(x, 0), (x, h)], fill=(210, 220, 235), width=1)
    if sideways:
        # Rotate upright wide table into a portrait buffer (90 deg CW -> text runs vertically)
        img = img.rotate(-90, expand=True)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _fake_resp(payload: dict):
    class _R:
        def json(self) -> dict:
            return {
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(payload)}]}}
                ]
            }

    return _R()


class TestSsaUprightPortraitMoire(unittest.TestCase):
    def setUp(self) -> None:
        ensure_gemini_offline_guard()

    def test_ensure_landscape_keeps_upright_portrait_and_rotates_sideways(self):
        upright_bytes = _render_portrait_table_jpeg(sideways=False, with_moire=True)
        out_u, rotated_u = sse._ssa_dump_ensure_landscape_bytes(upright_bytes)
        self.assertFalse(rotated_u)
        self.assertEqual(out_u, upright_bytes)

        sideways_bytes = _render_portrait_table_jpeg(sideways=True, with_moire=False)
        out_s, rotated_s = sse._ssa_dump_ensure_landscape_bytes(sideways_bytes)
        self.assertTrue(rotated_s)
        with Image.open(io.BytesIO(out_s)) as im:
            self.assertGreater(im.width, im.height)

        # Synthetic blank white portrait buffer keeps existing 90-deg rotation behavior
        blank = Image.new("RGB", (600, 800), "white")
        buf = io.BytesIO()
        blank.save(buf, format="JPEG")
        out_b, rotated_b = sse._ssa_dump_ensure_landscape_bytes(buf.getvalue())
        self.assertTrue(rotated_b)
        with Image.open(io.BytesIO(out_b)) as im_b:
            self.assertEqual(im_b.size, (800, 600))

    def test_repair_preserves_static_opening_on_movement_sheet_and_skips_contradicting_infer(self):
        items = [
            {
                "product_name": "BONNISAN DROPS",
                "opening_qty": 46,
                "opening_value": 3044.74,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 0,
                "sales_value": 0.0,
                "closing_qty": 46,
                "closing_value": 3044.74,
                "extra": {},
            },
            {
                "product_name": "BRESOL TABLET",
                "opening_qty": 29,
                "opening_value": 4857.50,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 23,
                "sales_value": 4000.29,
                "closing_qty": 6,
                "closing_value": 1005.00,
                "extra": {},
            },
            {
                "product_name": "CYSTONE FORT TABS 30'S",
                "opening_qty": 78,
                "opening_value": 8376.42,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 8,
                "sales_value": 889.16,
                "closing_qty": 70,
                "closing_value": 7517.30,
                "extra": {},
            },
            {
                "product_name": "HIORA K TOOTH PASTE",
                "opening_qty": 0,
                "opening_value": 864.48,
                "receipts_qty": 0,
                "receipts_value": 0.0,
                "sales_qty": 0,
                "sales_value": 0.0,
                "closing_qty": 4,
                "closing_value": 432.24,
                "extra": {},
            },
        ]
        repaired = sse._ssa_dump_repair_items(items)
        bon = repaired[0]
        self.assertEqual(bon["opening_qty"], 46)
        self.assertEqual(bon["receipts_qty"], 0)
        hiora = repaired[3]
        # 4 * (432.24/4) = 432.24 != 864.48 -> must NOT invent opening_qty=4
        self.assertEqual(hiora["opening_qty"], 0)

    def test_noisy_portrait_noise_skips_lstsl_and_opstk_before_ssa(self):
        upright_bytes = _render_portrait_table_jpeg(sideways=False, with_moire=True)
        ssa_res = sse.empty_result("moire.jpg", "jpg")
        ssa_res["report_title"] = "STOCK & SALES ANALYSIS"
        ssa_res["stockist_name"] = "THE GAYA PHARMA"
        ssa_res["line_items"] = [
            {
                "product_name": "BRESOL TABLET",
                "opening_qty": 29.0,
                "opening_value": 4857.50,
                "receipts_qty": 0.0,
                "receipts_value": 0.0,
                "sales_qty": 23.0,
                "sales_value": 4000.29,
                "closing_qty": 6.0,
                "closing_value": 1005.00,
                "extra": {"opening_value": 4857.50},
            }
        ]
        ssa_res["totals"] = {
            "sales_value": 4000.29,
            "closing_value": 1005.00,
            "extra": {"sales_qty": 23.0, "opening_qty": 29.0, "closing_qty": 6.0},
        }
        lstsl_calls = []
        op_stk_calls = []

        with patch.object(sse, "_ocr_image_to_text", return_value="| ! i . : !"), patch.object(
            sse, "_ssa_dump_portrait_noise_candidate", return_value=True
        ), patch.object(
            sse, "_extract_lstsl_open_recd_vision", side_effect=lambda *a, **k: lstsl_calls.append(1) or None
        ), patch.object(
            sse, "_extract_op_stk_rcpts_stock_sale_vision", side_effect=lambda *a, **k: op_stk_calls.append(1) or None
        ), patch.object(
            sse, "_extract_ssa_opening_receipt_issue_dump_image", return_value=ssa_res
        ):
            out = sse._parse_image(upright_bytes, "moire.jpg", ".jpg")

        self.assertEqual(lstsl_calls, [])
        self.assertEqual(op_stk_calls, [])
        self.assertIsNotNone(out)
        self.assertEqual(out["totals"]["sales_value"], 4000.29)
        self.assertEqual(out["line_items"][0]["sales_qty"], 23.0)

    def test_ssa_dump_escalates_to_flash_on_footer_drift(self):
        upright_bytes = _render_portrait_table_jpeg(sideways=False, with_moire=True)
        drifted_lite = {
            "stockist_name": "THE GAYA PHARMA",
            "company_name": "HIMALAYA ZANDRA",
            "period_from": "2026-09-01",
            "period_to": "2026-09-30",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS",
                    "packing": "1*30ML",
                    "opening_qty": 46,
                    "opening_value": 3044.74,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 46,
                    "closing_value": 3044.74,
                },
                {
                    "product_name": "BRESOL TABLET",
                    "packing": "60'S",
                    "opening_qty": 29,
                    "opening_value": 4857.50,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 23,
                    "sales_value": 4000.29,
                    "closing_qty": 6,
                    "closing_value": 1005.00,
                },
                {
                    "product_name": "GERIFORTE SYP 200ML",
                    "packing": "1*200ML",
                    "opening_qty": 0,
                    "opening_value": 0.0,
                    "receipts_qty": 100,
                    "receipts_value": 10806.00,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 104,
                    "closing_value": 10990.50,
                },
                {
                    "product_name": "HIORA K TOOTH PASTE",
                    "packing": "1*100GM",
                    "opening_qty": 0,
                    "opening_value": 864.48,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 4,
                    "closing_value": 432.24,
                },
            ],
            "totals": {
                "sales_value": 14990.79,
                "closing_value": 4481.98,
                "extra": {
                    "opening_qty": 83,
                    "opening_value": 8766.72,
                    "receipts_qty": 100,
                    "receipts_value": 10806.00,
                    "sales_qty": 127,
                    "closing_qty": 56,
                },
            },
        }
        clean_flash = {
            "stockist_name": "THE GAYA PHARMA",
            "company_name": "HIMALAYA ZANDRA",
            "period_from": "2026-09-01",
            "period_to": "2026-09-30",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS",
                    "packing": "1*30ML",
                    "opening_qty": 46,
                    "opening_value": 3044.74,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 46,
                    "closing_value": 3044.74,
                },
                {
                    "product_name": "BRESOL TABLET",
                    "packing": "60'S",
                    "opening_qty": 29,
                    "opening_value": 4857.50,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 23,
                    "sales_value": 4000.29,
                    "closing_qty": 6,
                    "closing_value": 1005.00,
                },
                {
                    "product_name": "GERIFORTE SYP 200ML",
                    "packing": "1*200ML",
                    "opening_qty": 0,
                    "opening_value": 0.0,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 0,
                    "closing_value": 0.0,
                },
                {
                    "product_name": "HIORA K TOOTH PASTE",
                    "packing": "1*100GM",
                    "opening_qty": 8,
                    "opening_value": 864.48,
                    "receipts_qty": 100,
                    "receipts_value": 10806.00,
                    "sales_qty": 104,
                    "sales_value": 10990.50,
                    "closing_qty": 4,
                    "closing_value": 432.24,
                },
            ],
            "totals": {
                "sales_value": 14990.79,
                "closing_value": 4481.98,
                "extra": {
                    "opening_qty": 83,
                    "opening_value": 8766.72,
                    "receipts_qty": 100,
                    "receipts_value": 10806.00,
                    "sales_qty": 127,
                    "closing_qty": 56,
                },
            },
        }
        seen_calls = []

        def _fake_vertex(*, model, payload, timeout=90):
            seen_calls.append(
                (model, (payload.get("generationConfig") or {}).get("thinkingConfig"))
            )
            if "flash-lite" in model:
                return _fake_resp(drifted_lite)
            return _fake_resp(clean_flash)

        with patch.object(sse, "_ssa_qty_value_geometry_parse", return_value=None), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=_fake_vertex,
        ):
            out = sse._extract_ssa_opening_receipt_issue_dump_image(
                upright_bytes, "moire.jpg", ".jpg", skip_ocr_gate=True
            )

        self.assertIsNotNone(out)
        assert out is not None
        self.assertGreaterEqual(len(seen_calls), 2)
        self.assertEqual(seen_calls[-1][0], "gemini-2.5-flash")
        self.assertEqual(
            seen_calls[-1][1], {"thinkingBudget": 0, "includeThoughts": False}
        )
        items = {it["product_name"]: it for it in out["line_items"]}
        self.assertEqual(items["BONNISAN DROPS"]["opening_qty"], 46)
        self.assertEqual(items["HIORA K TOOTH PASTE"]["sales_qty"], 104)
        self.assertEqual(items["HIORA K TOOTH PASTE"]["sales_value"], 10990.50)
        self.assertTrue(out["totals"]["extra"].get("ssa_dump_flash_escalated"))

    def test_balanced_movement_oric_not_misclassified_as_sale_closing_only(self):
        # Even when dump_qty is absent and only 1 row has receipts, multiple
        # balanced opening+sales movement rows must not mark sale_closing_only.
        items = [
            {
                "product_name": f"SKU{i}",
                "opening_qty": 30 + i,
                "receipts_qty": 0,
                "sales_qty": 4,
                "sales_value": 500.0,
                "closing_qty": 26 + i,
                "closing_value": 3000.0,
                "extra": {},
            }
            for i in range(6)
        ] + [
            # Simulated partial slide errors on 2 rows
            {
                "product_name": "BROKEN1",
                "opening_qty": 46,
                "receipts_qty": 0,
                "sales_qty": 0,
                "sales_value": 0.0,
                "closing_qty": 16,
                "closing_value": 3044.74,
                "extra": {},
            },
            {
                "product_name": "BROKEN2",
                "opening_qty": 0,
                "receipts_qty": 0,
                "sales_qty": 0,
                "sales_value": 0.0,
                "closing_qty": 4,
                "closing_value": 432.24,
                "extra": {},
            },
        ]
        self.assertFalse(sse._ssa_dump_items_look_like_sale_closing_only(items))

    def test_top_crop_recovers_missing_leading_row_under_banner(self):
        upright_bytes = _render_portrait_table_jpeg(sideways=False, with_moire=True)
        broken_lite = {
            "stockist_name": "THE GAYA PHARMA",
            "company_name": "HIMALAYA ZANDRA",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS",
                    "opening_qty": 46,
                    "opening_value": 3044.74,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 16,
                    "closing_value": 3044.74,
                },
                {
                    "product_name": "BONNISAN LIQ 200ML",
                    "opening_qty": 24,
                    "opening_value": 2431.44,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 24,
                    "closing_value": 2431.44,
                },
                {
                    "product_name": "BRESOL TABLET",
                    "opening_qty": 29,
                    "opening_value": 4857.50,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 23,
                    "sales_value": 4000.29,
                    "closing_qty": 6,
                    "closing_value": 1005.00,
                },
            ],
            "totals": {
                "sales_value": 4000.29,
                "closing_value": 6481.18,
                "extra": {
                    "opening_qty": 99,
                    "opening_value": 10333.68,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 23,
                    "closing_qty": 76,
                },
            },
        }
        flash_missing_first = {
            "stockist_name": "THE GAYA PHARMA",
            "company_name": "HIMALAYA ZANDRA",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": broken_lite["line_items"][1:],
            "totals": broken_lite["totals"],
        }
        top_crop_payload = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS",
                    "opening_qty": 46,
                    "opening_value": 3044.74,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 46,
                    "closing_value": 3044.74,
                    "extra": {"dump_qty": 46},
                },
                broken_lite["line_items"][1],
            ],
        }

        call_idx = {"n": 0}

        def _fake_vertex(*, model, payload, timeout=90):
            call_idx["n"] += 1
            if "flash-lite" in model:
                return _fake_resp(broken_lite)
            if call_idx["n"] == 2 or "top product rows" not in payload["contents"][0]["parts"][0]["text"].lower():
                return _fake_resp(flash_missing_first)
            return _fake_resp(top_crop_payload)

        with patch.object(sse, "_ssa_qty_value_geometry_parse", return_value=None), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=_fake_vertex,
        ):
            out = sse._extract_ssa_opening_receipt_issue_dump_image(
                upright_bytes, "moire.jpg", ".jpg", skip_ocr_gate=True
            )

        self.assertIsNotNone(out)
        assert out is not None
        names = [it["product_name"] for it in out["line_items"]]
        self.assertEqual(names, ["BONNISAN DROPS", "BONNISAN LIQ 200ML", "BRESOL TABLET"])
        self.assertEqual(out["line_items"][0]["opening_qty"], 46)
        self.assertEqual(out["line_items"][0]["closing_qty"], 46)
        self.assertEqual(out["line_items"][0]["extra"]["dump_qty"], 46)

    def test_top_crop_fixes_digit_typo_on_first_row_closing_footer_shortage(self):
        upright_bytes = _render_portrait_table_jpeg(sideways=False, with_moire=True)
        typo_16 = {
            "stockist_name": "THE GAYA PHARMA",
            "company_name": "HIMALAYA ZANDRA",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS",
                    "opening_qty": 16,
                    "opening_value": 3044.74,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 16,
                    "closing_value": 3044.74,
                    "extra": {"dump_qty": 16},
                },
                {
                    "product_name": "BONNISAN LIQ 200ML",
                    "opening_qty": 24,
                    "opening_value": 2431.44,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 24,
                    "closing_value": 2431.44,
                    "extra": {"dump_qty": 24},
                },
                {
                    "product_name": "BRESOL TABLET",
                    "opening_qty": 29,
                    "opening_value": 4857.50,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 23,
                    "sales_value": 4000.29,
                    "closing_qty": 6,
                    "closing_value": 1005.00,
                    "extra": {"dump_qty": 6},
                },
            ],
            "totals": {
                "sales_value": 4000.29,
                "closing_value": 6481.18,
                "extra": {
                    "opening_qty": 99,
                    "opening_value": 10333.68,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 23,
                    "closing_qty": 76,
                },
            },
        }
        top_fixed = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": [
                {
                    "product_name": "BONNISAN DROPS",
                    "opening_qty": 46,
                    "opening_value": 3044.74,
                    "receipts_qty": 0,
                    "receipts_value": 0.0,
                    "sales_qty": 0,
                    "sales_value": 0.0,
                    "closing_qty": 46,
                    "closing_value": 3044.74,
                    "extra": {"dump_qty": 46},
                },
                typo_16["line_items"][1],
            ],
        }

        def _fake_vertex(*, model, payload, timeout=90):
            txt = payload["contents"][0]["parts"][0]["text"].lower()
            if "flash-lite" in model:
                return _fake_resp(typo_16)
            if "top product rows" in txt:
                return _fake_resp(top_fixed)
            return _fake_resp(typo_16)

        with patch.object(sse, "_ssa_qty_value_geometry_parse", return_value=None), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=_fake_vertex,
        ):
            out = sse._extract_ssa_opening_receipt_issue_dump_image(
                upright_bytes, "moire.jpg", ".jpg", skip_ocr_gate=True
            )

        self.assertIsNotNone(out)
        assert out is not None
        bon = out["line_items"][0]
        self.assertEqual(bon["opening_qty"], 46)
        self.assertEqual(bon["closing_qty"], 46)
        self.assertEqual(bon["extra"]["dump_qty"], 46)

    def test_extraction_cache_check_never_imports_tests_or_blocks_vertex(self):
        import os
        import subprocess
        import sys
        from pathlib import Path

        env = dict(os.environ)
        env["ENABLE_EXTRACTION_CACHE"] = "true"
        env.pop("STOCK_TEST_ALLOW_LIVE_GEMINI", None)
        code = (
            "import sys, services.sales_statement_extractor as sse, "
            "services.vertex_gemini_client as vgc; "
            "active = sse._extraction_result_cache_active(); "
            "assert active is True, active; "
            "assert 'tests' not in sys.modules, list(k for k in sys.modules if k.startswith('tests')); "
            "assert not getattr(vgc.generate_content_via_vertex, '_stock_gemini_offline_guard', False)"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"stdout={proc.stdout!r} stderr={proc.stderr!r}",
        )


if __name__ == "__main__":
    unittest.main()
