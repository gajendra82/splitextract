import io
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from services.stock_reconciliation import apply_stock_reconciliation
from services.stock_row_classifier import classify_result
from services.stock_vision_table import (
    _apply_vision_table_post_map_passes,
    _crop_bright_screen_bezel_region,
    _exif_orient_image_bytes,
    _headerless_second_read_replaces_first,
    _should_try_headerless_full_table_recovery,
    _stamp_vision_result,
    map_vision_table,
    run_vision_table_path,
)


def _sample_11col_rows():
    return [
        {
            "row_index": 0,
            "is_total_row": False,
            "cells": [
                "RUMALAYA GEL 10GM",
                "10GM",
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "-",
            ],
        },
        {
            "row_index": 1,
            "is_total_row": False,
            "cells": [
                "RUMALAYA GEL 30GM",
                "30GM",
                "10",
                "763.45",
                "-",
                "0.00",
                "6",
                "450.00",
                "4",
                "305.38",
                "4",
            ],
        },
        {
            "row_index": 2,
            "is_total_row": False,
            "cells": [
                "RUMALAYA LINEMETT",
                "60ML",
                "3",
                "322.48",
                "10",
                "1023.74",
                "-",
                "0.00",
                "13",
                "1397.40",
                "3",
            ],
        },
        {
            "row_index": 3,
            "is_total_row": False,
            "cells": [
                "RUMALAYA TAB",
                "1X60",
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "-",
            ],
        },
        {
            "row_index": 4,
            "is_total_row": False,
            "cells": [
                "SHILAJIT GOLD CAP HIMALAYA",
                "20'",
                "10",
                "3707.97",
                "-",
                "0.00",
                "3",
                "1159.93",
                "7",
                "2595.58",
                "7",
            ],
        },
        {
            "row_index": 5,
            "is_total_row": False,
            "cells": [
                "STRESS RELIEF MASSAGE OIL",
                "200ML",
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "-",
            ],
        },
        {
            "row_index": 6,
            "is_total_row": False,
            "cells": [
                "TENTEX ROYAL-CAP",
                "1X10",
                "40",
                "7573.02",
                "-",
                "0.00",
                "20",
                "3580.09",
                "20",
                "3786.51",
                "20",
            ],
        },
        {
            "row_index": 7,
            "is_total_row": False,
            "cells": [
                "TULASI SYP",
                "200ML",
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "0.00",
                None,
                "-",
            ],
        },
        {
            "row_index": 8,
            "is_total_row": False,
            "cells": [
                "TULASI TAB",
                "1X60",
                "10",
                "1558.19",
                "-",
                "0.00",
                "1",
                "190.69",
                "9",
                "1395.17",
                "9",
            ],
        },
        {
            "row_index": 9,
            "is_total_row": True,
            "cells": [
                "TOTAL",
                None,
                "208",
                "29776.26",
                "158",
                "20377.17",
                "150",
                "22169.78",
                "216",
                "28859.53",
                "0",
            ],
        },
    ]


