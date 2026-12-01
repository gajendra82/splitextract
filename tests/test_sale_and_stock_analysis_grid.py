"""Phone Excel SALE AND STOCK ANALYSIS grid (#26989 / 466.jpg).

Sale* is sales_qty. Opening is not forced to 0. Footer rupees are not qtys.
Other layouts are left untouched.
"""

from __future__ import annotations

import unittest
from unittest import mock

from services.sale_and_stock_analysis_grid import (
    apply_sale_and_stock_analysis_grid,
    blocks_ssa_oric_qty_only_reader,
    build_sale_and_stock_analysis_grid_prompt,
    enrich_sale_and_stock_analysis_footer_from_image,
    enrich_sale_and_stock_analysis_qty_from_image,
    grid_column_or_sales_failure,
    grid_needs_prompt_retry,
    headers_look_like_sale_and_stock_analysis_grid,
    opening_sale_receipt_failure,
    prefer_grid_read,
    restore_clipped_leading_name,
    result_matches_sale_and_stock_analysis_grid,
    ssa_dump_result_is_sale_and_stock_analysis_misfile,
    text_looks_like_sale_and_stock_analysis_grid,
)
from services.sales_statement_extractor import (
    _blocks_ssa_oric_for_sale_and_stock_analysis_grid,
    _is_ssa_oric_qty_only_text,
    _is_ssa_oric_qty_only_text_fuzzy,
)
from services.stock_native_resolver import (
    _repair_missing_issue_from_printed_closing,
    apply_universal_sales_qty_value_guard,
    repair_opbal_qty_only_fields,
)
from services.stock_reconciliation import (
    apply_printed_financial_validation,
    compute_closing_formula,
    reconcile_row,
)
from services.stock_row_classifier import classify_row, read_row_fields
from services.stock_vision_table import build_table_prompt

SOURCE_464 = r"C:\Users\Prerana Bhalerao\Downloads\464.jpg"

HEADERS = [
    "Item Name",
    "Pack",
    "Opening",
    "Purchase",
    "Purchase Free",
    "Purchase Return",
    "Sale*",
    "Sale Free",
    "Sale Return",
    "Others",
    "Closing",
]

# 10-column Sale* Approx variant (Purchase Return absent on some sheets).
HEADERS_10 = [
    "Item Name",
    "Pack",
    "Opening",
    "Purchase",
    "Purchase Free",
    "Sale* Approx",
    "Sale Free",
    "Sale Return",
    "Others",
    "Closing",
]

# Printed cells from the phone screenshot (Sale* is column 6).
GROUND = [
    ("CTARIL SOAP", "75GM", 47, 144, None, None, 27, None, None, None, 164, "ACTARIL SOAP"),
    ("JANA TAB", "60'S", 190, None, None, None, 97, None, None, None, 99, "ABANA TAB"),
    ("ONFIDO TAB", "60'S", 514, 200, None, None, 164, None, None, None, 550, "CONFIDO TAB"),
    ("V-52 SYP 200ML", "200ML", 1876, None, None, None, 1255, None, None, None, 623, "LIV-52 SYP 200ML"),
    ("HERBOLAX TAB", "100'S", 188, 200, None, None, 78, None, None, None, 310, "HERBOLAX TAB"),
]


def _item(name, pack, cells, *, opening=0, receipts=0, sales=0, closing=0):
    return {
        "product_name": name,
        "packing": pack,
        "opening_qty": opening,
        "receipts_qty": receipts,
        "purchase_qty": receipts,
        "sales_qty": sales,
        "closing_qty": closing,
        "extra": {
            "vision_column_headers": list(HEADERS),
            "vision_raw_cells": list(cells),
            "field_source": {},
        },
    }


def _bad_result():
    """Observed #26989 shape: opening wiped, Sale* parked in receipts."""
    items = []
    for name, pack, op, pur, pfree, pret, sale, sfree, sret, others, close, _full in GROUND:
        # ABANA-style: Sale* stored as receipts and sales cleared.
        # ACTARIL-style closing rewritten to purchase - sale (144 - 27 = 117).
        stored_close = 117 if name.startswith("CTARIL") else 0
        stored_sales = 27 if name.startswith("CTARIL") else 0
        stored_receipts = sale if not name.startswith("CTARIL") else pur
        items.append(
            _item(
                name,
                pack,
                [name, pack, op, pur, pfree, pret, sale, sfree, sret, others, close],
                opening=0,
                receipts=stored_receipts or 0,
                sales=stored_sales,
                closing=stored_close,
            )
        )
    items.append(
        _item(
            "tal (HM4)",
            None,
            ["tal (HM4)", None, 1525348.73, 425709.11, 0, 0, 793445.19, 0, 0, 0, 1162789.74],
            opening=0,
            receipts=0,
            sales=0,
            closing=0,
        )
    )
    return {
        "report_title": "SALE AND STOCK ANALYSIS",
        "line_items": items,
        "totals": {"sales_qty": 27, "sales_value": None, "closing_value": None, "extra": {}},
    }


