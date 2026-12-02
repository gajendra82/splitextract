"""MR Report / Stock and Sales: OPENING STK QTY|…|CLOSING VALUE (PUR RATE).

Landscape photos with bogus EXIF Orientation=6 must not be rotated to portrait.
Header aliases and bare OPENING|OPENING qty|value pairs must resolve.
"""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch

from PIL import Image

from services.sales_statement_extractor import (
    _headers_look_like_opening_stk_pur_free,
    _item_looks_like_ssa_qty_value_dump,
    _result_looks_like_ssa_analysis,
)
from services.stock_header_resolver import parse_number, resolve_columns
from services.stock_native_resolver import _footer_financials_from_vision_total_rows
from services.stock_vision_table import (
    _exif_orient_image_bytes,
    _is_non_product_vision_row,
    _looks_stock_qty_token,
    _normalize_product_key,
    _peel_pack_rate_total_absorbed_into_last_sku,
    _recover_product_name_from_serial_cell,
    _repair_opening_stk_item_from_physical_cells,
    _repair_opening_stk_no_movement_sales_mirror,
    _repair_paisa_parked_in_qty_fields,
    _repair_pur_free_sale_closing_left_shift,
    _repair_qty_copied_into_value_fields,
    build_table_prompt,
)


def _cells(*texts: str):
    return [
        {"text": t, "x_center": None, "col_index": i, "subheader_text": None}
        for i, t in enumerate(texts)
    ]


def _jpeg_with_orientation(w: int, h: int, orientation: int) -> bytes:
    im = Image.new("RGB", (w, h), color=(255, 255, 255))
    exif = im.getexif()
    exif[274] = orientation
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90, exif=exif.tobytes())
    return buf.getvalue()


