"""OPENING STOCK|PURCHASES|TOTAL STOCK|SALES grids must not lock SSA qty/value.

Empty OCR + portrait-noise used to force OPENING/RECEIPT/ISSUE dump onto the
qty-only purchase sheet (TOTAL STOCK → sales_qty). Soft-reject + misfile
defer VISION_TABLE past portrait-noise.
"""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch

from PIL import Image

from services.sales_statement_extractor import (
    _peek_suggests_ssa_qty_value,
    _repair_ssa_analysis_item_from_physical_cells,
    _ssa_collapse_split_others_before_closing,
    _ssa_dump_items_look_like_purchase_qty_misfile,
    _ssa_dump_result_looks_like_purchase_qty_misfile,
    _ssa_fix_spurious_zero_total_shift,
    _ssa_qty_value_result_usable,
    _text_looks_like_ssa_purchase_qty_grid,
)


PURCHASE_QTY_CHROME = (
    "STOCK & SALES ANALYSIS (HIMALYA ZENDRA)\n"
    "ITEM DESCRIPTION OPENING STOCK PURCHASES SALE RETURN REPL./ OTHERS "
    "TOTAL STOCK SALES PURCHASE RETURN REPL./ OTHERS CLOSING STOCK RATE\n"
    "LIV 52 DROP 60ML 12 2100 0 0 2112 2026 0 0 86 97.94\n"
)


