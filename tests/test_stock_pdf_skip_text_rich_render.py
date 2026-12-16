"""STOCK_PDF_SKIP_TEXT_RICH_RENDER + extraction result cache."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch


class TestStockPdfSkipTextRichRender(unittest.TestCase):
    def test_helper_defaults_on(self):
        from services.sales_statement_extractor import (
            _stock_pdf_skip_text_rich_render_enabled,
        )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STOCK_PDF_SKIP_TEXT_RICH_RENDER", None)
            self.assertTrue(_stock_pdf_skip_text_rich_render_enabled())

    def test_helper_kill_switch(self):
        from services.sales_statement_extractor import (
            _stock_pdf_skip_text_rich_render_enabled,
        )

        with patch.dict(os.environ, {"STOCK_PDF_SKIP_TEXT_RICH_RENDER": "false"}):
            self.assertFalse(_stock_pdf_skip_text_rich_render_enabled())

    def test_plain_text_does_not_force_render(self):
        from services.sales_statement_extractor import (
            _pdf_text_rich_page_still_needs_render,
        )

        blob = "Item Pack Opening Receipt Sales Closing\nALPHA 10S 1 2 3 0\n"
        self.assertFalse(_pdf_text_rich_page_still_needs_render(blob))

    def test_group_wise_still_needs_render(self):
        from services.sales_statement_extractor import (
            _pdf_text_rich_page_still_needs_render,
        )

        self.assertTrue(
            _pdf_text_rich_page_still_needs_render(
                "Group Wise Sales Statement Op.Stock Purchase Sales"
            )
        )


class TestExtractionResultCache(unittest.TestCase):
    def test_cache_round_trip_file_backend(self):
        from services.config import ExtractionConfig
        from services.sales_statement_extractor import (
            _EXTRACTION_RESULT_CACHE_VERSION,
            _store_cached_extraction,
            _try_load_cached_extraction,
        )

        payload = {
            "line_items": [
                {
                    "product_name": "CACHE PROD",
                    "opening_qty": 1.0,
                    "closing_qty": 1.0,
                }
            ],
            "totals": {"extra": {}},
        }
        file_bytes = b"%PDF-1.4 cache-fixture-" + os.urandom(8)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ExtractionConfig(
                enable_extraction_cache=True,
                cache_backend="file",
                cache_dir=tmp,
                cache_ttl_seconds=0,
            )
            with patch.dict(os.environ, {"STOCK_EXTRACTION_CACHE_IN_TESTS": "true"}):
                with patch("services.extraction_cache.EXTRACTION_CONFIG", cfg):
                    _store_cached_extraction(
                        file_bytes, "cache.pdf", ".pdf", payload
                    )
                    hit = _try_load_cached_extraction(
                        file_bytes, "cache.pdf", ".pdf"
                    )
                    self.assertIsNotNone(hit)
                    self.assertEqual(
                        hit["line_items"][0]["product_name"], "CACHE PROD"
                    )
                    extra = (hit.get("totals") or {}).get("extra") or {}
                    self.assertTrue(extra.get("extraction_cache_hit"))
                    self.assertEqual(
                        extra.get("extraction_cache_version"),
                        _EXTRACTION_RESULT_CACHE_VERSION,
                    )

    def test_empty_result_not_cached(self):
        from services.sales_statement_extractor import (
            _cacheable_extraction_result,
        )

        self.assertFalse(
            _cacheable_extraction_result({"line_items": [], "totals": {"extra": {}}})
        )
        self.assertFalse(
            _cacheable_extraction_result(
                {"error": "failed", "line_items": [{"product_name": "X"}]}
            )
        )
        self.assertFalse(
            _cacheable_extraction_result(
                {
                    "line_items": [{"product_name": "| vip wl"}],
                    "totals": {"extra": {"extraction_failed": True}},
                }
            )
        )
        self.assertTrue(
            _cacheable_extraction_result(
                {"line_items": [{"product_name": "X"}], "totals": {"extra": {}}}
            )
        )

    def test_failed_extract_with_line_items_is_not_cached(self):
        from services.sales_statement_extractor import (
            _cacheable_extraction_result,
        )

        self.assertFalse(
            _cacheable_extraction_result(
                {
                    "line_items": [{"product_name": "KEPT ROW", "opening_qty": 4}],
                    "totals": {
                        "extra": {
                            "extraction_failed": True,
                            "extraction_failed_reason": "gemini_invalid_json",
                        }
                    },
                }
            )
        )
        self.assertTrue(
            _cacheable_extraction_result(
                {
                    "line_items": [{"product_name": "OK"}],
                    "totals": {"extra": {"extraction_failed": False}},
                }
            )
        )

    def test_missing_or_malformed_totals_extra_stays_cacheable(self):
        from services.sales_statement_extractor import (
            _cacheable_extraction_result,
        )

        row = {"line_items": [{"product_name": "OK"}]}
        self.assertTrue(_cacheable_extraction_result(row))
        self.assertTrue(
            _cacheable_extraction_result({"line_items": [{"product_name": "OK"}], "totals": None})
        )
        self.assertTrue(
            _cacheable_extraction_result(
                {"line_items": [{"product_name": "OK"}], "totals": ["not-a-dict"]}
            )
        )
        self.assertTrue(
            _cacheable_extraction_result(
                {"line_items": [{"product_name": "OK"}], "totals": {"extra": ["bad"]}}
            )
        )
        self.assertTrue(
            _cacheable_extraction_result(
                {"line_items": [{"product_name": "OK"}], "totals": {}}
            )
        )

    def test_v38_key_bypasses_v37_and_v36_entries_and_keeps_failed_uncacheable(self):
        from services.extraction_cache import ExtractionCache, build_cache_key, sha256_bytes
        from services.sales_statement_extractor import (
            _EXTRACTION_RESULT_CACHE_VERSION,
            _cacheable_extraction_result,
            _extraction_result_cache_key,
            _store_cached_extraction,
            _try_load_cached_extraction,
        )
        from services.config import ExtractionConfig

        self.assertEqual(_EXTRACTION_RESULT_CACHE_VERSION, "ss-extract-v38")
        file_bytes = b"%PDF-1.4 v38-bypass-fixture"
        current = _extraction_result_cache_key(file_bytes, "stmt.pdf", ".pdf")
        previous = build_cache_key(
            sha256_bytes(file_bytes), suffix="ss-extract-v36:.pdf:.pdf"
        )
        previous_v37 = build_cache_key(
            sha256_bytes(file_bytes), suffix="ss-extract-v37:.pdf:.pdf"
        )
        self.assertNotEqual(current, previous)
        self.assertNotEqual(current, previous_v37)
        stale = {
            "line_items": [{"product_name": "STALE V36", "sales_qty": 1.0}],
            "totals": {"extra": {}},
        }
        failed = {
            "line_items": [{"product_name": "FAILED", "sales_qty": 4.0}],
            "totals": {"extra": {"extraction_failed": True}},
        }
        self.assertFalse(_cacheable_extraction_result(failed))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ExtractionConfig(
                enable_extraction_cache=True,
                cache_backend="file",
                cache_dir=tmp,
                cache_ttl_seconds=0,
            )
            real_cache = ExtractionCache

            def _temp_cache(*_args, **_kwargs):
                return real_cache(cfg)

            with patch.dict(os.environ, {"STOCK_EXTRACTION_CACHE_IN_TESTS": "true"}):
                with patch("services.config.EXTRACTION_CONFIG", cfg), patch(
                    "services.extraction_cache.ExtractionCache", side_effect=_temp_cache
                ):
                    ExtractionCache(cfg).set(previous, stale)
                    ExtractionCache(cfg).set(previous_v37, stale)
                    self.assertIsNone(
                        _try_load_cached_extraction(file_bytes, "stmt.pdf", ".pdf")
                    )
                    fresh = {
                        "line_items": [
                            {"product_name": "FRESH V38", "sales_qty": 3.0}
                        ],
                        "totals": {
                            "extra": {
                                "others_out_sales_candidate": {"written_to_sales_qty": False},
                                "rate_footer_reconciliation": {"status": "unresolved"},
                            }
                        },
                    }
                    _store_cached_extraction(file_bytes, "stmt.pdf", ".pdf", fresh)
                    hit = _try_load_cached_extraction(file_bytes, "stmt.pdf", ".pdf")
                    self.assertEqual(hit["line_items"][0]["product_name"], "FRESH V38")
                    self.assertEqual(
                        hit["totals"]["extra"]["extraction_cache_version"],
                        "ss-extract-v38",
                    )
                    self.assertFalse(
                        hit["totals"]["extra"]["others_out_sales_candidate"][
                            "written_to_sales_qty"
                        ]
                    )
                    failed_bytes = b"%PDF-1.4 failed-not-cached"
                    _store_cached_extraction(failed_bytes, "failed.pdf", ".pdf", failed)
                    self.assertIsNone(
                        _try_load_cached_extraction(failed_bytes, "failed.pdf", ".pdf")
                    )


if __name__ == "__main__":
    unittest.main()