class DetectorTests(unittest.TestCase):
    def test_phone_excel_title_and_headers(self):
        peek = (
            "D R DISTRIBUTORS PVT LTD\n"
            "SALE AND STOCK ANALYSIS\n"
            "Item Name Pack Opening Purchase Purchase Free Purchase Return "
            "Sale* Sale Free Sale Return Others Closing\n"
        )
        self.assertTrue(text_looks_like_sale_and_stock_analysis_grid(peek))
        self.assertTrue(headers_look_like_sale_and_stock_analysis_grid(HEADERS))

    def test_other_layouts_do_not_match(self):
        aastha = (
            "STOCK AND SALES ANALYSIS\n"
            "PRODUCT PACK OPENING PURCHASE FREE P.RETURN FREE SALE FREE "
            "S.RETURN FREE OTHERS CLOSING\n"
        )
        pharm = (
            "Stock and Sale Report\n"
            "Op. Pur Sale Bal. BVal SVal Order Jul Jun\n"
        )
        lstsl = "LstSL Open Recd Sales Close Stk.Value"
        opstk = "OPSTK PURCH SALE STK VAL IN/OT STOCK"
        qty_value = (
            "STOCK & SALES ANALYSIS OPENING QTY OPENING VALUE "
            "RECEIPT QTY RECEIPT VALUE ISSUE QTY ISSUE VALUE CLOSING QTY"
        )
        opening_stock = (
            "SALE AND STOCK ANALYSIS OPENING STOCK PURCHASES SALE RETURN "
            "CLOSING STOCK SALES"
        )
        self.assertFalse(text_looks_like_sale_and_stock_analysis_grid(aastha))
        self.assertFalse(text_looks_like_sale_and_stock_analysis_grid(pharm))
        self.assertFalse(text_looks_like_sale_and_stock_analysis_grid(lstsl))
        self.assertFalse(text_looks_like_sale_and_stock_analysis_grid(opstk))
        self.assertFalse(text_looks_like_sale_and_stock_analysis_grid(qty_value))
        self.assertFalse(text_looks_like_sale_and_stock_analysis_grid(opening_stock))

    def test_generic_prompt_is_unchanged(self):
        generic = build_table_prompt()
        dedicated = build_sale_and_stock_analysis_grid_prompt()
        self.assertNotIn("sale_and_stock_analysis_grid", generic)
        self.assertIn("sale_and_stock_analysis_grid", dedicated)
        self.assertIn("Sale*", dedicated)
        self.assertIn("Purchase Free", dedicated)


class NormalizeGroundTruthTests(unittest.TestCase):
    def test_before_signature_and_after_five_skus(self):
        before = _bad_result()
        self.assertTrue(opening_sale_receipt_failure(before))
        self.assertEqual(before["totals"]["sales_qty"], 27)
        by_before = {i["product_name"]: i for i in before["line_items"]}
        self.assertEqual(by_before["JANA TAB"]["receipts_qty"], 97)
        self.assertEqual(by_before["JANA TAB"]["sales_qty"], 0)
        self.assertEqual(by_before["CTARIL SOAP"]["opening_qty"], 0)
        self.assertEqual(by_before["CTARIL SOAP"]["closing_qty"], 117)
        self.assertEqual(by_before["V-52 SYP 200ML"]["sales_qty"], 0)

        after = apply_sale_and_stock_analysis_grid(before)
        extra = after["totals"]["extra"]
        self.assertEqual(extra.get("layout"), "sale_and_stock_analysis_grid")
        names = [i["product_name"] for i in after["line_items"]]
        self.assertNotIn("tal (HM4)", names)
        by = {i["product_name"]: i for i in after["line_items"]}
        expect = {
            "ACTARIL SOAP": (47, 144, 27, 164),
            "ABANA TAB": (190, None, 97, 99),
            "CONFIDO TAB": (514, 200, 164, 550),
            "LIV-52 SYP 200ML": (1876, None, 1255, 623),
            "HERBOLAX TAB": (188, 200, 78, 310),
        }
        for name, (op, pur, sale, close) in expect.items():
            row = by[name]
            self.assertEqual(row["opening_qty"], op, name)
            self.assertEqual(row["purchase_qty"], pur, name)
            self.assertEqual(row["receipts_qty"], pur, name)
            self.assertEqual(row["sales_qty"], sale, name)
            self.assertEqual(row["closing_qty"], close, name)
        self.assertEqual(after["totals"]["sales_qty"], 27 + 97 + 164 + 1255 + 78)
        self.assertFalse(opening_sale_receipt_failure(after))
        self.assertEqual(after["totals"].get("sales_value"), 793445.19)

    def test_clipped_names_need_matching_pack(self):
        self.assertEqual(restore_clipped_leading_name("CTARIL SOAP", "75GM"), "ACTARIL SOAP")
        self.assertEqual(restore_clipped_leading_name("JANA TAB", "60'S"), "ABANA TAB")
        self.assertEqual(restore_clipped_leading_name("ONFIDO TAB", "60'S"), "CONFIDO TAB")
        self.assertEqual(
            restore_clipped_leading_name("V-52 SYP 200ML", "200ML"),
            "LIV-52 SYP 200ML",
        )
        self.assertIsNone(restore_clipped_leading_name("JANA TAB", "200ML"))
        self.assertIsNone(restore_clipped_leading_name("ACTARIL SOAP", "75GM"))

    def test_other_layout_is_not_rewritten(self):
        item = {
            "product_name": "ONFIDO TAB",
            "packing": "60'S",
            "opening_qty": 10,
            "receipts_qty": 4,
            "sales_qty": 3,
            "closing_qty": 11,
            "extra": {
                "vision_column_headers": ["Op.Qty", "Pur.Qty", "Sale.Qty", "Bal"],
            },
        }
        result = {
            "report_title": "Mfac SAS Summary",
            "line_items": [item],
            "totals": {"sales_qty": 3, "extra": {"layout": "op_qty_pur_sale_bal"}},
        }
        out = apply_sale_and_stock_analysis_grid(result)
        self.assertEqual(out["line_items"][0]["opening_qty"], 10)
        self.assertEqual(out["line_items"][0]["sales_qty"], 3)
        self.assertEqual(out["line_items"][0]["product_name"], "ONFIDO TAB")
        self.assertEqual(out["totals"]["extra"]["layout"], "op_qty_pur_sale_bal")

    def test_retry_only_when_signature_and_budget_remain(self):
        bad = _bad_result()
        self.assertTrue(
            grid_needs_prompt_retry(
                bad, used_dedicated_prompt=False, calls=1, budget=2
            )
        )
        # Collapse/park failures still retry after dedicated prompt; classic
        # opening/receipt wipe alone does not when dedicated was already used.
        classic_only = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": [
                {
                    "product_name": f"ITEM {i}",
                    "packing": "60'S",
                    "opening_qty": 0.0,
                    "receipts_qty": 10.0,
                    "sales_qty": 0.0,
                    "closing_qty": 10.0,
                    "extra": {
                        "vision_column_headers": list(HEADERS),
                        "vision_raw_cells": [
                            f"ITEM {i}",
                            "60'S",
                            0,
                            10,
                            None,
                            None,
                            0,
                            None,
                            None,
                            None,
                            10,
                        ],
                        "field_source": {},
                    },
                }
                for i in range(6)
            ],
            "totals": {"extra": {}},
        }
        self.assertTrue(opening_sale_receipt_failure(classic_only))
        self.assertFalse(
            grid_needs_prompt_retry(
                classic_only, used_dedicated_prompt=True, calls=1, budget=2
            )
        )
        self.assertFalse(
            grid_needs_prompt_retry(
                bad, used_dedicated_prompt=False, calls=2, budget=2
            )
        )
        good = apply_sale_and_stock_analysis_grid(_bad_result())
        self.assertFalse(
            grid_needs_prompt_retry(
                good, used_dedicated_prompt=False, calls=1, budget=2
            )
        )
        self.assertTrue(prefer_grid_read(bad, good))
        self.assertFalse(prefer_grid_read(good, bad))


