"""False stockist headers must not split product-continuation pages."""

from __future__ import annotations

import concurrent.futures
import unittest

from services.extraction_cache import (
    MemoryExtractionCache,
    build_cache_key,
    sha256_bytes,
)
from services.sales_statement_extractor import (
    _corroborate_statement_line_items_against_pages,
    _detect_stockist_from_page_text,
    _extraction_result_cache_key,
    _group_pdf_pages_by_stockist,
    _looks_like_stockist_header,
    _stockist_name_looks_like_product_row,
)


def _page(index: int, text: str, stockist=None):
    return {
        "page_index": index,
        "text": text,
        "image_bytes": b"img",
        "stockist": stockist
        if stockist is not None
        else _detect_stockist_from_page_text(text),
        "words": [],
    }


PAGE1_AGENCY = """
SHRI RAM MEDICAL AGENCY
Sales & Stock Statement
From 01/08/2026 To 31/08/2026
PRODUCT NAME  PACKING  Op.Bal  Receipt  Issue  Closing
BONNISAN DROPS  30ML  10  50  20  40
"""

PAGE2_PRODUCT_CONTINUATION = """
HIORA GA GEL  15ML  7  50  8  49
HIORA MOUTH WASH  150ML  10  0  2  8
LUKOL SYP  200ML  5  10  1  14
CONFIDO TABLETS  60'S  0  200  0  200
"""

PAGE2_NEW_AGENCY = """
NEW ERA PHARMACEUTICALS
Sales & Stock Statement
From 01/08/2026 To 31/08/2026
PRODUCT NAME  PACKING  Op.Bal  Receipt  Issue  Closing
LIV 52 SYRUP  100ML  1  2  1  2
"""


class FalseStockistHeaderGuardTests(unittest.TestCase):
    def test_hiora_lukol_not_stockist_headers(self):
        for name in ("HIORA GA GEL", "HIORA MOUTH", "LUKOL SYP"):
            self.assertTrue(
                _stockist_name_looks_like_product_row(name), name
            )
            self.assertFalse(_looks_like_stockist_header(name), name)
            self.assertIsNone(
                _detect_stockist_from_page_text(name + "\n15ML 1 2 3 4\n"),
                name,
            )

    def test_genuine_agency_headers_still_detected(self):
        for name in (
            "SHRI RAM MEDICAL AGENCY",
            "NEW ERA PHARMACEUTICALS",
            "ABC DISTRIBUTORS",
            "SATARA DRUG HOUSE",
            "VARDHMAN MEDISALES PRIVATE LIMITED",
        ):
            self.assertTrue(_looks_like_stockist_header(name), name)
        self.assertIsNotNone(_detect_stockist_from_page_text(PAGE1_AGENCY))
        self.assertIn(
            "RAM",
            (_detect_stockist_from_page_text(PAGE1_AGENCY) or "").upper(),
        )

    def test_product_continuation_does_not_create_phantom_group(self):
        pages = [
            _page(0, PAGE1_AGENCY),
            _page(1, PAGE2_PRODUCT_CONTINUATION),
        ]
        self.assertIsNone(pages[1]["stockist"])
        groups = _group_pdf_pages_by_stockist(pages, image_only=False)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]["pages"]), 2)
        self.assertIn("RAM", groups[0]["stockist_name"].upper())

    def test_real_second_stockist_still_splits(self):
        pages = [
            _page(0, PAGE1_AGENCY),
            _page(1, PAGE2_NEW_AGENCY),
        ]
        groups = _group_pdf_pages_by_stockist(pages, image_only=False)
        self.assertEqual(len(groups), 2)
        self.assertEqual(len(groups[0]["pages"]), 1)
        self.assertEqual(len(groups[1]["pages"]), 1)

    def test_line_items_corroborated_against_page_text(self):
        result = {
            "line_items": [
                {"product_name": "HIORA GA GEL"},
                {"product_name": "STALE CONTAMINATED SKU FROM OTHER PDF"},
                {"product_name": "LUKOL SYP"},
            ],
            "totals": {"extra": {}},
        }
        out = _corroborate_statement_line_items_against_pages(
            result, PAGE2_PRODUCT_CONTINUATION, [2]
        )
        names = [i["product_name"] for i in out["line_items"]]
        self.assertEqual(names, ["HIORA GA GEL", "LUKOL SYP"])
        extra = out["totals"]["extra"]
        self.assertEqual(extra.get("line_item_page_corroboration"), "partial")
        self.assertTrue(extra.get("needs_review"))
        self.assertIn("orphan_line_items_vs_pages", extra.get("review_reasons") or [])
        unconfirmed = extra.get("unconfirmed_line_items") or []
        self.assertEqual(len(unconfirmed), 1)
        self.assertIn("STALE", unconfirmed[0]["product_name"])
        # Original evidence preserved for diagnostics.
        self.assertEqual(len(extra.get("line_items_pre_corroboration") or []), 3)

    def test_majority_orphan_basket_flags_failed_corroboration(self):
        result = {
            "line_items": [
                {"product_name": "ALIEN PRODUCT ALPHA"},
                {"product_name": "ALIEN PRODUCT BETA"},
                {"product_name": "HIORA GA GEL"},
            ],
            "totals": {"extra": {}},
        }
        out = _corroborate_statement_line_items_against_pages(
            result, PAGE2_PRODUCT_CONTINUATION, [2]
        )
        self.assertEqual(
            out["totals"]["extra"].get("line_item_page_corroboration"), "failed"
        )
        self.assertEqual(len(out["line_items"]), 1)
        self.assertEqual(out["line_items"][0]["product_name"], "HIORA GA GEL")