def _make_dark_bezel_screen_jpeg(w: int = 1600, h: int = 1200) -> bytes:
    im = Image.new("RGB", (w, h), (35, 50, 80))
    draw = ImageDraw.Draw(im)
    # Tilted bright phone screen covering ~50% area in center/bottom
    quad = [(180, 480), (1540, 455), (1530, 1080), (170, 1130)]
    draw.polygon(quad, fill=(235, 238, 240))
    # Horizontal text-like dark bars inside the bright frame
    for r in range(8):
        y = 560 + r * 55
        draw.rectangle([(240, y), (1460, y + 12)], fill=(45, 45, 45))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class HeaderlessBezelContinuationRecoveryTests(unittest.TestCase):
    def test_headerless_11col_maps_normalizes_zero_pairs_and_keeps_cumulative_total(self):
        raw_v = {
            "tables": [
                {
                    "column_count": 11,
                    "header_rows": [],
                    "rows": _sample_11col_rows(),
                }
            ]
        }
        mapped = map_vision_table(raw_v, request_id="hdrless-map")
        errs = mapped.get("errors") or []
        self.assertNotIn("STRUCTURAL_ERROR", errs)
        self.assertIn("DATA_HEADER_LAYOUT_REPAIR", errs)
        self.assertIn("CELL_LAYOUT_QTY_VALUE_REPAIR", errs)
        canons = [(c["col_index"], c["canonical"]) for c in mapped["column_map"]]
        self.assertEqual(
            canons,
            [
                (0, "product_name"),
                (1, "pack"),
                (2, "opening_qty"),
                (3, "opening_value"),
                (4, "purchase_qty"),
                (5, "purchase_value"),
                (6, "sales_qty"),
                (7, "sales_value"),
                (8, "closing_qty"),
                (9, "closing_value"),
                (10, "ignore"),
            ],
        )

        items = _apply_vision_table_post_map_passes(
            mapped["line_items"], mapped["totals_rows"], mapped["column_map"]
        )
        # All-zero idle rows keep clean 0.0 values and never fire OPENING_STK_PHYSICAL_REMAP
        row0 = items[0]
        self.assertEqual(row0["opening_value"], 0.0)
        self.assertEqual(row0["sales_value"], 0.0)
        self.assertEqual(row0["closing_value"], 0.0)
        self.assertNotIn(
            "OPENING_STK_PHYSICAL_REMAP", (row0.get("extra") or {}).get("flags") or []
        )

        stamped = _stamp_vision_result(
            filename="screen.jpg",
            ext=".jpg",
            line_items=items,
            column_map=mapped["column_map"],
            classified=classify_result({"line_items": items}),
            errors=errs,
            gemini_calls=1,
            gemini_budget=2,
            totals_rows=mapped["totals_rows"],
        )
        rec = apply_stock_reconciliation(
            stamped, request_id="hdrless-map", page=1, recovery_attempt=0
        )
        cls = classify_result(rec)
        self.assertEqual(cls["valid_ratio"], 1.0)
        self.assertEqual(cls["row_status_counts"]["VALID"], 9)
        tot = rec["totals"]
        self.assertEqual(tot["opening_qty"], 208.0)
        self.assertEqual(tot["opening_value"], 29776.26)
        self.assertEqual(tot["receipts_qty"], 158.0)
        self.assertEqual(tot["receipts_value"], 20377.17)
        self.assertEqual(tot["sales_qty"], 150.0)
        self.assertEqual(tot["sales_value"], 22169.78)
        self.assertEqual(tot["closing_qty"], 216.0)
        self.assertEqual(tot["closing_value"], 28859.53)
        self.assertTrue(tot["extra"].get("footer_cumulative_partial_page"))
        self.assertTrue(tot["extra"].get("stock_image_vision_decided"))

    def test_bright_screen_bezel_crop_crops_framed_screen_and_skips_white_sheet(self):
        framed = _make_dark_bezel_screen_jpeg()
        cropped = _crop_bright_screen_bezel_region(framed)
        self.assertIsNotNone(cropped)
        cropped_im = Image.open(io.BytesIO(cropped))
        self.assertLess(cropped_im.height, 800)
        self.assertGreater(cropped_im.width, 1200)

        white = Image.new("RGB", (1200, 1600), (242, 242, 242))
        buf = io.BytesIO()
        white.save(buf, format="JPEG", quality=92)
        self.assertIsNone(_crop_bright_screen_bezel_region(buf.getvalue()))

    def test_run_vision_table_path_rescues_headerless_collapsed_call1(self):
        framed_bytes = _make_dark_bezel_screen_jpeg()
        # Call 1 (uncropped lite): 8 columns missing closing_qty, row 0 has broken 450 in sales_qty
        call1_raw = {
            "tables": [
                {
                    "column_count": 8,
                    "header_rows": [
                        [
                            {"col_index": 0, "text": "RUMALAYA GEL 10GM"},
                            {"col_index": 1, "text": "10GM"},
                            {"col_index": 2, "text": "0.00"},
                            {"col_index": 3, "text": "763.45"},
                            {"col_index": 4, "text": "0.00"},
                            {"col_index": 5, "text": "1023.74"},
                            {"col_index": 6, "text": "450.00"},
                            {"col_index": 7, "text": "305.38"},
                        ]
                    ],
                    "rows": [
                        {
                            "row_index": 0,
                            "is_total_row": False,
                            "cells": [
                                "RUMALAYA GEL 10GM",
                                "10GM",
                                "0.00",
                                "763.45",
                                "0.00",
                                "1023.74",
                                "450.00",
                                "305.38",
                            ],
                        },
                        {
                            "row_index": 1,
                            "is_total_row": False,
                            "cells": [
                                "RUMALAYA GEL 30GM",
                                "30GM",
                                "0.00",
                                "322.48",
                                "0.00",
                                "0.00",
                                "0.00",
                                "1397.40",
                            ],
                        },
                        {
                            "row_index": 2,
                            "is_total_row": False,
                            "cells": [
                                "RUMALAYA LINEMETT",
                                "60ML",
                                "0.00",
                                "0.00",
                                "0.00",
                                "3707.97",
                                "1159.93",
                                "0.00",
                            ],
                        },
                        {
                            "row_index": 3,
                            "is_total_row": False,
                            "cells": [
                                "RUMALAYA TAB",
                                "1X60",
                                "10",
                                "0.00",
                                "0.00",
                                "0.00",
                                "0.00",
                                "2595.58",
                            ],
                        },
                        {
                            "row_index": 4,
                            "is_total_row": False,
                            "cells": [
                                "SHILAJIT GOLD CAP HIMALAYA",
                                "20'",
                                "10",
                                "0.00",
                                "3580.09",
                                "0.00",
                                "0.00",
                                "0.00",
                            ],
                        },
                        {
                            "row_index": 5,
                            "is_total_row": False,
                            "cells": [
                                "STRESS RELIEF MASSAGE OIL",
                                "200ML",
                                "3",
                                "7573.02",
                                "0.00",
                                "0.00",
                                "3786.51",
                                "0.00",
                            ],
                        },
                        {
                            "row_index": 6,
                            "is_total_row": False,
                            "cells": [
                                "TENTEX ROYAL-CAP",
                                "1X10",
                                "10",
                                "1550.19",
                                "0.00",
                                "0.00",
                                "190.69",
                                "1395.17",
                            ],
                        },
                        {
                            "row_index": 7,
                            "is_total_row": False,
                            "cells": [
                                "TULASI SYP",
                                "200ML",
                                "40",
                                "0.00",
                                "0.00",
                                "0.00",
                                "0.00",
                                "0.00",
                            ],
                        },
                        {
                            "row_index": 8,
                            "is_total_row": False,
                            "cells": [
                                "TULASI TAB",
                                "1X60",
                                "10",
                                "0.00",
                                "0.00",
                                "0.00",
                                "0.00",
                                "0.00",
                            ],
                        },
                        {
                            "row_index": 9,
                            "is_total_row": True,
                            "cells": [
                                "TOTAL",
                                "208",
                                "150",
                                "29776.26",
                                "20377.17",
                                "22169.78",
                                "28859.53",
                                "0",
                            ],
                        },
                    ],
                }
            ]
        }
        call2_raw = {
            "tables": [
                {
                    "column_count": 11,
                    "header_rows": [],
                    "rows": _sample_11col_rows(),
                }
            ]
        }
        seen_calls = []

        def fake_extract(images, ctx):
            im = Image.open(io.BytesIO(images[0]))
            seen_calls.append(
                (ctx.get("label"), ctx.get("model"), len(images), im.size)
            )
            if len(seen_calls) == 1:
                return call1_raw
            return call2_raw

        with patch(
            "services.stock_vision_table.extract_stock_table_vision",
            side_effect=fake_extract,
        ):
            out = run_vision_table_path(
                framed_bytes,
                "image",
                {"filename": "4632fb3b.jpg", "ext": ".jpg", "request_id": "t-hdr"},
            )

        self.assertEqual(out.get("status"), "ok")
        self.assertEqual(len(seen_calls), 2)
        self.assertEqual(
            seen_calls[1][0], "stock_vision_headerless_full_table_recovery"
        )
        self.assertLess(seen_calls[1][3][1], 900)
        self.assertLess(seen_calls[1][3][0], 1550)
        res = out["result"]
        ex = res["totals"]["extra"]
        self.assertTrue(ex.get("headerless_full_table_recovery"))
        self.assertTrue(ex.get("bright_screen_bezel_cropped"))
        self.assertTrue(ex.get("footer_cumulative_partial_page"))
        self.assertEqual(ex.get("valid_ratio"), 1.0)
        self.assertEqual(res["totals"]["sales_qty"], 150.0)
        self.assertEqual(res["totals"]["sales_value"], 22169.78)
        self.assertEqual(res["totals"]["closing_qty"], 216.0)
        self.assertEqual(res["totals"]["closing_value"], 28859.53)
        gel30 = res["line_items"][1]
        self.assertEqual(gel30["product_name"], "RUMALAYA GEL 30GM")
        self.assertEqual(gel30["opening_qty"], 10.0)
        self.assertEqual(gel30["sales_qty"], 6.0)
        self.assertEqual(gel30["sales_value"], 450.0)
        self.assertEqual(gel30["closing_qty"], 4.0)
        self.assertEqual(gel30["closing_value"], 305.38)
        self.assertLessEqual(int(ex.get("gemini_calls") or 0), 2)

    def test_unrelated_layout_does_not_request_headerless_recovery(self):
        self.assertFalse(
            _should_try_headerless_full_table_recovery(
                errors=["STRUCTURAL_ERROR"],
                column_map=[{"canonical": "product_name"}],
                all_totals=[],
                flagged=[1],
                money_shift_idxs=[1],
            )
        )
        self.assertFalse(
            _should_try_headerless_full_table_recovery(
                errors=[
                    "DATA_HEADER_LAYOUT_REPAIR",
                    "CELL_LAYOUT_QTY_VALUE_REPAIR",
                ],
                column_map=[
                    {"canonical": "product_name"},
                    {"canonical": "opening_qty"},
                    {"canonical": "opening_value"},
                    {"canonical": "sales_qty"},
                    {"canonical": "sales_value"},
                    {"canonical": "closing_qty"},
                    {"canonical": "closing_value"},
                ],
                all_totals=[{"sales_qty": 10, "closing_qty": 4}],
                flagged=[],
                money_shift_idxs=[],
            )
        )

    def test_weaker_reread_does_not_replace_structured_rows(self):
        framed_bytes = _make_dark_bezel_screen_jpeg()
        good = {
            "tables": [
                {
                    "column_count": 11,
                    "header_rows": [],
                    "rows": _sample_11col_rows(),
                }
            ]
        }
        weak = {
            "tables": [
                {
                    "column_count": 8,
                    "header_rows": [],
                    "rows": _sample_11col_rows()[:3],
                }
            ]
        }

        def fake_extract(images, ctx):
            if ctx.get("label") == "stock_vision_headerless_full_table_recovery":
                return weak
            return good

        with patch(
            "services.stock_vision_table.extract_stock_table_vision",
            side_effect=fake_extract,
        ):
            out = run_vision_table_path(
                framed_bytes,
                "image",
                {"filename": "good-first.jpg", "ext": ".jpg", "request_id": "keep"},
            )
        res = out["result"]
        extra = res["totals"]["extra"]
        self.assertFalse(extra.get("headerless_full_table_recovery"))
        self.assertEqual(res["line_items"][1]["product_name"], "RUMALAYA GEL 30GM")
        self.assertEqual(res["line_items"][1]["closing_qty"], 4.0)
        self.assertLessEqual(int(extra.get("gemini_calls") or 0), 2)

    def test_headerless_recovery_skipped_when_budget_already_used(self):
        framed_bytes = _make_dark_bezel_screen_jpeg()
        labels = []

        def fake_extract(images, ctx):
            labels.append(ctx.get("label"))
            return {
                "tables": [
                    {
                        "column_count": 11,
                        "header_rows": [],
                        "rows": _sample_11col_rows(),
                    }
                ]
            }

        with patch(
            "services.stock_vision_table._needs_vertical_split", return_value=True
        ), patch(
            "services.stock_vision_table._vertical_split_eager_enabled",
            return_value=True,
        ), patch(
            "services.stock_vision_table._vertical_halves",
            side_effect=lambda img: [img, img],
        ), patch(
            "services.stock_vision_table.extract_stock_table_vision",
            side_effect=fake_extract,
        ):
            out = run_vision_table_path(
                framed_bytes,
                "image",
                {"filename": "budget.jpg", "ext": ".jpg", "request_id": "budget"},
            )
        self.assertEqual(labels, ["stock_vision_table", "stock_vision_table"])
        self.assertNotIn("stock_vision_headerless_full_table_recovery", labels)
        self.assertLessEqual(
            int((out["result"]["totals"]["extra"]).get("gemini_calls") or 0), 2
        )

    def test_bezel_crop_uses_local_exif_orient_helper(self):
        framed = _make_dark_bezel_screen_jpeg()
        seen = {}

        def _orient(img):
            seen["called"] = True
            return _exif_orient_image_bytes(img)

        with patch(
            "services.stock_vision_table._exif_orient_image_bytes",
            side_effect=_orient,
        ):
            cropped = _crop_bright_screen_bezel_region(framed)
        self.assertTrue(seen.get("called"))
        self.assertIsNotNone(cropped)

    def test_bezel_crop_jpeg_save_failure_returns_none_and_keeps_original(self):
        framed = _make_dark_bezel_screen_jpeg()
        real_save = Image.Image.save

        def _save(image, fp, format=None, **kwargs):
            if format == "JPEG" and kwargs.get("quality") == 95:
                raise OSError("jpeg encode failed")
            return real_save(image, fp, format=format, **kwargs)

        sizes = []

        def fake_extract(images, ctx):
            im = Image.open(io.BytesIO(images[0]))
            sizes.append((ctx.get("label"), im.size))
            if ctx.get("label") == "stock_vision_headerless_full_table_recovery":
                return {
                    "tables": [
                        {
                            "column_count": 1,
                            "header_rows": [],
                            "rows": [
                                {
                                    "row_index": 0,
                                    "is_total_row": False,
                                    "cells": ["NOT A TABLE"],
                                }
                            ],
                        }
                    ]
                }
            return {
                "tables": [
                    {
                        "column_count": 11,
                        "header_rows": [],
                        "rows": _sample_11col_rows(),
                    }
                ]
            }

        with patch.object(Image.Image, "save", _save), patch(
            "services.stock_vision_table._should_try_headerless_full_table_recovery",
            return_value=True,
        ), patch(
            "services.stock_vision_table.extract_stock_table_vision",
            side_effect=fake_extract,
        ):
            self.assertIsNone(_crop_bright_screen_bezel_region(framed))
            out = run_vision_table_path(
                framed,
                "image",
                {
                    "filename": "crop-save-fail.jpg",
                    "ext": ".jpg",
                    "request_id": "crop-save",
                },
            )
        self.assertEqual(out.get("status"), "ok")
        self.assertIsNotNone(out.get("result"))
        self.assertEqual(
            out["result"]["line_items"][0]["product_name"], "RUMALAYA GEL 10GM"
        )
        self.assertFalse(
            out["result"]["totals"]["extra"].get("bright_screen_bezel_cropped")
        )
        recovery = [
            size
            for label, size in sizes
            if label == "stock_vision_headerless_full_table_recovery"
        ]
        self.assertEqual(recovery, [(1600, 1200)])

    def test_better_second_read_replaces_and_worse_or_tie_does_not(self):
        self.assertTrue(
            _headerless_second_read_replaces_first(
                prior_flagged=3,
                prior_valid_ratio=0.4,
                prior_has_closing_qty=True,
                new_flagged=1,
                new_valid_ratio=0.9,
                new_has_closing_qty=True,
            )
        )
        self.assertFalse(
            _headerless_second_read_replaces_first(
                prior_flagged=1,
                prior_valid_ratio=0.9,
                prior_has_closing_qty=True,
                new_flagged=3,
                new_valid_ratio=0.4,
                new_has_closing_qty=True,
            )
        )
        self.assertFalse(
            _headerless_second_read_replaces_first(
                prior_flagged=1,
                prior_valid_ratio=0.8,
                prior_has_closing_qty=True,
                new_flagged=1,
                new_valid_ratio=0.8,
                new_has_closing_qty=True,
            )
        )
        self.assertTrue(
            _headerless_second_read_replaces_first(
                prior_flagged=1,
                prior_valid_ratio=0.8,
                prior_has_closing_qty=False,
                new_flagged=1,
                new_valid_ratio=0.8,
                new_has_closing_qty=True,
            )
        )

    def _headerless_with_second(self, second_rows, column_count):
        framed = _make_dark_bezel_screen_jpeg()

        def fake_extract(images, ctx):
            if ctx.get("label") == "stock_vision_headerless_full_table_recovery":
                return {
                    "tables": [
                        {
                            "column_count": column_count,
                            "header_rows": [],
                            "rows": second_rows,
                        }
                    ]
                }
            return {
                "tables": [
                    {
                        "column_count": 11,
                        "header_rows": [],
                        "rows": _sample_11col_rows(),
                    }
                ]
            }

        with patch(
            "services.stock_vision_table._should_try_headerless_full_table_recovery",
            return_value=True,
        ), patch(
            "services.stock_vision_table.extract_stock_table_vision",
            side_effect=fake_extract,
        ):
            return run_vision_table_path(
                framed,
                "image",
                {"filename": "tie.jpg", "ext": ".jpg", "request_id": "tie"},
            )

    def test_equal_quality_second_read_keeps_first_product(self):
        rows = _sample_11col_rows()
        replacement = [dict(row) for row in rows]
        replacement[0] = dict(replacement[0])
        cells = list(replacement[0]["cells"])
        cells[0] = "REPLACED GEL 10GM"
        replacement[0]["cells"] = cells
        out = self._headerless_with_second(replacement, 11)
        self.assertEqual(out.get("status"), "ok")
        item = out["result"]["line_items"][0]
        self.assertEqual(item["product_name"], "RUMALAYA GEL 10GM")
        self.assertFalse(
            out["result"]["totals"]["extra"].get("headerless_full_table_recovery")
        )

    def test_second_read_below_row_threshold_is_rejected(self):
        short = _sample_11col_rows()[:4]
        out = self._headerless_with_second(short, 11)
        self.assertEqual(
            out["result"]["line_items"][1]["product_name"], "RUMALAYA GEL 30GM"
        )
        self.assertFalse(
            out["result"]["totals"]["extra"].get("headerless_full_table_recovery")
        )

    def test_second_read_structural_error_is_rejected(self):
        out = self._headerless_with_second(
            [
                {
                    "row_index": 0,
                    "is_total_row": False,
                    "cells": ["NOT A TABLE"],
                }
            ],
            1,
        )
        self.assertEqual(
            out["result"]["line_items"][0]["product_name"], "RUMALAYA GEL 10GM"
        )
        self.assertFalse(
            out["result"]["totals"]["extra"].get("headerless_full_table_recovery")
        )


if __name__ == "__main__":
    unittest.main()