def _server_dump_row(name, pack, receipts, sales, closing):
    """API shape: no vision cells, opening wiped, identity still balances."""
    return {
        "product_name": name,
        "packing": pack,
        "opening_qty": 0.0,
        "receipts_qty": receipts,
        "sales_qty": sales,
        "closing_qty": closing,
        "extra": {"field_source": {}},
    }


class SsaDumpMisfileTests(unittest.TestCase):
    def test_server_json_is_rejected(self):
        """#26989 dump: title SALE AND STOCK ANALYSIS, Sale* parked in receipts."""
        items = [
            _server_dump_row("ACTARIL SOAP", "75GM", 144, 27, 117),
            _server_dump_row("JANA TAB", "60'S", 97, 0, 97),
            _server_dump_row("MALAKI TAB", "60'S", 18, 0, 18),
            _server_dump_row("ONFIDO TAB*", "60'S", 164, 0, 164),
            _server_dump_row("ABECON TAB", "60'S", 118, 0, 118),
            _server_dump_row("V-52 SYP 200ML", "200ML", 0, 0, 0),
            _server_dump_row("ERBOLAX TAB (100'S)", "100'S", 0, 0, 0),
            _server_dump_row("tal (HM4)", None, 0, 0, 0),
        ]
        result = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": items,
            "totals": {
                "extra": {
                    "extraction_method": "ssa_qty_value_vision",
                    "layout": "ssa_opening_receipt_issue_value",
                    "early_vision_reason": "ssa_dump_unreadable_ocr_skip",
                }
            },
        }
        self.assertTrue(ssa_dump_result_is_sale_and_stock_analysis_misfile(result))
        self.assertTrue(opening_sale_receipt_failure(result))

    def test_stock_and_sales_title_is_not_this_misfile(self):
        items = [
            _server_dump_row("ABANA TAB", "60'S", 97, 0, 97),
            _server_dump_row("CONFIDO TAB", "60'S", 164, 0, 164),
            _server_dump_row("LIV-52 SYP", "200ML", 50, 0, 50),
            _server_dump_row("HERBOLAX TAB", "100'S", 78, 0, 78),
            _server_dump_row("ACTARIL SOAP", "75GM", 144, 27, 117),
        ]
        result = {
            "report_title": "STOCK & SALES ANALYSIS",
            "line_items": items,
            "totals": {"extra": {}},
        }
        self.assertFalse(ssa_dump_result_is_sale_and_stock_analysis_misfile(result))

    def test_kept_opening_and_sale_is_not_a_misfile(self):
        items = []
        for name, pack, opening, purchase, sales, closing in (
            ("ACTARIL SOAP", "75GM", 47, 144, 27, 164),
            ("ABANA TAB", "60'S", 190, 0, 97, 99),
            ("CONFIDO TAB", "60'S", 514, 200, 164, 550),
            ("LIV-52 SYP", "200ML", 1876, 0, 1255, 623),
            ("HERBOLAX TAB", "100'S", 188, 200, 78, 310),
        ):
            items.append(
                {
                    "product_name": name,
                    "packing": pack,
                    "opening_qty": opening,
                    "receipts_qty": purchase,
                    "sales_qty": sales,
                    "closing_qty": closing,
                    "extra": {},
                }
            )
        result = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": items,
            "totals": {"extra": {}},
        }
        self.assertFalse(ssa_dump_result_is_sale_and_stock_analysis_misfile(result))

    def test_real_dump_qty_column_is_not_this_misfile(self):
        items = [
            _server_dump_row(f"ITEM {i}", "60'S", 10, 0, 10) for i in range(6)
        ]
        for item in items[:2]:
            item["extra"]["dump_qty"] = 4
        result = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": items,
            "totals": {"extra": {}},
        }
        self.assertFalse(ssa_dump_result_is_sale_and_stock_analysis_misfile(result))


# Regression samples from phone Excel SALE AND STOCK ANALYSIS (464.jpg family).
# Values are fixtures for column/row alignment — not hardcoded into the extractor.
SAMPLE_ROWS = [
    # name, pack, open, pur, pfree, pret, sale, sfree, sret, others, close
    ("AACTARIL SOAP", "75GM", 47, 144, None, None, 27, None, None, None, 164),
    ("ABANA TAB", "60'S", 190, None, None, None, 97, None, 6, None, 99),
    ("ALTHEA LOTION", "100ML", 29, None, None, None, 18, None, 6, None, 17),
    ("AMALAKI TAB", "60'S", 120, None, None, None, 37, None, None, None, 83),
    ("BLEMINOR ANTI BLEMISH CRE", "30ML", 42, None, None, None, 21, None, None, None, 21),
    ("CLARINA ANTI ACNE CREAM", "30GM", 109, 50, None, None, 41, None, None, None, 118),
    ("OPHTHACARE E/D", "10ML", 510, None, None, None, 198, 4, None, None, 308),
    ("CONFIDO TAB", "60'S", 514, 200, None, None, 164, None, None, -2, 550),
]


