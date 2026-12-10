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


if __name__ == "__main__":
    unittest.main()