def _misfile_items():
    """TOTAL STOCK parked as sales_qty; closing wiped; no per-line VALUE."""
    return [
        {
            "product_name": "ARJUNA CAP",
            "opening_qty": 0.0,
            "receipts_qty": 720.0,
            "sales_qty": 720.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "CYSTONE CAP",
            "opening_qty": 32.0,
            "receipts_qty": 336.0,
            "sales_qty": 368.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "SEPTILIN TAB",
            "opening_qty": 65.0,
            "receipts_qty": 600.0,
            "sales_qty": 665.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "BONNISAN DROP",
            "opening_qty": 0.0,
            "receipts_qty": 56.0,
            "sales_qty": 56.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "GASEX TAB",
            "opening_qty": 10.0,
            "receipts_qty": 90.0,
            "sales_qty": 100.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "LUKOL TAB",
            "opening_qty": 5.0,
            "receipts_qty": 45.0,
            "sales_qty": 50.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "CONFIDO TAB",
            "opening_qty": 8.0,
            "receipts_qty": 42.0,
            "sales_qty": 50.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "LIV 52 DROP",
            "opening_qty": 0.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "CYSTONE TAB",
            "opening_qty": 0.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
        {
            "product_name": "CYSTONE FORTE TAB",
            "opening_qty": 0.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "closing_qty": 0.0,
            "opening_value": 0.0,
            "sales_value": 0.0,
            "closing_value": 0.0,
        },
    ]


class SsaPurchaseQtyGridHelpers(unittest.TestCase):
    def test_chrome_detected(self):
        self.assertTrue(_text_looks_like_ssa_purchase_qty_grid(PURCHASE_QTY_CHROME))
        self.assertFalse(
            _text_looks_like_ssa_purchase_qty_grid(
                "STOCK & SALES ANALYSIS OPENING RECEIPT ISSUE CLOSING DUMP VALUE"
            )
        )

    def test_peek_excludes_purchase_qty_grid(self):
        self.assertFalse(_peek_suggests_ssa_qty_value(PURCHASE_QTY_CHROME))
        self.assertTrue(
            _peek_suggests_ssa_qty_value(
                "STOCK & SALES ANALYSIS OPENING QTY OPENING VALUE"
            )
        )

    def test_misfile_items_total_as_sales(self):
        items = _misfile_items()
        self.assertTrue(_ssa_dump_items_look_like_purchase_qty_misfile(items))
        result = {
            "line_items": items,
            "totals": {"extra": {"extraction_method": "ssa_qty_value_vision"}},
        }
        self.assertTrue(_ssa_dump_result_looks_like_purchase_qty_misfile(result))
        self.assertFalse(_ssa_qty_value_result_usable(result))

    def test_flag_stub_without_items(self):
        stub = {
            "line_items": [],
            "totals": {"extra": {"ssa_dump_purchase_qty_grid": True}},
        }
        self.assertTrue(_ssa_dump_result_looks_like_purchase_qty_misfile(stub))


class SsaPurchaseQtyPhysicalRemap(unittest.TestCase):
    def test_spurious_zero_total_shift_liv52(self):
        # Vision: TOTAL=0, then TOTAL/SALES/CLOSING/RATE left-shifted.
        raw = ["12", "2100", "0", "0", "0", "2112", "2026", "86", "97.94"]
        fixed, changed = _ssa_fix_spurious_zero_total_shift(raw)
        self.assertTrue(changed)
        self.assertEqual(
            fixed, ["12", "2100", "0", "0", "2112", "2026", "0", "0", "86"]
        )

    def test_physical_remap_restores_sales_and_closing(self):
        item = {
            "product_name": "LIV 52 DROP",
            "opening_qty": 12.0,
            "receipts_qty": 2100.0,
            "sales_qty": 2112.0,  # TOTAL parked as sales
            "closing_qty": 97.94,  # RATE parked as closing
            "extra": {
                "physical_cells": {
                    "0": "LIV 52 DROP",
                    "1": "12",
                    "2": "2100",
                    "3": "0",
                    "4": "0",
                    "5": "0",
                    "6": "2112",
                    "7": "2026",
                    "8": "86",
                    "9": "97.94",
                }
            },
        }
        self.assertTrue(_repair_ssa_analysis_item_from_physical_cells(item))
        self.assertEqual(item["sales_qty"], 2026.0)
        self.assertEqual(item["closing_qty"], 86.0)
        self.assertEqual(item["opening_qty"], 12.0)
        self.assertEqual(item["receipts_qty"], 2100.0)

    def test_physical_remap_strips_comma_pack_before_shift(self):
        """OCR pack '200,ML' must not absorb opening; SEPTILIN-style shift."""
        item = {
            "product_name": "SEPTILIN TAB",
            "opening_qty": 0.0,
            "receipts_qty": 65.0,
            "sales_qty": 0.0,
            "closing_qty": 44.0,
            "extra": {
                "physical_cells": {
                    "0": "SEPTELIN SYP.",
                    "1": "200,ML",
                    "2": "65",
                    "3": "600",
                    "4": "0",
                    "5": "0",
                    "6": "0",
                    "7": "665",
                    "8": "621",
                    "9": "44",
                    "10": "173.58",
                }
            },
        }
        self.assertTrue(_repair_ssa_analysis_item_from_physical_cells(item))
        self.assertEqual(item["opening_qty"], 65.0)
        self.assertEqual(item["receipts_qty"], 600.0)
        self.assertEqual(item["sales_qty"], 621.0)
        self.assertEqual(item["closing_qty"], 44.0)
        self.assertEqual(item.get("packing"), "200,ML")

    def test_collapse_split_others_before_closing(self):
        """Vision splits REPL./OTHERS → extra 0 before CLOSING (BONNISAN-style)."""
        raw = ["53", "168", "0", "0", "221", "157", "0", "0", "0", "64", "57.10"]
        fixed, changed = _ssa_collapse_split_others_before_closing(raw)
        self.assertTrue(changed)
        self.assertEqual(
            fixed, ["53", "168", "0", "0", "221", "157", "0", "0", "64", "57.10"]
        )
        # Balanced 9-slot bodies must not drop a real closing zero path.
        ok, changed_ok = _ssa_collapse_split_others_before_closing(
            ["12", "2100", "0", "0", "2112", "2026", "0", "0", "86", "97.94"]
        )
        self.assertFalse(changed_ok)
        self.assertEqual(
            ok, ["12", "2100", "0", "0", "2112", "2026", "0", "0", "86", "97.94"]
        )

    def test_physical_remap_collapses_others_restores_sales(self):
        """Header-split SALE/TOTAL/STOCK left sales=0; physical has SALES at slot 6."""
        item = {
            "product_name": "BONNISAN SY.",
            "opening_qty": 53.0,
            "receipts_qty": 168.0,
            "sales_qty": 0.0,
            "closing_qty": 168.0,
            "extra": {
                "vision_column_headers": [
                    "ITEM DESCRIPTION",
                    "OPENING",
                    "PURCHASES",
                    "SALE",
                    "REPL./",
                    "OTHERS",
                    "TOTAL",
                    "STOCK",
                    "SALES",
                    "PURCHASE",
                    "REPL./",
                    "OTHERS",
                    "CLOSING",
                    "STOCK",
                    "RATE M. EXP",
                ],
                "physical_cells": {
                    "0": "BONNISAN SY.",
                    "1": "53",
                    "2": "168",
                    "3": "0",
                    "4": "0",
                    "5": "221",
                    "6": "157",
                    "7": "0",
                    "8": "0",
                    "9": "0",
                    "10": "64",
                    "11": "57.10",
                    "12": "2/29",
                },
            },
        }
        self.assertTrue(_repair_ssa_analysis_item_from_physical_cells(item))
        self.assertEqual(item["opening_qty"], 53.0)
        self.assertEqual(item["receipts_qty"], 168.0)
        self.assertEqual(item["sales_qty"], 157.0)
        self.assertEqual(item["closing_qty"], 64.0)
        self.assertTrue(item["extra"].get("ssa_physical_remap_others_collapsed"))


class SsaPurchaseQtySaleReturnHeader(unittest.TestCase):
    def test_bare_sale_before_repl_becomes_sale_return(self):
        from services.stock_vision_table import _repair_ssa_sale_return_before_repl

        columns = [
            {"col_index": 0, "header_text": "ITEM DESCRIPTION", "canonical": "product_name"},
            {"col_index": 1, "header_text": "OPENING", "canonical": "opening_qty"},
            {"col_index": 2, "header_text": "PURCHASES", "canonical": "purchase_qty"},
            {"col_index": 3, "header_text": "SALE", "canonical": "sales_qty"},
            {"col_index": 4, "header_text": "REPL./", "canonical": "ignore"},
            {"col_index": 5, "header_text": "OTHERS", "canonical": "ignore"},
            {"col_index": 6, "header_text": "TOTAL", "canonical": "total_qty"},
            {"col_index": 7, "header_text": "STOCK", "canonical": "ignore"},
            {"col_index": 8, "header_text": "SALES", "canonical": "sales_qty"},
            {"col_index": 9, "header_text": "CLOSING", "canonical": "closing_qty"},
        ]
        errors: list = []
        with patch.dict(os.environ, {"STOCK_VISION_SSA_PACK_SHIFT_GUARD": "true"}):
            out = _repair_ssa_sale_return_before_repl(columns, errors)
        self.assertEqual(out[3]["canonical"], "sales_return_qty")
        self.assertEqual(out[8]["canonical"], "sales_qty")
        self.assertIn("SSA_SALE_RETURN_BEFORE_REPL", errors)


class SsaPurchaseValueInRsFooter(unittest.TestCase):
    def test_value_in_rs_physical_does_not_steal_opening_as_sales(self):
        """Split headers parked SALES→total / CLOSING→sales; opening became SV."""
        from services.stock_vision_table import _remap_total_values_money_parked_in_qty

        row = {
            "product_name": "Value in Rs.",
            "opening_qty": 374424.0,
            "receipts_qty": 502435.0,
            "sales_qty": 346588.0,
            "closing_qty": 0.0,
            "sales_value": None,
            "extra": {
                "physical_cells": {
                    "0": "Value in Rs.",
                    "1": "374424",
                    "2": "502435",
                    "3": "2486",
                    "4": "0",
                    "5": "879345",
                    "6": "551622",
                    "7": "0",
                    "8": "346588",
                }
            },
        }
        _remap_total_values_money_parked_in_qty(row)
        self.assertEqual(row.get("opening_value"), 374424.0)
        self.assertEqual(row.get("sales_value"), 551622.0)
        self.assertEqual(row.get("closing_value"), 346588.0)
        self.assertIsNone(row.get("opening_qty"))
        self.assertIsNone(row.get("sales_qty"))
        self.assertTrue(row["extra"].get("ssa_purchase_value_footer_physical"))

    def test_total_quantity_physical_restores_sales_not_closing(self):
        from services.stock_vision_table import _remap_total_values_money_parked_in_qty

        row = {
            "product_name": "Total Quantity",
            "opening_qty": 2402.0,
            "receipts_qty": 3369.0,
            "sales_qty": 2311.0,  # closing stolen into sales
            "closing_qty": 0.0,
            "extra": {
                "physical_cells": {
                    "0": "Total Quantity",
                    "1": "2402",
                    "2": "3369",
                    "3": "13",
                    "4": "0",
                    "5": "5784",
                    "6": "3473",
                    "7": "0",
                    "8": "2311",
                }
            },
        }
        _remap_total_values_money_parked_in_qty(row)
        self.assertEqual(row.get("sales_qty"), 3473.0)
        self.assertEqual(row.get("closing_qty"), 2311.0)
        self.assertEqual(row.get("opening_qty"), 2402.0)

    def test_rate_slot_skips_multicol_value_in_rs_opening(self):
        from services.stock_vision_table import _remap_items_or_total_value_rate_slot_money

        row = {
            "product_name": "Value in Rs.",
            "opening_qty": 374424.0,
            "receipts_qty": 502435.0,
            "sales_value": None,
            "extra": {},
        }
        self.assertFalse(_remap_items_or_total_value_rate_slot_money(row))
        self.assertIsNone(row.get("sales_value"))
        self.assertEqual(row.get("opening_qty"), 374424.0)

    def test_footer_apply_overwrites_line_sum_with_value_in_rs(self):
        from services.stock_native_resolver import apply_universal_stock_footer_financials
        from services.stock_vision_table import _remap_total_values_money_parked_in_qty

        value_row = {
            "product_name": "Value in Rs.",
            "opening_qty": 374424.0,
            "receipts_qty": 502435.0,
            "sales_qty": 346588.0,
            "closing_qty": 0.0,
            "extra": {
                "physical_cells": {
                    "0": "Value in Rs.",
                    "1": "374424",
                    "2": "502435",
                    "3": "2486",
                    "4": "0",
                    "5": "879345",
                    "6": "551622",
                    "7": "0",
                    "8": "346588",
                }
            },
        }
        _remap_total_values_money_parked_in_qty(value_row)
        result = {
            "line_items": [{"product_name": "X", "sales_qty": 10.0, "sales_value": 0.0}],
            "totals": {
                "sales_value": 1821.0,
                "extra": {
                    "extraction_method": "vision_table",
                    "sales_value_source": "line_item_sum",
                    "vision_table_total_rows": [value_row],
                },
            },
        }
        apply_universal_stock_footer_financials(result)
        self.assertEqual(result["totals"].get("sales_value"), 551622.0)
        self.assertEqual(result["totals"].get("opening_value"), 374424.0)
        self.assertEqual(result["totals"].get("closing_value"), 346588.0)


class SsaPurchaseQtyGridVtRescue(unittest.TestCase):
    def test_dump_misfile_forces_vt_over_portrait_noise(self):
        from services import sales_statement_extractor as sse

        img = Image.new("RGB", (1200, 1920), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()

        misfile = {
            "source_file": "142.jpg",
            "source_format": "jpg",
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": _misfile_items(),
            "totals": {
                "extra": {
                    "extraction_method": "ssa_qty_value_vision",
                    "layout": "ssa_opening_receipt_issue_value",
                }
            },
        }

        vt_result = {
            "source_file": "142.jpg",
            "source_format": "jpg",
            "line_items": [
                {
                    "product_name": "LIV 52 DROP",
                    "packing": "60ML",
                    "opening_qty": 12.0,
                    "receipts_qty": 2100.0,
                    "sales_qty": 2026.0,
                    "closing_qty": 86.0,
                    "extra": {
                        "vision_column_headers": [
                            "ITEM DESCRIPTION",
                            "OPENING STOCK",
                            "PURCHASES",
                            "SALE RETURN",
                            "REPL./ OTHERS",
                            "TOTAL STOCK",
                            "SALES",
                            "PURCHASE RETURN",
                            "REPL./ OTHERS",
                            "CLOSING STOCK",
                            "RATE",
                        ],
                        "field_source": {
                            "opening_qty": "printed",
                            "sales_qty": "printed",
                            "closing_qty": "printed",
                        },
                    },
                }
            ],
            "totals": {
                "extra": {
                    "extraction_method": "vision_table",
                    "vision_table_final": True,
                    "layout": "stock_sales_analysis",
                    "valid_ratio": 1.0,
                    "row_status_counts": {"VALID": 1, "STRUCTURAL_ERROR": 0},
                }
            },
        }

        with patch.object(sse, "_ocr_image_to_text", return_value=""), patch.object(
            sse,
            "_extract_ssa_opening_receipt_issue_dump_image",
            return_value=misfile,
        ), patch(
            "services.stock_vision_table.vision_table_active_for", return_value=True
        ), patch(
            "services.stock_vision_table.run_vision_table_path",
            return_value={
                "status": "ok",
                "result": vt_result,
                "gemini_calls": 1,
                "gemini_budget": 2,
            },
        ), patch.object(
            sse, "_ssa_dump_portrait_noise_candidate", return_value=True
        ), patch(
            "services.stock_vision_table._needs_vertical_split", return_value=False
        ):
            result = sse._parse_image(data, "142.jpg", ".jpg")

        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "vision_table")
        liv = next(
            i
            for i in result["line_items"]
            if "LIV 52" in (i.get("product_name") or "").upper()
        )
        self.assertEqual(liv.get("sales_qty"), 2026.0)
        self.assertEqual(liv.get("closing_qty"), 86.0)


class SsaBogusExifUprightAndValueInRsRegression(unittest.TestCase):
    def _table_jpeg_with_exif6(self, *, horizontal_lines: bool) -> bytes:
        from PIL import ImageDraw

        im = Image.new("RGB", (1200, 900), color=(255, 255, 255))
        draw = ImageDraw.Draw(im)
        if horizontal_lines:
            # Horizontal ruled text-like bands → upright landscape pixels.
            for y in range(60, 860, 36):
                draw.rectangle((40, y, 1140, y + 6), fill=(25, 25, 25))
        else:
            # Vertical bands → become horizontal after valid Orientation=6 transpose.
            for x in range(60, 1140, 36):
                draw.rectangle((x, 40, x + 6, 860), fill=(25, 25, 25))
        exif = im.getexif()
        exif[274] = 6
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=92, exif=exif.tobytes())
        return buf.getvalue()

    def test_bogus_exif6_on_upright_landscape_is_skipped(self):
        from services import sales_statement_extractor as sse
        from services.stock_direct_vision import _exif_oriented_jpeg_bytes
        from services.stock_vision_table import _exif_orient_image_bytes

        data = self._table_jpeg_with_exif6(horizontal_lines=True)
        with Image.open(io.BytesIO(data)) as im:
            out_im, applied = sse.safe_exif_transpose_image(im)
        self.assertFalse(applied)
        self.assertEqual(out_im.size, (1200, 900))
        with patch.dict(
            os.environ,
            {
                "STOCK_VISION_EXIF_TRANSPOSE": "true",
                "STOCK_VISION_EXIF_SKIP_LANDSCAPE_BUFFER": "false",
            },
            clear=False,
        ):
            vt_bytes = _exif_orient_image_bytes(data)
        with Image.open(io.BytesIO(vt_bytes)) as vim:
            self.assertEqual(vim.size, (1200, 900))
        dv_bytes, dv_applied = _exif_oriented_jpeg_bytes(data)
        self.assertFalse(dv_applied)
        self.assertEqual(dv_bytes, data)
        self.assertFalse(sse._ssa_dump_portrait_noise_candidate(data, ""))

    def test_genuine_sideways_exif6_still_transposes(self):
        from services import sales_statement_extractor as sse
        from services.stock_vision_table import _exif_orient_image_bytes

        data = self._table_jpeg_with_exif6(horizontal_lines=False)
        with Image.open(io.BytesIO(data)) as im:
            out_im, applied = sse.safe_exif_transpose_image(im)
        self.assertTrue(applied)
        self.assertEqual(out_im.size, (900, 1200))
        vt_bytes = _exif_orient_image_bytes(data)
        with Image.open(io.BytesIO(vt_bytes)) as vim:
            self.assertEqual(vim.size, (900, 1200))

    def test_ssa_header_medical_store_and_nested_division_parens(self):
        from services.sales_statement_extractor import (
            _enrich_stock_statement_header_from_ocr,
            _ssa_analysis_header_stockist,
            empty_result,
        )

        ocr = (
            "| NEW LAXMI MEDICAL STORE a ole Ah\n"
            "IN FRONT OF CHC HOSPITAL\n"
            "STOCK & SALES ANALYSIS (HIMALAYA WELLNESS (OTX)) 01/10/2026 - 31/10/2026\n"
        )
        with patch.dict(
            os.environ, {"STOCK_SSA_ANALYSIS_HEADER_STOCKIST": "true"}, clear=False
        ):
            self.assertEqual(
                _ssa_analysis_header_stockist(ocr), "NEW LAXMI MEDICAL STORE"
            )
            res = empty_result("11d37198.jpg", "jpg")
            _enrich_stock_statement_header_from_ocr(res, ocr)
            self.assertEqual(res.get("stockist_name"), "NEW LAXMI MEDICAL STORE")
            self.assertEqual(res.get("company_name"), "HIMALAYA WELLNESS (OTX)")

    def test_ssa_header_authorised_user_beats_compusoft_partner(self):
        """Scrolled Marg SSA: Authorised User, not MASTER PARTNER / title-bar MARG ERP."""
        from services.sales_statement_extractor import (
            _enrich_stock_statement_header_from_ocr,
            _ssa_analysis_header_stockist,
            empty_result,
        )

        ocr = (
            "MARG ERP 9+ [Silver] TURKI-TURKI MEDICAL AGENCIES 2026-2027\n"
            "STOCK & SALES ANALYSIS (HIMALAYA WELLNESS (OTX)) 01/10/2026 - 26/10/2026\n"
            "Authorised MARG MASTER PARTNER: HONEY COMPUSOFT SOLUTION\n"
            "Authorised User: TURKI MEDICAL AGENCIES\n"
            "ITEM DESCRIPTION UE VALUE CLOSING DUMP\n"
        )
        with patch.dict(
            os.environ, {"STOCK_SSA_ANALYSIS_HEADER_STOCKIST": "true"}, clear=False
        ):
            self.assertEqual(
                _ssa_analysis_header_stockist(ocr), "TURKI MEDICAL AGENCIES"
            )
            res = empty_result("1000819744.jpg", "jpg")
            res["stockist_name"] = "HONEY COMPUSOFT SOLUTION"
            res["company_name"] = "HIMALAYA WELLNESS (OTX)"
            _enrich_stock_statement_header_from_ocr(res, ocr)
            self.assertEqual(res.get("stockist_name"), "TURKI MEDICAL AGENCIES")
            self.assertEqual(res.get("company_name"), "HIMALAYA WELLNESS (OTX)")

    def test_ssa_header_ocr_split_title_peels_agency_from_partner(self):
        """Monitor OCR: split SSA title + MASTER PARTNER line still yields agency."""
        from services.sales_statement_extractor import (
            _enrich_stock_statement_header_from_ocr,
            _ssa_analysis_header_stockist,
            empty_result,
        )

        ocr = (
            "PY MARG ERP A 'Stver-2 UnerfVer 7\n"
            "= TURK MEDICAL AGENCE\n"
            "STOCK CATES ANALYCTS ner -\n"
            "& SALES ANALYSIS (HIMALAYA WELLNESS (OTX)) SE\n"
            "Ashvagandha Tab\n"
            "Aatrorned MARC MASTER PARTNER F AA TURKI MEDICAL AGENCIES\n"
            "HONEY COMPUSOFT SOLUTION\n"
            "Help Line\n"
        )
        with patch.dict(
            os.environ, {"STOCK_SSA_ANALYSIS_HEADER_STOCKIST": "true"}, clear=False
        ):
            self.assertEqual(
                _ssa_analysis_header_stockist(ocr), "TURKI MEDICAL AGENCIES"
            )
            res = empty_result("1000819744.jpg", "jpg")
            res["stockist_name"] = (
                "Seerred MARC MASTER PARTS is As TURKI MEDICAL AGENCIES A"
            )
            _enrich_stock_statement_header_from_ocr(res, ocr)
            self.assertEqual(res.get("stockist_name"), "TURKI MEDICAL AGENCIES")

    def test_value_in_rs_rate_slot_skip_and_values_four_opening_steal_fix(self):
        from services.stock_native_resolver import apply_universal_stock_footer_financials
        from services.stock_vision_table import (
            _compare_line_sums_to_printed_total,
            _remap_items_or_total_value_rate_slot_money,
        )

        row = {
            "product_name": "Value in Rs.",
            "opening_qty": 225901.0,
            "receipts_qty": None,
            "sales_qty": None,
            "closing_qty": None,
            "extra": {"ssa_purchase_value_footer_physical": True},
        }
        self.assertFalse(_remap_items_or_total_value_rate_slot_money(row))
        self.assertIsNone(row.get("sales_value"))

        # Even if a prior fallback put opening into sales_value, values_four fixes it.
        res = {
            "line_items": [{"product_name": "X", "opening_qty": 156.0, "sales_qty": 13.0, "closing_qty": 143.0}],
            "totals": {
                "opening_value": 225901.0,
                "sales_value": 225901.0,
                "closing_value": 198955.0,
                "extra": {
                    "sales_value_source": "total_value_footer",
                    "vision_table_total_rows": [],
                },
            },
        }
        footer_ocr = "Value in Rs. 225901 0 0 0 225901 25091 0 0 198955\n"
        apply_universal_stock_footer_financials(res, text=footer_ocr)
        self.assertEqual(res["totals"]["sales_value"], 25091.0)
        self.assertEqual(res["totals"]["closing_value"], 198955.0)

        qty_footer = {
            "product_name": "Quantity",
            "opening_qty": 156.0,
            "receipts_qty": 0.0,
            "sales_qty": 13.0,
            "closing_qty": 143.0,
            "extra": {"ssa_purchase_qty_footer_physical": True},
        }
        val_footer = {
            "product_name": "Value in Rs.",
            "opening_value": 225901.0,
            "sales_value": 25091.0,
            "closing_value": 198955.0,
            "extra": {"ssa_purchase_value_footer_physical": True},
        }
        cmp_out = _compare_line_sums_to_printed_total(
            res["line_items"], [qty_footer, val_footer]
        )
        self.assertTrue(cmp_out["ok"])
        self.assertEqual(cmp_out["discrepancies"], {})

    def test_ssa_purchase_qty_grid_escalates_vt_model_to_flash(self):
        from services import sales_statement_extractor as sse

        img = Image.new("RGB", (1200, 900), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()
        captured = {}

        def _fake_vt(file_bytes, input_type, ctx):
            captured.update(ctx)
            return {
                "status": "ok",
                "result": {
                    "line_items": [
                        {
                            "product_name": "ASHWAGANDHA TAB",
                            "opening_qty": 156.0,
                            "receipts_qty": 0.0,
                            "sales_qty": 13.0,
                            "closing_qty": 143.0,
                            "extra": {"field_source": {"opening_qty": "printed", "sales_qty": "printed", "closing_qty": "printed"}},
                        }
                    ],
                    "totals": {"extra": {"extraction_method": "vision_table", "vision_table_final": True}},
                },
                "gemini_calls": 1,
                "gemini_budget": 2,
            }

        with patch.object(sse, "_ocr_image_to_text", return_value=PURCHASE_QTY_CHROME), patch(
            "services.stock_vision_table.vision_table_active_for", return_value=True
        ), patch(
            "services.stock_vision_table.run_vision_table_path", side_effect=_fake_vt
        ):
            sse._parse_image(data, "11d37198.jpg", ".jpg")
        self.assertEqual(
            captured.get("model"),
            os.getenv("STOCK_VISION_RECOVERY_MODEL", "gemini-2.5-flash"),
        )


if __name__ == "__main__":
    unittest.main()