class ExtractionCacheIsolationTests(unittest.TestCase):
    def test_different_pdf_bytes_do_not_share_cache_key(self):
        key_a = _extraction_result_cache_key(b"%PDF-A-content", "a.pdf", "pdf")
        key_b = _extraction_result_cache_key(b"%PDF-B-content", "a.pdf", "pdf")
        self.assertNotEqual(key_a, key_b)
        # Filename alone must not collide when bytes differ.
        self.assertNotEqual(
            build_cache_key(sha256_bytes(b"one"), suffix="ss:pdf:.pdf"),
            build_cache_key(sha256_bytes(b"two"), suffix="ss:pdf:.pdf"),
        )

    def test_memory_cache_isolates_distinct_keys(self):
        backend = MemoryExtractionCache()
        backend.set("key-a", {"line_items": [{"product_name": "A"}]})
        backend.set("key-b", {"line_items": [{"product_name": "B"}]})
        self.assertEqual(
            backend.get("key-a")["line_items"][0]["product_name"], "A"
        )
        self.assertEqual(
            backend.get("key-b")["line_items"][0]["product_name"], "B"
        )

    def test_concurrent_cache_sets_stay_isolated_by_key(self):
        backend = MemoryExtractionCache()

        def _write(i: int):
            key = f"k-{i}"
            backend.set(key, {"line_items": [{"product_name": f"P{i}"}]})
            hit = backend.get(key)
            return hit["line_items"][0]["product_name"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            got = list(pool.map(_write, range(20)))
        self.assertEqual(got, [f"P{i}" for i in range(20)])
        # Cross-key contamination check.
        self.assertEqual(
            backend.get("k-3")["line_items"][0]["product_name"], "P3"
        )


class MultiStockistCompatibilityTests(unittest.TestCase):
    def test_existing_continuation_fixture_still_one_group(self):
        from tests.test_pdf_page_continuation_grouping import (
            PAGE1,
            PAGE2_CONTINUED,
            PAGE2_HEADER_REPRINT,
            _page as cont_page,
        )

        pages = [
            cont_page(0, PAGE1),
            cont_page(1, PAGE2_HEADER_REPRINT),
            cont_page(2, PAGE2_CONTINUED),
        ]
        groups = _group_pdf_pages_by_stockist(pages, image_only=True)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]["pages"]), 3)


if __name__ == "__main__":
    unittest.main()