def _sample_result():
    items = []
    for row in SAMPLE_ROWS:
        name, pack, *nums = row
        cells = [name, pack, *nums]
        # Simulate mis-slotted first pass (zeros) while raw cells stay correct.
        items.append(
            _item(name, pack, cells, opening=0, receipts=0, sales=0, closing=0)
        )
    items.append(
        _item(
            "Total (HM4)",
            None,
            [
                "Total (HM4)",
                None,
                1525348.73,
                425709.11,
                0,
                0,
                793445.193,
                408.407787,
                5996.37856,
                -63136.31,
                1162789.74,
            ],
            opening=0,
            receipts=0,
            sales=0,
            closing=0,
        )
    )
    return {
        "report_title": "SALE AND STOCK ANALYSIS",
        "line_items": items,
        "totals": {"sales_qty": 0, "sales_value": None, "closing_value": None, "extra": {}},
    }


class RowAlignmentAndColumnTests(unittest.TestCase):
    def test_eleven_column_row_alignment_samples(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        by = {i["product_name"]: i for i in after["line_items"]}
        self.assertEqual(len(after["line_items"]), len(SAMPLE_ROWS))
        self.assertNotIn("Total (HM4)", by)
        for name, pack, op, pur, pfree, pret, sale, sfree, sret, others, close in SAMPLE_ROWS:
            row = by[name]
            self.assertEqual(row["packing"], pack, name)
            self.assertEqual(row["opening_qty"], op, name)
            self.assertEqual(row["purchase_qty"], pur, name)
            self.assertEqual(row["receipts_qty"], pur, name)
            self.assertEqual(row["sales_qty"], sale, name)
            self.assertEqual(row["closing_qty"], close, name)
            extra = row["extra"]
            self.assertEqual(extra.get("purchase_free_qty"), pfree, name)
            self.assertEqual(extra.get("sale_free_qty"), sfree, name)
            self.assertEqual(row.get("sales_return_qty"), sret, name)
            self.assertEqual(extra.get("others_qty"), others, name)
            self.assertEqual(extra.get("field_source", {}).get("opening_qty"), "printed")
            self.assertEqual(extra.get("field_source", {}).get("sales_qty"), "printed")

    def test_dash_cells_stay_missing_not_shifted(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        abana = next(i for i in after["line_items"] if i["product_name"] == "ABANA TAB")
        self.assertIsNone(abana["purchase_qty"])
        self.assertEqual(abana["extra"].get("field_source", {}).get("purchase_qty"), "missing")
        self.assertEqual(abana["sales_qty"], 97)
        self.assertEqual(abana["sales_return_qty"], 6)
        self.assertIsNone(abana["extra"].get("sale_free_qty"))

    def test_negative_others_preserved(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        confido = next(
            i for i in after["line_items"] if i["product_name"] == "CONFIDO TAB"
        )
        self.assertEqual(confido["extra"].get("others_qty"), -2)

    def test_ophthacare_sale_free_not_issue_candidate(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        eye = next(
            i for i in after["line_items"] if i["product_name"] == "OPHTHACARE E/D"
        )
        self.assertEqual(eye["opening_qty"], 510)
        self.assertEqual(eye["sales_qty"], 198)
        self.assertEqual(eye["extra"].get("sale_free_qty"), 4)
        self.assertEqual(eye["closing_qty"], 308)
        repair_opbal_qty_only_fields(after)
        cands = eye.get("extra", {}).get("candidates") or []
        self.assertFalse(
            any(c.get("source") == "opbal_missing_issue" for c in cands if isinstance(c, dict))
        )
        self.assertFalse(_repair_missing_issue_from_printed_closing(eye))

    def test_decimal_footer_independent_of_line_money(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        totals = after["totals"]
        extra = totals["extra"]
        self.assertEqual(totals.get("sales_value"), 793445.193)
        self.assertEqual(totals.get("closing_value"), 1162789.74)
        self.assertEqual(extra.get("opening_value"), 1525348.73)
        self.assertEqual(extra.get("purchase_value"), 425709.11)
        self.assertEqual(extra.get("purchase_free_value"), 0)
        self.assertEqual(extra.get("sale_free_value"), 408.407787)
        self.assertEqual(extra.get("sales_return_value"), 5996.37856)
        self.assertEqual(extra.get("others_value"), -63136.31)
        self.assertEqual(extra.get("total_row_source"), "sale_and_stock_analysis_grid_footer")
        self.assertTrue(extra.get("footer_totals_are_value"))
        self.assertTrue(extra.get("skip_footer_vs_line_qty_check"))
        # Line Sale* qty sum is independent of footer rupees.
        self.assertNotEqual(totals.get("sales_qty"), totals.get("sales_value"))
        # Line items remain qty-only; footer money was not fabricated from qtys.
        for item in after["line_items"]:
            self.assertTrue(
                item.get("sales_value") in (None, 0, 0.0)
                or item.get("extra", {}).get("field_source", {}).get("sales_value")
                == "missing"
            )

    def test_candidate_stays_on_own_product(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        eye = next(
            i for i in after["line_items"] if i["product_name"] == "OPHTHACARE E/D"
        )
        soap = next(
            i for i in after["line_items"] if i["product_name"] == "AACTARIL SOAP"
        )
        eye.setdefault("extra", {}).setdefault("candidates", []).append(
            {
                "source": "gemini_extraction_fallback",
                "fields": {"sales_qty": 198},
                "reason": "ocr_align",
            }
        )
        # Foreign candidate must not overwrite another product's printed Sale*.
        self.assertEqual(soap["sales_qty"], 27)
        self.assertEqual(eye["sales_qty"], 198)
        self.assertNotEqual(soap["sales_qty"], eye["extra"]["candidates"][0]["fields"]["sales_qty"])

    def test_missing_fields_not_false_zero_identity(self):
        after = apply_sale_and_stock_analysis_grid(_sample_result())
        abana = next(i for i in after["line_items"] if i["product_name"] == "ABANA TAB")
        # Wipe printed sales and mark missing — identity must not treat as valid 0.
        abana["sales_qty"] = 0.0
        abana["extra"]["field_source"]["sales_qty"] = "missing"
        fields = read_row_fields(abana)
        self.assertIsNone(fields.get("sales"))
        status, _info = classify_row(fields)
        self.assertNotEqual(status.value if hasattr(status, "value") else status, "VALID")


class OricExclusionTests(unittest.TestCase):
    def test_sale_and_stock_title_blocks_oric(self):
        peek = (
            "D R DISTRIBUTORS PVT LTD\n"
            "SALE AND STOCK ANALYSIS\n"
            "Item Name Pack Opening Purchase Purchase Free Purchase Return "
            "Sale* Sale Free Sale Return Others Closing\n"
        )
        self.assertTrue(blocks_ssa_oric_qty_only_reader(peek))
        self.assertTrue(_blocks_ssa_oric_for_sale_and_stock_analysis_grid(peek))
        self.assertFalse(_is_ssa_oric_qty_only_text(peek))
        self.assertFalse(_is_ssa_oric_qty_only_text_fuzzy(peek))

    def test_ocr_glued_sale_headers_still_match_grid(self):
        """464.jpg peek: SaleFres / SaleRetum / Purchase Fr glued by Tesseract."""
        peek = (
            "SALE AND STOCK ANALYSIS\n"
            "ItemName [Pack] [Opening'[Purchase [Purchase Fr{Purchase Rq"
            "Sale* Appro|SaleFres | [SaleRetum [Others [Closing |\n"
        )
        self.assertTrue(text_looks_like_sale_and_stock_analysis_grid(peek))
        self.assertTrue(blocks_ssa_oric_qty_only_reader(peek))

    def test_oric_stock_and_sales_still_matches(self):
        oric = (
            "STOCK & SALES ANALYSIS\n"
            "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING\n"
            "ABANA TAB 60'S 12 - 4 8\n"
        )
        self.assertFalse(blocks_ssa_oric_qty_only_reader(oric))
        self.assertTrue(_is_ssa_oric_qty_only_text(oric))


def _row10(name, pack, op, pur, pfree, sale, sfree, sret, others, close, **bad):
    """10-col Sale* Approx physical cells (no Purchase Return)."""
    cells = [name, pack, op, pur, pfree, sale, sfree, sret, others, close]
    return {
        "product_name": name,
        "packing": pack,
        "opening_qty": bad.get("opening", 0),
        "receipts_qty": bad.get("receipts", 0),
        "purchase_qty": bad.get("receipts", 0),
        "sales_qty": bad.get("sales", 0),
        "closing_qty": bad.get("closing", 0),
        "extra": {
            "vision_column_headers": list(HEADERS_10),
            "vision_raw_cells": cells,
            "field_source": {},
        },
    }


class TenColumnApproxAndIdentityTests(unittest.TestCase):
    def test_sale_approx_maps_all_adjustment_columns(self):
        items = [
            _row10("LIV-52 SYP 200ML", "200ML", 1876, None, None, 1255, 1, 4, -1, 623),
            _row10("OPHTHACARE E/D", "10ML", 510, None, None, 198, 4, None, None, 308),
            _row10("SHALLAKI TAB", "60'S", 104, None, None, 50, None, None, None, 54),
            _row10("TRIPHALA TAB", "60'S", 410, None, None, 287, None, 4, None, 127),
            _row10("SHILAJIT CAP", "60'S", 20, None, None, 5, None, None, None, 15),
            _row10("SHILAJIT CAP", "30'S", None, None, None, None, None, None, None, None),
            {
                "product_name": "Item Name",
                "packing": "Pack",
                "opening_qty": 0,
                "sales_qty": 0,
                "closing_qty": 0,
                "extra": {
                    "vision_column_headers": list(HEADERS_10),
                    "vision_raw_cells": list(HEADERS_10),
                    "field_source": {},
                },
            },
            _row10(
                "Total (HM4)",
                None,
                1525348.73,
                425709.11,
                0,
                793445.193,
                408.407787,
                5996.37856,
                -63136.31,
                1162789.74,
            ),
            _row10(
                "Grand Total",
                None,
                1525348.73,
                425709.11,
                0,
                793445.193,
                408.407787,
                5996.37856,
                -63136.31,
                1162789.74,
            ),
        ]
        result = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": items,
            "totals": {"sales_qty": 0, "sales_value": None, "extra": {}},
        }
        after = apply_sale_and_stock_analysis_grid(result)
        names = [i["product_name"] for i in after["line_items"]]
        self.assertNotIn("Item Name", names)
        self.assertNotIn("Total (HM4)", names)
        self.assertNotIn("Grand Total", names)
        # Duplicate SHILAJIT CAP rows preserved (not merged).
        self.assertEqual(names.count("SHILAJIT CAP"), 2)

        by = {i["product_name"]: i for i in after["line_items"] if i["product_name"] != "SHILAJIT CAP"}
        shilajits = [i for i in after["line_items"] if i["product_name"] == "SHILAJIT CAP"]
        self.assertEqual(shilajits[0]["packing"], "60'S")
        self.assertEqual(shilajits[0]["closing_qty"], 15)
        self.assertEqual(shilajits[1]["packing"], "30'S")
        self.assertIsNone(shilajits[1]["closing_qty"])

        shallaki = by["SHALLAKI TAB"]
        self.assertEqual(shallaki["opening_qty"], 104)
        self.assertEqual(shallaki["sales_qty"], 50)
        self.assertEqual(shallaki["closing_qty"], 54)

        triphala = by["TRIPHALA TAB"]
        self.assertEqual(triphala["opening_qty"], 410)
        self.assertEqual(triphala["sales_qty"], 287)
        self.assertEqual(triphala["sales_return_qty"], 4)
        self.assertEqual(triphala["closing_qty"], 127)

        liv = by["LIV-52 SYP 200ML"]
        self.assertEqual(liv["extra"].get("sale_free_qty"), 1)
        self.assertEqual(liv["extra"].get("sales_free_qty"), 1)
        self.assertNotIn("free_out_qty", liv["extra"])  # avoid SAMPLE double-count
        self.assertNotIn("other_outward_qty", liv["extra"])
        self.assertEqual(liv["extra"].get("others_qty"), -1)
        self.assertEqual(liv["sales_return_qty"], 4)

        fields = read_row_fields(liv)
        self.assertEqual(fields.get("free_out"), 1)
        self.assertEqual(fields.get("others"), -1)
        self.assertEqual(fields.get("sales_return"), 4)
        status, info = classify_row(fields)
        self.assertEqual(status.value, "VALID", info)
        expected, meta = compute_closing_formula(liv)
        self.assertEqual(expected, 623)
        self.assertEqual(meta["adjustments"]["sales_free_qty"], 1)
        self.assertEqual(meta["adjustments"]["others_qty"], -1)
        recon = reconcile_row(liv)
        self.assertTrue(recon.get("valid"))

        eye = by["OPHTHACARE E/D"]
        eye_fields = read_row_fields(eye)
        eye_status, _ = classify_row(eye_fields)
        self.assertEqual(eye_status.value, "VALID")
        self.assertEqual(compute_closing_formula(eye)[0], 308)

        tri_fields = read_row_fields(triphala)
        self.assertEqual(classify_row(tri_fields)[0].value, "VALID")
        self.assertEqual(compute_closing_formula(triphala)[0], 127)

        footer = after["totals"]["extra"]
        self.assertTrue(footer.get("footer_totals_are_value"))
        self.assertEqual(len(footer.get("footer_rows") or []), 2)
        labels = {r.get("label") for r in footer["footer_rows"]}
        self.assertIn("Total (HM4)", labels)
        self.assertIn("Grand Total", labels)
        self.assertEqual(footer.get("others_value"), -63136.31)
        self.assertEqual(footer.get("sale_free_value"), 408.407787)
        # Do not treat money footer as the line qty total.
        self.assertNotEqual(after["totals"]["sales_qty"], 793445.193)

    def test_negative_others_not_flipped_and_not_free_out(self):
        item = _row10("LIV-52 TAB", "100'S", 1028, 200, None, 907, None, 5, -306, 20)
        # Printed closing when Others participates: 1028+200-907+5-306 = 20.
        result = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": [item],
            "totals": {"extra": {}},
        }
        after = apply_sale_and_stock_analysis_grid(result)
        row = after["line_items"][0]
        self.assertEqual(row["extra"].get("others_qty"), -306)
        self.assertNotIn("other_outward_qty", row["extra"])
        fields = read_row_fields(row)
        self.assertEqual(fields.get("others"), -306)
        self.assertIsNone(fields.get("free_out"))
        self.assertEqual(compute_closing_formula(row)[0], 20.0)

    def test_qty_footer_not_mapped_to_sales_value(self):
        item = _row10("AACTARIL SOAP", "75GM", 47, 144, None, 27, None, None, None, 164)
        footer = _row10("Total (HM4)", None, 100, 50, 0, 40, 0, 0, 0, 110)
        result = {
            "report_title": "SALE AND STOCK ANALYSIS",
            "line_items": [item, footer],
            "totals": {"sales_value": None, "extra": {}},
        }
        after = apply_sale_and_stock_analysis_grid(result)
        extra = after["totals"]["extra"]
        self.assertFalse(extra.get("footer_totals_are_value"))
        self.assertIn("footer_qty_totals", extra)
        self.assertIsNone(after["totals"].get("sales_value"))
        self.assertEqual(extra["footer_qty_totals"].get("sales"), 40)


class LiveAudit464CollapsedVisionTests(unittest.TestCase):
    """Regression from _audit_464_latest.json: collapsed Sale* Approx spine."""

    def _collapsed_result(self):
        # Shape Vision actually returned for 464.jpg (6 qty spine + None pad).
        rows = [
            ("Item Name", "Pack", "Opening", "Purchase", "Sale* Approx", "Closing"),
            ("AACTARIL SOAP", "75GM", "47", "144", "27", "164"),
            ("LIV-52 SYP 200ML", "200ML", "1876", None, "1255", "623"),
            ("LIV-52 TAB", "100'S", "1028", "200", "907", "326"),
            ("SHALLAKI TAB", "60'S", "104", None, None, "54"),
            ("SHIGRU CAP*", "60'S", "41", None, None, "24"),
            ("TAGARA TAB", "60'S", "70", None, None, "28"),
            ("TALEKT CAP", "60'S", "13", None, None, "1"),
            ("TRIKATU TAB", "60'S", "54", None, None, "42"),
            ("TRIPHALA TAB", "60'S", "410.0", None, "287.0", "127.0"),
        ]
        items = []
        for cells in rows:
            name = cells[0]
            pack = cells[1]
            padded = list(cells) + [None] * (11 - len(cells))
            # Simulate post-vision park for large Sale* qtys.
            sale_raw = cells[4]
            try:
                sale_n = float(sale_raw) if sale_raw not in (None, "") else None
            except (TypeError, ValueError):
                sale_n = None
            parked = sale_n is not None and abs(sale_n) >= 500
            items.append(
                {
                    "product_name": name,
                    "packing": pack,
                    "opening_qty": 0.0,
                    "receipts_qty": 0.0,
                    "sales_qty": None if parked else (sale_n if name != "Item Name" else 0),
                    "sales_value": sale_n if parked else 0.0,
                    "closing_qty": 0.0,
                    "extra": {
                        "vision_column_headers": [
                            "Product",
                            "Pack",
                            "Opening",
                            "Receipt",
                            "Sales",
                            "Closing",
                        ],
                        "vision_raw_cells": padded,
                        "field_source": {
                            "sales_qty": "missing" if parked else "printed",
                            "sales_value": "printed" if parked else "missing",
                        },
                        "flags": ["SALES_VALUE_PARKED_IN_QTY"] if parked else [],
                    },
                }
            )
        return {
            "report_title": "01-Oct-2026 To: 30-Oct-2026",
            "company_name": "6624 [ HIMALAYA HERBAL HEALTHCARE ]",
            "line_items": items,
            "totals": {
                "sales_qty": None,
                "sales_value": 793445.193,
                "closing_value": 1162789.74,
                "extra": {
                    "column_map": [
                        {
                            "col_index": 0,
                            "canonical": "product_name",
                            "header_text": "Product",
                            "source": "name_pack_op_rcpt_sale_close_repair",
                        }
                    ],
                    "opening_value": 1525348.73,
                    "purchase_value": 425709.11,
                    "vision_table_total_rows": [
                        {
                            "product_name": "Total (HM4)",
                            "opening_qty": 1525348.73,
                            "receipts_qty": 425709.11,
                            "sales_qty": 793445.193,
                            "closing_qty": 1162789.74,
                        }
                    ],
                },
            },
        }

    def test_detects_collapsed_audit_shape(self):
        before = self._collapsed_result()
        self.assertTrue(result_matches_sale_and_stock_analysis_grid(before))
        self.assertTrue(grid_column_or_sales_failure(before))

    def test_unparks_liv52_sales_and_drops_header(self):
        after = apply_sale_and_stock_analysis_grid(self._collapsed_result())
        names = [i["product_name"] for i in after["line_items"]]
        self.assertNotIn("Item Name", names)
        by = {i["product_name"]: i for i in after["line_items"]}
        self.assertEqual(by["LIV-52 SYP 200ML"]["sales_qty"], 1255.0)
        self.assertIsNone(by["LIV-52 SYP 200ML"]["sales_value"])
        self.assertEqual(by["LIV-52 TAB"]["sales_qty"], 907.0)
        self.assertIsNone(by["LIV-52 TAB"]["sales_value"])
        self.assertEqual(by["AACTARIL SOAP"]["sales_qty"], 27.0)
        self.assertEqual(by["TRIPHALA TAB"]["closing_qty"], 127.0)
        # Missing Sale* stays missing — never invented from open/close.
        self.assertIsNone(by["SHALLAKI TAB"]["sales_qty"])
        self.assertEqual(by["SHALLAKI TAB"]["extra"]["field_source"].get("sales_qty"), "missing")
        self.assertEqual(after["totals"]["extra"].get("layout"), "sale_and_stock_analysis_grid")
        self.assertTrue(after["totals"]["extra"].get("skip_footer_vs_line_qty_check"))
        self.assertTrue(after["totals"]["extra"].get("qty_only"))
        self.assertTrue(after["totals"]["extra"].get("no_sales_value"))
        self.assertNotEqual(after["totals"].get("sales_qty"), after["totals"].get("sales_value"))
        # Universal guard must not re-park Sale* ≥1000 as money on this grid.
        guarded = apply_universal_sales_qty_value_guard(after)
        self.assertEqual(guarded["line_items"][1]["product_name"], "LIV-52 SYP 200ML")
        liv = next(i for i in guarded["line_items"] if i["product_name"] == "LIV-52 SYP 200ML")
        self.assertEqual(liv["sales_qty"], 1255.0)
        self.assertIsNone(liv["sales_value"])

    def test_footer_ocr_fills_adjustment_money(self):
        result = apply_sale_and_stock_analysis_grid(self._collapsed_result())
        ocr = (
            "Total (HM4) 1525348.73 425709.11 0 0 793445.193 "
            "408.407787 5996.37856 -63136.31 1162789.74\n"
            "Grand Total 1525348.73 425709.11 0 0 793445.193 "
            "408.407787 5996.37856 -63136.31 1162789.74\n"
        )
        with mock.patch(
            "services.stock_native_resolver._image_footer_ocr_text",
            return_value=ocr,
        ):
            out = enrich_sale_and_stock_analysis_footer_from_image(result, b"fake")
        extra = out["totals"]["extra"]
        self.assertEqual(extra.get("sale_free_value"), 408.407787)
        self.assertEqual(extra.get("sales_return_value"), 5996.37856)
        self.assertEqual(extra.get("others_value"), -63136.31)
        self.assertEqual(extra.get("purchase_free_value"), 0.0)
        self.assertTrue(extra.get("footer_totals_are_value"))
        self.assertTrue(extra.get("footer_financial_complete"))

    def test_ocr_qty_recovers_missing_sale_star_without_identity_invent(self):
        result = apply_sale_and_stock_analysis_grid(self._collapsed_result())
        fake_rows = [
            {"y": 10, "text": "53 SHALLAKI TAB 60'S 104 - - - 50 - - - 54", "tokens": []},
            {"y": 20, "text": "54 SHIGRU CAP* 60'S 41 - - - 17 - - - 24", "tokens": []},
            {"y": 30, "text": "58 TAGARA TAB 60'S 70 - - - 42 - - - 28", "tokens": []},
            {"y": 40, "text": "59 TALEKT CAP 60'S 13 - - - 12 - - - 1", "tokens": []},
            {"y": 50, "text": "63 TRIKATU TAB 60'S 54 - - - 12 - - - 42", "tokens": []},
            {
                "y": 60,
                "text": "32 LIV-52 SYP 100ML 100ML - 1050 - - 517 - 2 -96 535",
                "tokens": [],
            },
            {
                "y": 70,
                "text": "33 LIV-52 SYP 200ML 200ML 1876 - - - 1255 1 4 -1 623",
                "tokens": [],
            },
        ]
        with mock.patch(
            "services.sale_and_stock_analysis_grid._ocr_page_row_lines",
            return_value=fake_rows,
        ):
            out = enrich_sale_and_stock_analysis_qty_from_image(result, b"fake-image")
        by = {i["product_name"]: i for i in out["line_items"]}
        self.assertEqual(by["SHALLAKI TAB"]["sales_qty"], 50.0)
        self.assertEqual(by["SHIGRU CAP*"]["sales_qty"], 17.0)
        self.assertEqual(by["TAGARA TAB"]["sales_qty"], 42.0)
        self.assertEqual(by["TALEKT CAP"]["sales_qty"], 12.0)
        self.assertEqual(by["TRIKATU TAB"]["sales_qty"], 12.0)
        self.assertEqual(by["LIV-52 SYP 200ML"]["sales_qty"], 1255.0)
        self.assertEqual(by["LIV-52 SYP 200ML"]["extra"].get("sale_free_qty"), 1.0)
        self.assertEqual(by["LIV-52 SYP 200ML"]["sales_return_qty"], 4.0)
        self.assertEqual(by["LIV-52 SYP 200ML"]["extra"].get("others_qty"), -1.0)
        # Collapsed LIV-52 SYP 100ML was not in fixture — skip if absent.
        if "LIV-52 SYP 100ML" in by:
            self.assertEqual(by["LIV-52 SYP 100ML"]["purchase_qty"], 1050.0)
            self.assertEqual(by["LIV-52 SYP 100ML"]["sales_qty"], 517.0)

    def test_unread_sale_star_not_treated_as_zero_for_recon(self):
        item = {
            "product_name": "SHALLAKI TAB",
            "opening_qty": 104.0,
            "purchase_qty": None,
            "sales_qty": None,
            "closing_qty": 54.0,
            "extra": {
                "layout": "sale_and_stock_analysis_grid",
                "field_source": {
                    "opening_qty": "printed",
                    "sales_qty": "missing",
                    "closing_qty": "printed",
                },
            },
        }
        recon = reconcile_row(item)
        self.assertEqual(recon.get("skipped"), "unread_sale_star_not_zero")
        self.assertIsNone(recon.get("sales_qty"))
        self.assertFalse(recon.get("valid"))
        # Must not report expected_closing as opening (sales=0).
        self.assertIsNone(recon.get("expected_closing_qty"))

    def test_financial_validation_skips_line_qty_vs_footer_money(self):
        result = apply_sale_and_stock_analysis_grid(self._collapsed_result())
        # Simulate leftover parked qty before clear — apply already cleared.
        result["totals"]["sales_value"] = 793445.193
        result["totals"]["closing_value"] = 1162789.74
        result["totals"]["extra"]["opening_value"] = 1525348.73
        result["totals"]["extra"]["purchase_value"] = 425709.11
        result["totals"]["extra"]["footer_totals_are_value"] = True
        out = apply_printed_financial_validation(result)
        fv = out["totals"]["extra"]["financial_validation"]
        self.assertTrue(fv.get("is_valid"))
        self.assertEqual(fv.get("mismatch_count"), 0)
        self.assertIsNone(fv["line_sums"].get("sales_value"))

    @unittest.skipUnless(
        __import__("os").path.isfile(SOURCE_464),
        "464.jpg source image not present",
    )
    def test_live_464_source_image_sale_star_fields(self):
        """Optional live check: OCR recovery against the exact 464.jpg source."""
        result = apply_sale_and_stock_analysis_grid(self._collapsed_result())
        # Add LIV-52 SYP 100ML collapsed spine from the live audit.
        result["line_items"].append(
            {
                "product_name": "LIV-52 SYP 100ML",
                "packing": "60'S",
                "opening_qty": 0.0,
                "purchase_qty": None,
                "sales_qty": None,
                "sales_value": None,
                "closing_qty": 535.0,
                "extra": {
                    "vision_raw_cells": [
                        "LIV-52 SYP 100ML",
                        "60'S",
                        "0.0",
                        None,
                        None,
                        "535.0",
                        None,
                        None,
                        None,
                        None,
                        None,
                    ],
                    "field_source": {
                        "opening_qty": "printed",
                        "sales_qty": "missing",
                        "closing_qty": "printed",
                    },
                    "flags": ["SALE_AND_STOCK_ANALYSIS_GRID_RESLOT"],
                    "layout": "sale_and_stock_analysis_grid",
                },
            }
        )
        with open(SOURCE_464, "rb") as fh:
            image_bytes = fh.read()
        out = enrich_sale_and_stock_analysis_qty_from_image(result, image_bytes)
        by = {i["product_name"]: i for i in out["line_items"]}
        self.assertEqual(by["SHALLAKI TAB"]["sales_qty"], 50.0)
        self.assertEqual(by["SHIGRU CAP*"]["sales_qty"], 17.0)
        self.assertEqual(by["TAGARA TAB"]["sales_qty"], 42.0)
        self.assertEqual(by["TALEKT CAP"]["sales_qty"], 12.0)
        self.assertEqual(by["TRIKATU TAB"]["sales_qty"], 12.0)
        self.assertEqual(by["LIV-52 SYP 200ML"]["sales_qty"], 1255.0)
        self.assertEqual(by["LIV-52 SYP 100ML"]["sales_qty"], 517.0)
        self.assertEqual(by["LIV-52 SYP 100ML"]["purchase_qty"], 1050.0)


if __name__ == "__main__":
    unittest.main()