class MrReportOpeningStkQtyValueTests(unittest.TestCase):
    def test_aliases_opening_stk_and_closing_value_pur_rate(self):
        result = resolve_columns(
            _cells(
                "SNO.",
                "ITEM NAME",
                "PACK/SIZE",
                "OPENING STK QTY",
                "OPENING VALUE",
                "PURCHASE QTY",
                "PURCHASE VALUE",
                "PUR FREE QTY",
                "SALE QTY",
                "SALE VALUE",
                "SALE FREE QTY",
                "CLOSING STOCK",
                "CLOSING VALUE (PUR RATE)",
            )
        )
        by = {c["col_index"]: c["canonical"] for c in result["columns"]}
        self.assertEqual(by[3], "opening_qty")
        self.assertEqual(by[4], "opening_value")
        self.assertEqual(by[5], "purchase_qty")
        self.assertEqual(by[6], "purchase_value")
        self.assertEqual(by[7], "free_in_qty")
        self.assertEqual(by[8], "sales_qty")
        self.assertEqual(by[9], "sales_value")
        self.assertEqual(by[10], "free_out_qty")
        self.assertEqual(by[11], "closing_qty")
        self.assertEqual(by[12], "closing_value")

    def test_bare_opening_purchase_pair_promotes_value(self):
        """Vision flattens OPENING STK QTY|OPENING VALUE into two OPENING labels."""
        result = resolve_columns(
            _cells(
                "ITEM NAME",
                "OPENING",
                "OPENING",
                "PURCHASE",
                "PURCHASE",
                "PUR FREE",
                "SALE QTY",
                "SALE VALUE",
                "SALE FREE",
                "CLOSING",
                "CLOSING VALUE",
            )
        )
        by = {c["col_index"]: c for c in result["columns"]}
        self.assertEqual(by[1]["canonical"], "opening_qty")
        self.assertEqual(by[2]["canonical"], "opening_value")
        self.assertEqual(by[2]["reason"], "adjacent_qty_value_pair")
        self.assertEqual(by[3]["canonical"], "purchase_qty")
        self.assertEqual(by[4]["canonical"], "purchase_value")
        self.assertEqual(by[4]["reason"], "adjacent_qty_value_pair")
        self.assertEqual(by[5]["canonical"], "free_in_qty")
        self.assertEqual(by[8]["canonical"], "free_out_qty")
        self.assertEqual(by[9]["canonical"], "closing_qty")
        self.assertEqual(by[10]["canonical"], "closing_value")

    def test_mr_report_aliases_survive_group_wise_flags(self):
        """Qty|Value|Free MR headers must not be rewritten as OpValue mid roles.

        Regression: STOCK_HEADER_GROUP_WISE_* flags remapped PURCHASE VALUE →
        free_in_qty and SALE VALUE → free_out_qty after consolidation.
        """
        with patch.dict(
            os.environ,
            {
                "STOCK_HEADER_GROUP_WISE_SEQUENCE": "true",
                "STOCK_HEADER_GROUP_WISE_OPVALUE_SEQUENCE": "true",
            },
            clear=False,
        ):
            result = resolve_columns(
                _cells(
                    "SNO.",
                    "ITEM NAME",
                    "PACK/SIZE",
                    "OPENING STK QTY",
                    "OPENING VALUE",
                    "PURCHASE QTY",
                    "PURCHASE VALUE",
                    "PUR FREE QTY",
                    "SALE QTY",
                    "SALE VALUE",
                    "SALE FREE QTY",
                    "CLOSING STOCK",
                    "CLOSING VALUE (PUR RATE)",
                )
            )
        by = {c["col_index"]: c["canonical"] for c in result["columns"]}
        self.assertEqual(by[6], "purchase_value")
        self.assertEqual(by[7], "free_in_qty")
        self.assertEqual(by[9], "sales_value")
        self.assertEqual(by[10], "free_out_qty")
        codes = {
            e.get("code")
            for e in (result.get("errors") or [])
            if isinstance(e, dict)
        }
        self.assertNotIn("GROUP_WISE_OPVALUE_SEQUENCE", codes)
        self.assertNotIn("GROUP_WISE_OPVALUE_INSERT_RTN", codes)

    def test_opvalue_free_mid_still_remaps_when_pairs_look_present(self):
        """Purchase|Free|Value OpValue grids must keep Sahil Free-mid remap."""
        with patch.dict(
            os.environ,
            {
                "STOCK_HEADER_GROUP_WISE_OPVALUE_SEQUENCE": "true",
            },
            clear=False,
        ):
            result = resolve_columns(
                _cells(
                    "Product",
                    "Op.Stock",
                    "OpValue",
                    "Purchase",
                    "Free",
                    "Purchase",
                    "Sales",
                    "Free",
                    "Sales",
                    "Cl.Stock",
                    "Cl Value",
                )
            )
        canons = [c["canonical"] for c in result["columns"]]
        self.assertIn("opening_value", canons)
        self.assertIn("purchase_qty", canons)
        self.assertIn("free_in_qty", canons)
        self.assertIn("purchase_value", canons)
        # Free must sit between purchase qty and purchase value after remap.
        pq = canons.index("purchase_qty")
        fi = canons.index("free_in_qty")
        pv = canons.index("purchase_value")
        self.assertLess(pq, fi)
        self.assertLess(fi, pv)

    def test_exif_skips_landscape_buffer_that_would_become_portrait(self):
        raw = _jpeg_with_orientation(800, 600, orientation=6)
        with patch.dict(
            os.environ,
            {
                "STOCK_VISION_EXIF_TRANSPOSE": "true",
                "STOCK_VISION_EXIF_SKIP_LANDSCAPE_BUFFER": "true",
            },
            clear=False,
        ):
            out = _exif_orient_image_bytes(raw)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, (800, 600))

    def test_exif_still_transposes_portrait_buffer(self):
        raw = _jpeg_with_orientation(600, 800, orientation=6)
        with patch.dict(
            os.environ,
            {
                "STOCK_VISION_EXIF_TRANSPOSE": "true",
                "STOCK_VISION_EXIF_SKIP_LANDSCAPE_BUFFER": "true",
            },
            clear=False,
        ):
            out = _exif_orient_image_bytes(raw)
        with Image.open(io.BytesIO(out)) as im:
            # Orientation 6 on portrait buffer → landscape after transpose.
            self.assertEqual(im.size, (800, 600))

    def test_prompt_mentions_opening_stk_qty_grid(self):
        prompt = build_table_prompt()
        self.assertIn("OPENING STK QTY", prompt)
        self.assertIn("CLOSING VALUE (PUR RATE)", prompt)

    def test_pur_free_blank_shift_reslots_sale_and_closing(self):
        item = {
            "product_name": "SPEMAN TABS 60",
            "opening_qty": 19.0,
            "receipts_qty": 50.0,
            "sales_qty": 167.51,
            "sales_value": None,
            "closing_qty": 11390.68,
            "closing_value": None,
            "extra": {
                "free_in_qty": 1.0,
                "free_out_qty": 68.0,
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "free_in_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "missing",
                    "free_out_qty": "printed",
                    "closing_qty": "printed",
                    "closing_value": "missing",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["sales_qty"], 1.0)
        self.assertEqual(item["sales_value"], 167.51)
        self.assertEqual(item["closing_qty"], 68.0)
        self.assertEqual(item["closing_value"], 11390.68)
        self.assertIsNone(item["extra"]["free_in_qty"])
        self.assertIsNone(item["extra"]["free_out_qty"])

    def test_sale_free_blank_shift_reslots_closing_only(self):
        item = {
            "product_name": "VGEL 30G",
            "opening_qty": 18.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "sales_value": None,
            "closing_qty": 1316.52,
            "closing_value": None,
            "extra": {
                "free_out_qty": 18.0,
                "field_source": {
                    "opening_qty": "printed",
                    "sales_qty": "missing",
                    "free_out_qty": "printed",
                    "closing_qty": "printed",
                    "closing_value": "missing",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["closing_qty"], 18.0)
        self.assertEqual(item["closing_value"], 1316.52)
        self.assertIsNone(item["extra"]["free_out_qty"])

    def test_company_section_banner_is_non_product(self):
        item = {
            "product_name": "HIMALAYA WELNESS COM 11",
            "opening_qty": 0.0,
            "receipts_qty": 0.0,
            "sales_qty": 0.0,
            "closing_qty": None,
            "extra": {
                "field_source": {
                    "opening_qty": "missing",
                    "purchase_qty": "missing",
                    "sales_qty": "missing",
                    "closing_qty": "missing",
                }
            },
        }
        self.assertTrue(_is_non_product_vision_row(item))
        # Real SKU with Himalaya in the name still counts as a product when qty printed.
        sku = {
            "product_name": "HIMALAYA BONNISAN DROPS",
            "opening_qty": 50.0,
            "sales_qty": 13.0,
            "closing_qty": 37.0,
            "extra": {
                "field_source": {
                    "opening_qty": "printed",
                    "sales_qty": "printed",
                    "closing_qty": "printed",
                }
            },
        }
        self.assertFalse(_is_non_product_vision_row(sku))

    def test_recover_product_name_from_sno_cell(self):
        fields: dict = {"product_name": None, "opening_qty": "19"}
        columns = [
            {"col_index": 0, "header_text": "SNO.", "canonical": "ignore", "reason": "serial_number_header"},
            {"col_index": 1, "header_text": "ITEM NAME", "canonical": "product_name"},
        ]
        cells = ["38 SPEMAN TABS 60", None, "1 60", "19"]
        self.assertTrue(
            _recover_product_name_from_serial_cell(fields, cells, columns)
        )
        self.assertEqual(fields["product_name"], "SPEMAN TABS 60")

    def test_pur_free_shift_case_c_sales_value_holds_closing_qty(self):
        item = {
            "product_name": "SPEMAN TABS 60",
            "opening_qty": 19.0,
            "receipts_qty": 50.0,
            "sales_qty": 167.51,
            "sales_value": 68.0,
            "closing_qty": None,
            "closing_value": None,
            "extra": {
                "free_in_qty": 1.0,
                "free_out_qty": 11390.68,
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "free_in_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "free_out_qty": "printed",
                    "closing_qty": "missing",
                    "closing_value": "missing",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["sales_qty"], 1.0)
        self.assertEqual(item["sales_value"], 167.51)
        self.assertEqual(item["closing_qty"], 68.0)
        self.assertEqual(item["closing_value"], 11390.68)

    def test_qty_copied_into_value_cleared(self):
        item = {
            "product_name": "SPEMAN TABS 60",
            "opening_qty": 19.0,
            "opening_value": 19.0,
            "receipts_qty": 50.0,
            "closing_qty": 68.0,
            "closing_value": 11390.68,
            "extra": {
                "purchase_value": 50.0,
                "field_source": {
                    "opening_value": "printed",
                    "purchase_value": "printed",
                    "closing_value": "printed",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_QTY_COPIED_INTO_VALUE": "true"}, clear=False
        ):
            self.assertTrue(_repair_qty_copied_into_value_fields(item))
        self.assertIsNone(item["opening_value"])
        self.assertIsNone(item["extra"]["purchase_value"])
        self.assertEqual(item["closing_value"], 11390.68)

    def test_trailing_dot_closing_value_parses(self):
        """Vision truncates CLOSING VALUE as '3,123.' / '9,877.' — keep integer part."""
        self.assertEqual(parse_number("3,123."), 3123.0)
        self.assertEqual(parse_number("9,877."), 9877.0)
        self.assertEqual(parse_number("804."), 804.0)
        self.assertEqual(parse_number("9,877.40"), 9877.4)
        self.assertIsNone(parse_number("."))

    def test_paisa_skips_when_free_out_holds_closing_qty(self):
        """Do not clear sales/closing qty when free columns still hold the shift."""
        item = {
            "product_name": "SPEMAN TABS 60",
            "opening_qty": 19.0,
            "receipts_qty": 50.0,
            "sales_qty": 167.51,
            "sales_value": None,
            "closing_qty": 11390.68,
            "closing_value": None,
            "extra": {
                "free_in_qty": 1.0,
                "free_out_qty": 68.0,
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "free_in_qty": "printed",
                    "sales_qty": "printed",
                    "free_out_qty": "printed",
                    "closing_qty": "printed",
                    "closing_value": "missing",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_CLOSING_MONEY_IN_QTY_REPAIR": "true"}, clear=False
        ):
            self.assertFalse(_repair_paisa_parked_in_qty_fields(item))
        self.assertEqual(item["sales_qty"], 167.51)
        self.assertEqual(item["closing_qty"], 11390.68)
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["sales_qty"], 1.0)
        self.assertEqual(item["sales_value"], 167.51)
        self.assertEqual(item["closing_qty"], 68.0)
        self.assertEqual(item["closing_value"], 11390.68)

    def test_stock_qty_token_accepts_decimal_and_large(self):
        self.assertTrue(_looks_stock_qty_token(1030.0))
        self.assertTrue(_looks_stock_qty_token(1970.5))
        self.assertTrue(_looks_stock_qty_token("4.500"))
        self.assertTrue(_looks_stock_qty_token(".250"))
        self.assertFalse(_looks_stock_qty_token("4,903.80"))
        self.assertFalse(_looks_stock_qty_token(4903.80))

    def test_pur_free_shift_case_a_large_closing_qty(self):
        """Closing >= 500 must still reslot (LIV-52-class rows)."""
        item = {
            "product_name": "LIV 52 SYP 200ML",
            "opening_qty": 1185.0,
            "receipts_qty": 1820.0,
            "sales_qty": 311437.53,
            "sales_value": None,
            "closing_qty": 162366.67,
            "closing_value": None,
            "extra": {
                "free_in_qty": 1970.5,
                "free_out_qty": 1030.0,
                "vision_column_headers": [
                    "OPENING STK QTY",
                    "OPENING VALUE",
                    "PURCHASE QTY",
                    "PURCHASE VALUE",
                    "PUR FREE QTY",
                    "SALE QTY",
                    "SALE VALUE",
                    "SALE FREE QTY",
                    "CLOSING STOCK",
                    "CLOSING VALUE (PUR RATE)",
                ],
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "free_in_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "missing",
                    "free_out_qty": "printed",
                    "closing_qty": "printed",
                    "closing_value": "missing",
                },
            },
        }
        # Both free blanks dropped would lose free_out 4.5; this fixture is
        # case A after free was already zero — identity without free_out.
        # 1185+1820-1970.5 = 1034.5 != 1030, so use integer-sale sibling:
        item["extra"]["free_in_qty"] = 1975.0
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["sales_qty"], 1975.0)
        self.assertEqual(item["sales_value"], 311437.53)
        self.assertEqual(item["closing_qty"], 1030.0)
        self.assertEqual(item["closing_value"], 162366.67)

    def test_pur_free_shift_case_e_keeps_sale_free(self):
        """PUR FREE blank dropped; SALE FREE still present (4.500)."""
        item = {
            "product_name": "LIV 52 SYP 200ML",
            "opening_qty": 1185.0,
            "receipts_qty": 1820.0,
            "sales_qty": 311437.53,
            "sales_value": 4.5,
            "closing_qty": 162366.67,
            "closing_value": None,
            "extra": {
                "free_in_qty": 1970.5,
                "free_out_qty": 1030.0,
                "vision_column_headers": [
                    "OPENING STK QTY",
                    "PUR FREE QTY",
                    "SALE QTY",
                    "SALE VALUE",
                    "SALE FREE QTY",
                    "CLOSING STOCK",
                    "CLOSING VALUE (PUR RATE)",
                ],
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "free_in_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "free_out_qty": "printed",
                    "closing_qty": "printed",
                    "closing_value": "missing",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["sales_qty"], 1970.5)
        self.assertEqual(item["sales_value"], 311437.53)
        self.assertEqual(item["extra"]["free_out_qty"], 4.5)
        self.assertEqual(item["closing_qty"], 1030.0)
        self.assertEqual(item["closing_value"], 162366.67)

    def test_opening_stk_no_movement_sales_mirror(self):
        """Opening qty must not stay parked under Sale on idle rows."""
        headers = [
            "OPENING STK QTY",
            "OPENING VALUE",
            "PURCHASE QTY",
            "PURCHASE VALUE",
            "PUR FREE QTY",
            "SALE QTY",
            "SALE VALUE",
            "SALE FREE QTY",
            "CLOSING STOCK",
            "CLOSING VALUE (PUR RATE)",
        ]
        blank_open = {
            "product_name": "BLEMIMOR ANTIBLEMISH CREAM",
            "opening_qty": 0.0,
            "opening_value": None,
            "receipts_qty": 0.0,
            "sales_qty": 17.0,
            "sales_value": 2227.51,
            "closing_qty": 17.0,
            "closing_value": 2227.51,
            "extra": {
                "vision_column_headers": headers,
                "field_source": {
                    "opening_qty": "missing",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "closing_qty": "printed",
                    "closing_value": "printed",
                },
            },
        }
        self.assertTrue(_repair_opening_stk_no_movement_sales_mirror(blank_open))
        self.assertEqual(blank_open["opening_qty"], 17.0)
        self.assertEqual(blank_open["opening_value"], 2227.51)
        self.assertIsNone(blank_open["sales_qty"])
        self.assertIsNone(blank_open["sales_value"])

        dup = {
            "product_name": "CLARINA ANTI ACNE CREAM",
            "opening_qty": 29.0,
            "opening_value": 4102.05,
            "receipts_qty": 0.0,
            "sales_qty": 29.0,
            "sales_value": 4102.05,
            "closing_qty": 29.0,
            "closing_value": 4102.05,
            "extra": {
                "vision_column_headers": headers,
                "field_source": {
                    "opening_qty": "printed",
                    "opening_value": "printed",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "closing_qty": "printed",
                    "closing_value": "printed",
                },
            },
        }
        self.assertTrue(_repair_opening_stk_no_movement_sales_mirror(dup))
        self.assertEqual(dup["opening_qty"], 29.0)
        self.assertIsNone(dup["sales_qty"])
        self.assertIsNone(dup["sales_value"])

    def test_abana_case_c_closing_not_sale(self):
        """Closing qty/value must not remain parked as Sale after free drop."""
        item = {
            "product_name": "ABANA TAB 60",
            "opening_qty": 36.0,
            "receipts_qty": 100.0,
            "sales_qty": 4903.80,
            "sales_value": 103.0,
            "closing_qty": None,
            "closing_value": None,
            "extra": {
                "free_in_qty": 33.0,
                "free_out_qty": 15305.80,
                "vision_column_headers": [
                    "OPENING STK QTY",
                    "PUR FREE QTY",
                    "SALE QTY",
                    "SALE VALUE",
                    "SALE FREE QTY",
                    "CLOSING STOCK",
                    "CLOSING VALUE (PUR RATE)",
                ],
                "field_source": {
                    "opening_qty": "printed",
                    "purchase_qty": "printed",
                    "free_in_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "free_out_qty": "printed",
                    "closing_qty": "missing",
                    "closing_value": "missing",
                },
            },
        }
        with patch.dict(
            os.environ, {"STOCK_VISION_PUR_FREE_SALE_CLOSING_SHIFT": "true"}, clear=False
        ):
            self.assertTrue(_repair_pur_free_sale_closing_left_shift(item))
        self.assertEqual(item["sales_qty"], 33.0)
        self.assertEqual(item["sales_value"], 4903.80)
        self.assertEqual(item["closing_qty"], 103.0)
        self.assertEqual(item["closing_value"], 15305.80)

    def test_ssa_paths_skip_opening_stk_pur_free(self):
        headers = [
            "SNO.",
            "ITEM NAME",
            "PACK/SIZE",
            "OPENING STK QTY",
            "OPENING VALUE",
            "PURCHASE QTY",
            "PURCHASE VALUE",
            "PUR FREE QTY",
            "SALE QTY",
            "SALE VALUE",
            "SALE FREE QTY",
            "CLOSING STOCK",
            "CLOSING VALUE (PUR RATE)",
        ]
        self.assertTrue(_headers_look_like_opening_stk_pur_free(headers))
        item = {
            "product_name": "AACTARIL SOAP",
            "extra": {"vision_column_headers": headers, "physical_cells": {str(i): None for i in range(13)}},
        }
        self.assertFalse(_item_looks_like_ssa_qty_value_dump(item))
        result = {
            "report_title": "Stock & Sales Statement",
            "line_items": [item],
        }
        self.assertFalse(_result_looks_like_ssa_analysis(result))

    def test_physical_remap_keeps_blank_free_columns(self):
        """AACTARIL must not inherit ABANA sale digits from left-compact remap."""
        headers = [
            "SNO.",
            "ITEM NAME",
            "PACK/SIZE",
            "OPENING STK QTY",
            "OPENING VALUE",
            "PURCHASE QTY",
            "PURCHASE VALUE",
            "PUR FREE QTY",
            "SALE QTY",
            "SALE VALUE",
            "SALE FREE QTY",
            "CLOSING STOCK",
            "CLOSING VALUE (PUR RATE)",
        ]
        # Corrupted fields: ABANA sale parked on AACTARIL; physical stays correct.
        item = {
            "product_name": "AACTARIL SOAP",
            "opening_qty": 53.0,
            "opening_value": 3706.59,
            "receipts_qty": 0.0,
            "sales_qty": 33.0,
            "sales_value": 4903.80,
            "closing_qty": 53.0,
            "closing_value": 3706.59,
            "extra": {
                "free_in_qty": 100.0,
                "free_out_qty": 14860.0,
                "vision_column_headers": headers,
                "physical_cells": {
                    "0": "1",
                    "1": "AACTARIL SOAP",
                    "2": "1 75",
                    "3": "53",
                    "4": "3,706.59",
                    "5": None,
                    "6": None,
                    "7": None,
                    "8": None,
                    "9": None,
                    "10": None,
                    "11": "53",
                    "12": "3,706.59",
                },
                "field_source": {
                    "opening_qty": "printed",
                    "sales_qty": "printed",
                    "sales_value": "printed",
                    "free_in_qty": "printed",
                    "free_out_qty": "printed",
                    "closing_qty": "printed",
                },
            },
        }
        self.assertTrue(_repair_opening_stk_item_from_physical_cells(item))
        self.assertEqual(item["opening_qty"], 53.0)
        self.assertEqual(item["opening_value"], 3706.59)
        self.assertIsNone(item["sales_qty"])
        self.assertIsNone(item["sales_value"])
        self.assertIsNone(item["extra"].get("free_in_qty"))
        self.assertIsNone(item["extra"].get("free_out_qty"))
        self.assertEqual(item["closing_qty"], 53.0)
        self.assertEqual(item["closing_value"], 3706.59)

    def test_last_sku_opening_value_not_peeled_as_total(self):
        items = [
            {
                "product_name": f"SKU {i}",
                "opening_qty": 10.0,
                "receipts_qty": 0.0,
                "sales_qty": 1.0,
                "closing_qty": 9.0,
                "extra": {"vision_raw_cells": ["10", "0", "1", "9"]},
            }
            for i in range(10)
        ]
        items.append(
            {
                "product_name": "37 TRIPHALA TABS 60",
                "opening_qty": 0.0,
                "opening_value": 11201.30,
                "receipts_qty": 0.0,
                "sales_qty": 0.0,
                "closing_qty": 0.0,
                "closing_value": 0.0,
                "extra": {
                    "vision_column_headers": [
                        "OPENING STK QTY",
                        "OPENING VALUE",
                        "PUR FREE QTY",
                        "SALE QTY",
                        "SALE FREE QTY",
                        "CLOSING STOCK",
                        "CLOSING VALUE (PUR RATE)",
                    ],
                    "vision_raw_cells": [
                        "0",
                        "11,201.30",
                        None,
                        None,
                        None,
                        "0",
                        "0.00",
                    ],
                    "opening_value": 11201.30,
                },
            }
        )
        kept, absorbed = _peel_pack_rate_total_absorbed_into_last_sku(items)
        self.assertIsNone(absorbed)
        self.assertEqual(kept[-1]["product_name"], "37 TRIPHALA TABS 60")
        self.assertEqual(kept[-1]["opening_value"], 11201.30)

    def test_footer_rejects_absorbed_product_opening_as_sales(self):
        result = {
            "totals": {
                "extra": {
                    "vision_table_total_rows": [
                        {
                            "product_name": "--Total-->>",
                            "opening_value": 11201.30,
                            "sales_value": 11201.30,
                            "closing_value": 0.0,
                            "extra": {
                                "flags": ["PACK_RATE_TOTAL_ABSORBED_PEEL"],
                            },
                        }
                    ]
                }
            }
        }
        out = _footer_financials_from_vision_total_rows(result)
        self.assertIsNone(out.get("source"))
        self.assertIsNone(out.get("sales_value"))

    def test_sno_prefix_normalizes_for_dedupe(self):
        self.assertEqual(
            _normalize_product_key("37 TRIPHALA TABS 60"),
            _normalize_product_key("TRIPHALA TABS 60"),
        )


if __name__ == "__main__":
    unittest.main()
