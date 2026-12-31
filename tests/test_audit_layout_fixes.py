"""Layout-family fixes found by the stockist audit (Oct 2026, ZEAL / Vijay Dixit).

1. Unlabeled trailing number after CLOSING must not overwrite closing_qty
   (OPENING|RECEIPT|ISSUE|CLOSING + LMS/value-in-K column; audit #30455, #28826).
2. A purchase register (SUPPLIER NAME | INVOICE NO. ...) under the grid ends it.
3. Bare money footers ("VALUE 208115.10") are not products.
"""

from __future__ import annotations

import unittest

from services.stock_header_resolver import _assign_cells_by_column_bands
from services.stock_native_resolver import build_line_items_from_tokens

# x centres of a qty-only grid: name, OPENING, RECEIPT, ISSUE, CLOSING (pitch 0.1)
CENTERS = [
    (0, 0.15, "product_name"),
    (1, 0.50, "opening_qty"),
    (2, 0.60, "receipts_qty"),
    (3, 0.70, "sales_qty"),
    (4, 0.80, "closing_qty"),
]


def _tok(text, x, idx=None):
    t = {"text": text, "x": x}
    if idx is not None:
        t["col_index"] = idx
    return t


def _fields(tokens):
    fields = {c: None for _i, _x, c in CENTERS}
    return _assign_cells_by_column_bands(tokens, CENTERS, 0.10, fields)["fields"]


class TestUnlabeledTrailingColumn(unittest.TestCase):
    def test_trailing_number_does_not_replace_closing(self):
        # "LIV 52 TAB.  92  -  2  90   7"  (7 printed after CLOSING, no header)
        f = _fields([_tok("LIV 52 TAB.", 0.12), _tok("92", 0.50), _tok("-", 0.60),
                     _tok("2", 0.70), _tok("90", 0.81), _tok("7", 0.88)])
        self.assertEqual(f["closing_qty"], "90")
        self.assertEqual(f["opening_qty"], "92")

    def test_lone_far_right_closing_is_kept(self):
        # Only one token in the last band: never dropped, even if right-shifted.
        f = _fields([_tok("PILEX TAB", 0.12), _tok("10", 0.50), _tok("-", 0.60),
                     _tok("3", 0.70), _tok("7", 0.89)])
        self.assertEqual(f["closing_qty"], "7")

    def test_decimal_amount_near_header_does_not_replace_right_aligned_closing(self):
        # Review case: Sal.Amt 520.50 bleeds next to the CLOSING header and the
        # real closing qty 6 is printed far right - keep the existing rule ('6').
        centers = [(0, 0.15, "product_name"), (1, 2.0, "sales_qty"), (2, 3.0, "closing_qty")]
        fields = {c: None for _i, _x, c in centers}
        out = _assign_cells_by_column_bands(
            [_tok("ABANA", 0.1), _tok("4", 2.0), _tok("520.50", 2.85), _tok("6", 3.35)],
            centers, 0.5, fields,
        )["fields"]
        self.assertEqual(out["closing_qty"], "6")

    def test_dash_closing_kept_over_trailing_zero(self):
        f = _fields([_tok("LUKOL TAB.", 0.12), _tok("-", 0.50), _tok("-", 0.60),
                     _tok("-", 0.70), _tok("-", 0.80), _tok("0", 0.88)])
        self.assertEqual(f["closing_qty"], "-")


COLUMNS = [
    {"col_index": 0, "canonical": "product_name", "header_text": "ITEM DESCRIPTION"},
    {"col_index": 1, "canonical": "opening_qty", "header_text": "OPENING"},
    {"col_index": 2, "canonical": "receipts_qty", "header_text": "RECEIPT"},
    {"col_index": 3, "canonical": "sales_qty", "header_text": "ISSUE"},
    {"col_index": 4, "canonical": "closing_qty", "header_text": "CLOSING"},
]


def _row(*cells):
    return [{"text": str(c), "col_index": i} for i, c in enumerate(cells)]


class TestGridTerminators(unittest.TestCase):
    def test_purchase_register_ends_grid(self):
        rows = [
            _row("GASEX SYP ELACHI", 44, "-", 3, 41),
            _row("SUPPLIER NAME INVOICE NO. DATE RECEIVE DATE AMOUNT"),
            _row("HIMALAYA WELLNESS COMPANY", 5096112897, "-", "-", 168517),
        ]
        items = build_line_items_from_tokens(COLUMNS, rows)
        names = [i["product_name"] for i in items]
        self.assertEqual(names, ["GASEX SYP ELACHI"])

    def test_second_company_grid_after_register_is_kept(self):
        rows = [
            _row("GASEX SYP ELACHI", 44, "-", 3, 41),
            _row("SUPPLIER NAME INVOICE NO. DATE RECEIVE DATE AMOUNT"),
            _row("HIMALAYA WELLNESS COMPANY *DN1234 05/10/2026", 12345),
            _row("HIMALAYA ZEAL"),
            _row("LIV 52 TAB", 10, 5, 3, 12),
        ]
        items = build_line_items_from_tokens(COLUMNS, rows)
        names = [i["product_name"] for i in items]
        self.assertIn("GASEX SYP ELACHI", names)
        self.assertIn("LIV 52 TAB", names)
        self.assertFalse(any("DN1234" in n or "SUPPLIER" in n for n in names), names)

    def test_bare_value_footer_is_not_a_product(self):
        rows = [_row("GASEX SYP ELACHI", 44, "-", 3, 41), _row("VALUE 208115.10")]
        items = build_line_items_from_tokens(COLUMNS, rows)
        self.assertEqual([i["product_name"] for i in items], ["GASEX SYP ELACHI"])


# Marg STOCK & SALES ANALYSIS: two-row header (audit #25923, #27335).
_MARG_TWO_ROW = [
    ["NAVEEN MEDICAL STORE", "", "", "", "", "", "", "", "", "", ""],
    ["STOCK & SALES ANALYSIS  (HIMALAYA (HI)) 01-10-2026 - 31-10-2026"] + [""] * 10,
    ["ITEM DESCRIPTION", "OPENING", "", " SALE", "REPL./", "TOTAL", "", "PURCHASE", "REPL./", "CLOSING", ""],
    ["", "STOCK", "PURCHASES", "RETURN", "OTHERS", "STOCK", "SALES", "RETURN", "OTHERS", "STOCK", "RATE M.EXP"],
    ["HIMALAYA (HI)", "", "", "", "", "", "", "", "", "", ""],
    ["BONNISAN DROP                30ML", 78.0, 0.0, 0.0, 0.0, 78.0, 10.0, 0.0, 0.0, 68.0, "66.02 12/27"],
    ["LIV.52 SYRUP 100ML", 0.0, 2240.0, 0.0, 0.0, 2240.0, 1403.0, 0.0, 0.0, 837.0, "100.00  2/28"],
    [" Quantity", 78.0, 2240.0, 0.0, 0.0, 2318.0, 1413.0, 0.0, 0.0, 905.0, ""],
    [" Value in Rs.", 5150.0, 224000.0, 0.0, 0.0, 229150.0, 140960.0, 0.0, 0.0, 88189.0, ""],
    ["UP Govt Pharmacy Website Order! Call 9918124319", "", "", "", "", "", "", "", "", "", ""],
]


class TestMargTwoRowStockSalesAnalysis(unittest.TestCase):
    def _parse(self):
        from services.sales_statement_extractor import (
            _find_marg_erp_xls_header,
            _parse_marg_erp_xls,
        )

        info = _find_marg_erp_xls_header(_MARG_TWO_ROW)
        self.assertIsNotNone(info)
        return info, _parse_marg_erp_xls(_MARG_TWO_ROW, "x.xls", ".xls", info)

    def test_sales_column_is_sales_not_sale_return(self):
        (hdr, roles, _v), r = self._parse()
        self.assertEqual(hdr, 3)
        self.assertEqual(roles["sales_qty"], 6)
        self.assertEqual(roles["sale_return_qty"], 3)
        items = {i["product_name"]: i for i in r["line_items"]}
        self.assertEqual(items["LIV.52 SYRUP 100ML"]["sales_qty"], 1403.0)
        self.assertEqual(items["LIV.52 SYRUP 100ML"]["receipts_qty"], 2240.0)
        self.assertEqual(items["BONNISAN DROP 30ML"]["sales_qty"], 10.0)
        self.assertEqual(items["BONNISAN DROP 30ML"]["extra"]["rate"], 66.02)

    def test_quantity_and_value_footers_are_totals(self):
        _info, r = self._parse()
        names = [i["product_name"] for i in r["line_items"]]
        self.assertEqual(names, ["BONNISAN DROP 30ML", "LIV.52 SYRUP 100ML"])
        self.assertEqual(r["totals"]["sales_qty"], 1413.0)
        self.assertEqual(r["totals"]["sales_value"], 140960.0)
        self.assertEqual(r["totals"]["closing_value"], 88189.0)

    def test_single_row_header_unchanged(self):
        from services.sales_statement_extractor import _find_marg_erp_xls_header

        rows = [
            ["ITEM DESCRIPTION", "OPENING", "PURCHASE", "SALE", "CLOSING", "RATE"],
            ["LIV 52 TAB", 10, 5, 3, 12, 100.0],
        ]
        hdr, roles, _v = _find_marg_erp_xls_header(rows)
        self.assertEqual(hdr, 0)
        self.assertEqual(roles["sales_qty"], 3)

    def test_bare_receipt_issue_header_maps_issue_to_sales(self):
        # OPENING|RECEIPT|ISSUE|CLOSING. ISSUE is the sale qty column.
        # #27471 P S ENTERPRISES: ITEM DESCRIPTION|OPENING|RECEIPT|ISSUE|CLOSING.
        from services.sales_statement_extractor import (
            _find_marg_erp_xls_header,
            _parse_marg_erp_xls,
        )

        rows = [
            ["STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS COMPANY) 01-10-2026 - 31-10-2026", "", "", "", ""],
            ["ITEM DESCRIPTION", "OPENING", "RECEIPT", "ISSUE", "CLOSING"],
            ["CYSTONE TABLETS 60'S", 300.0, "-", 300.0, "-"],
            ["MENTAT TAB 60S", 300.0, "-", 100.0, 200.0],
            ["LIV.52-DS SYP 100ML", "-", -14, "-", -14],
        ]
        info = _find_marg_erp_xls_header(rows)
        self.assertIsNotNone(info)
        _hdr, roles, variant = info
        self.assertEqual(variant, "receive_issue_value")
        self.assertEqual(roles["issue_qty"], 3)
        self.assertEqual(roles["receive_qty"], 2)
        r = _parse_marg_erp_xls(rows, "HIMALAYA.xls", "xls", info)
        by = {i["product_name"]: i for i in r["line_items"]}
        self.assertEqual(by["CYSTONE TABLETS 60'S"]["sales_qty"], 300.0)
        self.assertEqual(by["MENTAT TAB 60S"]["sales_qty"], 100.0)
        self.assertEqual(by["MENTAT TAB 60S"]["closing_qty"], 200.0)
        self.assertEqual(by["LIV.52-DS SYP 100ML"]["receipts_qty"], -14.0)


class TestFooterAdAndRegister(unittest.TestCase):
    def test_website_price_ad_is_software_ad(self):
        from services.stock_native_tables import is_software_price_ad_name

        self.assertTrue(is_software_price_ad_name(
            "UP Govt Pharmacy Website Order! Get Your OWM Website @4,999 with Auto Sync "
            "+ FREE Pass Ki Dukaan App. Call 9415439263,05324012254"))
        self.assertTrue(is_software_price_ad_name(
            "Go Digital with MARG ERP | Billing, Stock, GST | Call 9837000298"))
        for sku in ("LIV 52 DS SYRUP 200ML", "SEPTILIN TAB 60'S", "HIMALAYA FACE WASH @99"):
            self.assertFalse(is_software_price_ad_name(sku), sku)

    def test_marg_xls_purchase_register_ends_grid(self):
        from services.sales_statement_extractor import (
            _find_marg_erp_xls_header,
            _parse_marg_erp_xls,
        )

        rows = [
            ["MANISH MEDICAL AGENCIES", "", "", "", "", "", "", "", ""],
            ["PRODUCT DESCRIPTION", "OPENING STOCK", "OPENING VALUE", "RECEIVE QUANTITY",
             "RECEIVE VALUE", "ISSUE QUANTITY", "ISSUE VALUE", "CLOSING STOCK", "CLOSING VALUE"],
            ["LIV 52 TAB", 10.0, 1000.0, 5.0, 500.0, 3.0, 300.0, 12.0, 1200.0],
            ["TOTAL", 10.0, 1000.0, 5.0, 500.0, 3.0, 300.0, 12.0, 1200.0],
            ["PURCHASE DETAIL", "", "", "", "", "", "", "", ""],
            ["SUPPLIER NAME", "INVOICE NO.", "DATE", "RECEIVE", "", "", "", "", ""],
            ["HIMALAYA WELLNESS COM LUCKNOW", "5166123946", "15-10-2026", "15-10-2026", 44908.0, "", "", "", ""],
            ["TOTAL", "", "", "", 44908.0, "", "", "", ""],
        ]
        info = _find_marg_erp_xls_header(rows)
        r = _parse_marg_erp_xls(rows, "x.xls", ".xls", info)
        self.assertEqual([i["product_name"] for i in r["line_items"]], ["LIV 52 TAB"])
        self.assertEqual(r["totals"]["sales_value"], 300.0)


_SSA_MEXP_TEXT = """M/S DEV DRUG AGENCY
STOCK & SALES ANALYSIS  (HIMALAYA HERBAL(OTX)) 01/10/2026 - 31/10/2026
ITEM DESCRIPTION        OPENING        RECEIPT        ISSUE        CLOSING       DUMP
                     QTY.  VALUE    QTY.  VALUE    QTY.  VALUE    QTY.  VALUE  QTY. M.EXP
ASHVAGANDHA TAB   60S   45  7942.95   60  10590.60   80  14120.80   25  4412.75   - 12/19
BRAHMI TAB       60*S   40  7060.40    -      0.00    4    706.04   36  6354.36  36  4/21
TOTAL                   85 15003.35   60  10590.60   84  14826.84   61 10767.11   0
"""


class _FakePage:
    def get_text(self, kind="text"):
        return _SSA_MEXP_TEXT


class TestSsaMexpTextOverBuckets(unittest.TestCase):
    def test_text_parser_wins_when_buckets_drop_rows(self):
        from services.sales_statement_extractor import (
            _ssa_mexp_prefer_text_when_buckets_miss,
            empty_line_item,
            empty_result,
        )

        bucket = empty_result("x.pdf", "pdf")
        one = empty_line_item()
        one.update(product_name="BRAHMI TAB", sales_qty=4.0)
        bucket["line_items"] = [one]
        bucket["totals"]["extra"]["sales_qty"] = 84.0
        out = _ssa_mexp_prefer_text_when_buckets_miss([_FakePage()], "x.pdf", bucket)
        self.assertEqual(len(out["line_items"]), 2)
        self.assertEqual(sum(i["sales_qty"] for i in out["line_items"]), 84.0)
        self.assertEqual(out["totals"]["extra"]["ssa_mexp_route"], "text_over_buckets")

    def test_bucket_result_kept_when_it_reconciles(self):
        from services.sales_statement_extractor import (
            _ssa_mexp_prefer_text_when_buckets_miss,
            empty_line_item,
            empty_result,
        )

        bucket = empty_result("x.pdf", "pdf")
        a, b = empty_line_item(), empty_line_item()
        a.update(product_name="A", sales_qty=80.0)
        b.update(product_name="B", sales_qty=4.0)
        bucket["line_items"] = [a, b]
        bucket["totals"]["extra"]["sales_qty"] = 84.0
        out = _ssa_mexp_prefer_text_when_buckets_miss([_FakePage()], "x.pdf", bucket)
        self.assertIs(out, bucket)


class TestMargAnalysisNumericPack(unittest.TestCase):
    def test_bare_number_pack_is_not_opening(self):
        from services.sales_statement_extractor import _marg_analysis_split_name_qty

        line = ("SPEMAN TABLETS 60              60                 63        0        0"
                "        0       63       44        0        0       19  167.09")
        name, qty = _marg_analysis_split_name_qty(line)
        self.assertTrue(name.endswith("60"))
        self.assertEqual(qty[:9], ["63", "0", "0", "0", "63", "44", "0", "0", "19"])

    def test_numeric_first_cell_kept_when_identity_holds(self):
        from services.sales_statement_extractor import _marg_analysis_split_name_qty

        line = ("LIV 52 TAB                     100        0        0        0"
                "      100       60        0        0       40       20")
        name, qty = _marg_analysis_split_name_qty(line)
        self.assertEqual(name, "LIV 52 TAB")
        self.assertEqual(qty[0], "100")


_SALE_CLOSING_SEP = """                         MANISH PHARMACEUTICALS AGENCIES
           STOCK & SALES ANALYSIS  (HIMALAYA) 01-10-2026 - 31-10-2026
--------------------------------------------------------------------------------
                                                  <===SALE===>   <==CLOSING==>
ITEM DESCRIPTION                                  QTY.   VALUE    QTY.   VALUE   SEP N/EXP
--------------------------------------------------------------------------------
AACTARIL SOAP                  75GM.                 0       0       0       0     0     0
ABANA TAB.                     60'S                  0       0      22    3311     0     0
BONNISAN DROPS                 30ML.                 3     198     117    7725     5     0
Continued ..2
  Total                                              3     198     139   11036
"""


class TestSaleClosingOnlyTrailingColumns(unittest.TestCase):
    def test_sep_nexp_columns_are_not_closing(self):
        from services.sales_statement_extractor import _parse_sale_closing_only_text_pdf

        r = _parse_sale_closing_only_text_pdf(_SALE_CLOSING_SEP, "x.pdf")
        items = {i["product_name"]: i for i in r["line_items"]}
        self.assertEqual(
            set(items),
            {"AACTARIL SOAP 75GM.", "ABANA TAB.", "BONNISAN DROPS 30ML."},
        )
        self.assertEqual(items["ABANA TAB."]["packing"], "60'S")
        self.assertEqual(items["ABANA TAB."]["closing_qty"], 22.0)
        self.assertEqual(items["ABANA TAB."]["closing_value"], 3311.0)
        self.assertEqual(items["BONNISAN DROPS 30ML."]["sales_qty"], 3.0)
        self.assertEqual(items["BONNISAN DROPS 30ML."]["closing_qty"], 117.0)
        self.assertIsNone(items["ABANA TAB."]["opening_qty"])
        self.assertEqual(r["totals"]["sales_value"], 198.0)

    def test_plain_sale_closing_without_trailing(self):
        from services.sales_statement_extractor import _parse_sale_closing_only_text_pdf

        text = _SALE_CLOSING_SEP.replace("   SEP N/EXP", "").replace("     0     0\n", "\n")
        text = text.replace("     5     0\n", "\n")
        r = _parse_sale_closing_only_text_pdf(text, "x.pdf")
        items = {i["product_name"].rsplit(" ", 1)[0]: i for i in r["line_items"]}
        self.assertEqual(items["BONNISAN DROPS"]["closing_qty"], 117.0)
        self.assertEqual(items["ABANA TAB."]["closing_value"], 3311.0)


_PIPE_SSA = """                                JAI DISTRIBUTORS
   STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS COMPANY) 01-10-2026 - 31-10-2026
--------------------------------------------------------------------------------
ITEM DISCRIPTION           | PACK |OPENING|RECEIPT| ISSUE  |CLOSING|
--------------------------------------------------------------------------------
HIMALAYA WELLNESS COMPANY
|ABANA TAB 1X100                   |1X100 |   40.00 |    0.00  |  32.00 |4945.7 |    8.00 |  1248.24 |
|ASHVAGANDHA TAB 1X60              |1X60  |   64.00 |  120.00  |  57.00 |9229.0 |  130.00 | 19097.38 |
|SPEMAN TAB 1X60                   |1X60  |    2.00 |    0.00  |   0.00 |  0.00 |    2.00 |   316.58 |
                GROSS TOTAL :           |1162350.1 |162845.15|3368.960 |503004 |  6316.00| 847785.15|
"""


class TestPipeStockSalesAnalysis(unittest.TestCase):
    def test_closing_value_is_not_sales_qty(self):
        from services.sales_statement_extractor import _parse_pipe_stock_sales_analysis_text

        r = _parse_pipe_stock_sales_analysis_text(_PIPE_SSA, "x.pdf")
        items = {i["product_name"]: i for i in r["line_items"]}
        self.assertEqual(len(items), 3)
        sp = items["SPEMAN TAB 1X60"]
        self.assertEqual((sp["sales_qty"], sp["closing_qty"], sp["closing_value"]), (0.0, 2.0, 316.58))
        ash = items["ASHVAGANDHA TAB 1X60"]
        self.assertEqual((ash["receipts_qty"], ash["sales_qty"], ash["sales_value"]), (120.0, 57.0, 9229.0))
        self.assertNotIn("GROSS", " ".join(items))


class TestStockStatementProductWise(unittest.TestCase):
    """Blank zero cells placed by right edge; wrapped names keep their cells."""

    def _doc(self):
        import fitz
        doc = fitz.open()
        pg = doc.new_page(width=600, height=400)
        put = lambda x, y, t: pg.insert_text((x, y), t, fontsize=8)
        right = lambda xr, y, t: put(xr - fitz.get_text_length(t, fontsize=8), y, t)
        put(200, 30, "STOCK STATEMENT PRODUCT WISE")
        for x, t in ((30, "PRODUCT"), (200, "OPENING"), (260, "QTY"), (320, "QTY"), (380, "CLOSING"), (460, "VALUE")):
            put(x, 60, t)
        # name, y, {right_edge: number}
        put(30, 80, "ALPHA TAB")
        right(255, 80, "10.00"); right(315, 80, "5.00"); right(375, 80, "3.00")
        right(455, 80, "12.00"); right(540, 80, "120.00")
        put(30, 95, "BETA SYP")  # only closing printed, opening/in/out blank
        right(455, 95, "4.00"); right(540, 95, "80.00")
        put(30, 110, "GAMMA SYP (GINGER LEMON")  # wrapped: numbers between lines
        right(255, 115, "-15.00"); right(455, 115, "-15.00"); right(540, 115, "-1436.10")
        put(30, 120, "FLAV)")
        return doc

    def test_cells_and_wrap(self):
        from services.sales_statement_extractor import _parse_stock_statement_product_wise_doc
        res = _parse_stock_statement_product_wise_doc(self._doc(), "x.pdf")
        items = {i["product_name"]: i for i in res["line_items"]}
        a = items["ALPHA TAB"]
        self.assertEqual((a["opening_qty"], a["receipts_qty"], a["sales_qty"], a["closing_qty"], a["closing_value"]),
                         (10.0, 5.0, 3.0, 12.0, 120.0))
        self.assertIsNone(a["sales_value"])
        b = items["BETA SYP"]
        self.assertEqual((b["opening_qty"], b["sales_qty"], b["closing_qty"]), (0.0, 0.0, 4.0))
        g = items["GAMMA SYP (GINGER LEMON FLAV)"]
        self.assertEqual((g["opening_qty"], g["closing_qty"], g["closing_value"]), (-15.0, -15.0, -1436.1))
        self.assertEqual(len(items), 3)


class TestSsaOriGluedLastColumn(unittest.TestCase):
    """Closing value glued to DUMP qty ("33889.63239.00") must split, not drop the row."""

    TEXT = "\n".join([
        "VAISHNO PHARMA",
        "STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS COMPANY ZANDRA) 01/10/2026 - 31/10/2026",
        "ITEM DESCRIPTION                                     OPENING              RECEIPT              ISSUE              CLOSING       DUMP",
        "                                                 QTY.       VALUE     QTY.       VALUE    QTY.       VALUE    QTY.       VALUE  QTY.",
        "HIMALAYA WELLNESS COMPANY ZANDRA",
        "BONNISAN DROP                 30 ML             90.00     5942.20        -        0.00   40.00     2540.47   50.00     3301.22     -",
        "EVECARE 200ML SRP             200ML            357.00    50621.74        -        0.00  118.00    16435.56  239.00    33889.63239.00",
        "  TOTAL                                          447    56563.94        0        0.00     158    18976.03     289    37190.85     0",
    ])

    def test_glued_row_kept(self):
        from services.sales_statement_extractor import _parse_ssa_opening_receipt_issue_value
        res = _parse_ssa_opening_receipt_issue_value(self.TEXT, "x.pdf")
        self.assertIsNotNone(res)
        items = {i["product_name"]: i for i in res["line_items"]}
        ev = next(v for k, v in items.items() if k.startswith("EVECARE"))
        self.assertEqual((ev["opening_qty"], ev["sales_qty"], ev["closing_qty"], ev["closing_value"]),
                         (357.0, 118.0, 239.0, 33889.63))
        self.assertEqual(len(items), 2)


class TestSaleableWordPackAndBlankBal(unittest.TestCase):
    """Packing BOTT/1PEC must not shift pairs; blank Bal Amt with Bal 0 is 0, not negative."""

    def test_pairs(self):
        from services.sales_statement_extractor import _saleable_pair_item
        fields = ["opening_qty", "opening_value", "receipts_qty", "receipts_value",
                  "sales_qty", "sales_value", "closing_qty", "closing_value"]
        b = "——"
        row = "DIABECON DS |BOTT |26.00|1051.10|%s|%s|%s|%s|26.00|4900.89" % (b, b, b, b)
        it = _saleable_pair_item(row, fields)
        self.assertEqual((it["opening_qty"], it["sales_qty"], it["closing_qty"], it["closing_value"]),
                         (26.0, 0.0, 26.0, 4900.89))
        row = "LIV-52-TAB |100TAB |165.00|%s|%s|%s|165.00|24032.66|%s|%s" % (b, b, b, b, b)
        it = _saleable_pair_item(row, fields)
        self.assertEqual((it["opening_qty"], it["sales_qty"], it["sales_value"], it["closing_qty"]),
                         (165.0, 165.0, 24032.66, 0.0))
        self.assertEqual(it["closing_value"], 0.0)


class TestPharmAssistSalesFooterNotARow(unittest.TestCase):
    """'Sales : 468958.62 Sales (Sep): 444677.91' footer must not become a product row."""

    def test_footer_labels(self):
        from services.stock_native_resolver import _PDF_WORDS_FOOTER_LABEL_RE as rx
        for blob in ("Sales : 468958.62 Sales (Sep): 444677.91 Sales (Aug): 489473.96",
                     "Sales (Sep): 444677.91", "For Manufacturer", "Printed Using PharmAssist From C-Square.",
                     "Printed By:HIMANSHU Page 1 of 2", "Order Val : 0.00", "Report Date : 03-Nov-26"):
            self.assertTrue(rx.match(blob), blob)
        for blob in ("SALES PROMO KIT 1PC 5 3", "BONNISAN DROP 30ML 46 13 33 2464 971", "SEPTILIN TAB 60 10 50"):
            self.assertFalse(rx.match(blob), blob)


class TestSaleClosingUnlabelledTrailingColumn(unittest.TestCase):
    """Unlabelled number printed right of CLOSING VALUE is not a SALE/CLOSING cell."""

    TEXT = "\n".join([
        "                            NEW OM SAI MEDICAL STORE",
        "         STOCK & SALES ANALYSIS  (HIMALAYA ZEL) 01-10-2026 - 31-10-2026",
        "--------------------------------------------------------------------------------",
        "                                            <===SALE===>   <==CLOSING==>",
        "ITEM DESCRIPTION                            QTY.   VALUE    QTY.   VALUE",
        "--------------------------------------------------------------------------------",
        "HIMALAYA ZEL",
        "AACTARIL SOAP                   75GM           0       0      25    1748     0",
        "CONFIDO TAB                     1X30TAB        0       0      78   11522     2",
        "GALACTOSURE GRANULES 200GM      200GM          2     571      10    2661     0",
        "LIV 52 SYP 200ML                200ML         95   15630      53    8125    90",
        "  Total                                       97   16201     166   24056    92",
    ])

    def test_first_four_numbers(self):
        from services.sales_statement_extractor import _parse_sale_closing_only_text_pdf
        res = _parse_sale_closing_only_text_pdf(self.TEXT, "x.pdf")
        items = {i["product_name"].split()[0]: i for i in res["line_items"]}
        liv = items["LIV"]
        self.assertEqual((liv["sales_qty"], liv["sales_value"], liv["closing_qty"], liv["closing_value"]),
                         (95.0, 15630.0, 53.0, 8125.0))
        self.assertEqual(sum(i["sales_qty"] for i in res["line_items"]), 97.0)


class TestPipeQntyAmtCompanyStatement(unittest.TestCase):
    """PRODUCT|UNIT|OP_QNTY|OP-AMT|PUR-QNTY|PUR-AMT|SALE-QNT|SALE-AMT|BAL-QNTY|BAL-AMT by header label."""

    TEXT = "\n".join([
        "                                                 SAGAR PHARMA",
        "                                           COMPANY STOCK STATEMENT",
        "                                         FROM 01/10/2026 TO 31/10/2026",
        "Company : HIMLAYA WELLNESS COMPANY",
        "PRODUCT             |UNIT  | OP_QNTY|    OP-AMT|PUR-QNTY|   PUR-AMT|SALE-QNT|  SALE-AMT|BAL-QNTY|    BAL-AMT",
        "ASHVAGANDHA TABS.   |1*60  |       1|     171.4|       0|       0.0|       0|       0.0|       1|     171.4",
        "GASEX SYRUP ELAICHI |200ML |       0|       0.0|       0|       0.0|       0|       0.0|       0|       0.0",
        "KOFLET LOZENGES     |JAR.  |       6|    1600.2|       0|       0.0|       3|     800.1|       3|     800.1",
        "KOFLET SYRUP 100ML  |100ML |      45|    3360.3|       0|       0.0|       6|     448.0|      39|    2912.3",
        "HIMLAYA WELLNESS COM|TOTAL |        |    5131.9|        |       0.0|        |    1248.1|        |    3883.8",
    ])

    def test_header_mapped(self):
        from services.sales_statement_extractor import _parse_pipe_qnty_amt_statement_text
        res = _parse_pipe_qnty_amt_statement_text(self.TEXT, "x.pdf")
        items = {i["product_name"]: i for i in res["line_items"]}
        self.assertEqual(len(items), 4)  # company TOTAL row skipped
        a = items["ASHVAGANDHA TABS."]
        self.assertEqual(a["packing"], "1*60")
        self.assertEqual((a["opening_qty"], a["receipts_qty"], a["sales_qty"], a["closing_qty"]), (1.0, 0.0, 0.0, 1.0))
        k = items["KOFLET SYRUP 100ML"]
        self.assertEqual((k["opening_qty"], k["sales_qty"], k["sales_value"], k["closing_qty"], k["closing_value"]),
                         (45.0, 6.0, 448.0, 39.0, 2912.3))
        self.assertEqual(res["period_from"], "2026-10-01")
        self.assertEqual(round(sum(i["sales_value"] for i in res["line_items"]), 1), 1248.1)


class TestPksCompanyStockStatement(unittest.TestCase):
    """PKS Data "Stock Statement for Company" (LAXMI AGENCY, ZENITH)."""

    LINES = [
        "LAXMI AGENCY",
        "Stock Statement for Company: ZENITH",
        "( From 01/10/26 to 31/10/26 )",
        "page: 1 of 1",
        "Product Name unit Opening Purchase Sale Total Sale Purchase Closing Purchase Stock",
        "Stock Quantity Return Receipt Quantity Return Stock Cost Value",
        "ARJUNA TAB 1PH 22 -- -- 22 6 -- 16.00 215.45 3447.20",
        "BONNISAN SYP 100ML 1PH -3 5 -- 2 5 -- -3.00 64.45 0.00",
        "CYSTONE FORTE TAB 1X30 17 -- -- 17 22 -- -5.00 104.87 0.00",
        "LIV.52 DS SYP 100ML 1PH -- 70 -- 70 3 -- 67.00 154.77 10369.59",
        "Total Amount : 0 0 0 0 2251 0 Stock Value:Rs. 13816.79",
        "Total Quantity : 36.00 75.00 0.00 111.00 36.00 0.00 Stock Qt.: 75.00",
    ]

    def _doc(self):
        import fitz

        doc = fitz.open()
        page = doc.new_page(width=900, height=600)
        for n, ln in enumerate(self.LINES):
            page.insert_text((20, 30 + n * 14), ln, fontsize=8)
        return doc

    def test_rows_and_totals(self):
        from services.sales_statement_extractor import _parse_pks_company_stock_statement

        res = _parse_pks_company_stock_statement(self._doc(), "laxmi.pdf")
        items = {i["product_name"]: i for i in res["line_items"]}
        self.assertEqual(len(items), 4)
        a = items["ARJUNA TAB"]
        self.assertEqual(a["packing"], "1PH")
        self.assertEqual((a["opening_qty"], a["receipts_qty"], a["sales_qty"], a["closing_qty"]), (22.0, 0.0, 6.0, 16.0))
        self.assertEqual(a["sales_value"], round(6 * 215.45, 2))
        self.assertEqual(a["closing_value"], 3447.2)
        c = items["CYSTONE FORTE TAB"]
        self.assertEqual((c["packing"], c["sales_qty"], c["closing_qty"]), ("1X30", 22.0, -5.0))
        self.assertEqual(res["totals"]["sales_qty"], 36.0)
        self.assertEqual(res["totals"]["closing_value"], 13816.79)
        self.assertEqual(res["totals"]["extra"]["printed_totals"]["sales_qty"], 36.0)
        self.assertEqual(res["stockist_name"], "LAXMI AGENCY")
        self.assertEqual((res["period_from"], res["period_to"]), ("2026-10-01", "2026-10-31"))
        self.assertEqual(res["company_name"], "ZENITH")

    def test_merged_multi_company_skipped(self):
        import fitz
        from services.sales_statement_extractor import _parse_pks_company_stock_statement

        doc = self._doc()
        page = doc.new_page(width=900, height=600)
        for n, ln in enumerate(l.replace("ZENITH", "ZANDRA") for l in self.LINES):
            page.insert_text((20, 30 + n * 14), ln, fontsize=8)
        self.assertIsNone(_parse_pks_company_stock_statement(doc, "merged.pdf"))

    def test_other_layout_ignored(self):
        import fitz
        from services.sales_statement_extractor import _parse_pks_company_stock_statement

        doc = fitz.open()
        doc.new_page().insert_text((20, 30), "Stock Statement for Company: ZENITH", fontsize=8)
        self.assertIsNone(_parse_pks_company_stock_statement(doc, "x.pdf"))


class TestPksCompanyStockShortVariant(unittest.TestCase):
    """PKS 5-column print: money only on the 'Total Amount' footer (#29583)."""

    LINES = [
        "PRADEEP PHARMA AGENCIES",
        "Stock Statement for Company: himalaya",
        "( From 01/10/26 to 31/10/26 )",
        "Opening Purchase Total Sale Closing",
        "Product Name unit Stock Qty. Rect. Qty. Qty.",
        "BONNISAN SYR 100ML -- 56 56 -- 56",
        "CLARINA ANTI ACNE CREAM 30GM 20 -- 20 5 15",
        "LIV52 SYR 100ML -4 1050 1046 120 926",
        "TOTAL TONIC 60S 10 -- 10 2 8",
        "Total Amount : 843550 207255 1050805 202501 856696.01",
        "Total Quantity : 26 1106 1132 127 1005",
    ]

    def test_rows_and_footer_money(self):
        import fitz
        from services.sales_statement_extractor import _parse_pks_company_stock_statement

        doc = fitz.open()
        page = doc.new_page(width=700, height=500)
        for n, ln in enumerate(self.LINES):
            page.insert_text((20, 30 + n * 14), ln, fontsize=8)
        res = _parse_pks_company_stock_statement(doc, "pradeep.pdf")
        items = {i["product_name"]: i for i in res["line_items"]}
        self.assertEqual(len(items), 4)
        liv = items["LIV52 SYR"]
        self.assertEqual((liv["packing"], liv["opening_qty"], liv["receipts_qty"], liv["sales_qty"], liv["closing_qty"]),
                         ("100ML", -4.0, 1050.0, 120.0, 926.0))
        self.assertIsNone(liv["sales_value"])
        self.assertIn("TOTAL TONIC", items)
        self.assertEqual(res["totals"]["sales_qty"], 127.0)
        self.assertEqual(res["totals"]["sales_value"], 202501.0)
        self.assertEqual(res["totals"]["closing_value"], 856696.01)


class TestMoneyFooterReadAsQty(unittest.TestCase):
    """Marg qty-only SSA: bare TOTAL row is rupees (PANDIT BROTHERS #33942)."""

    def test_rupee_footer_moves_to_values(self):
        from services.stock_native_resolver import _remap_money_footer_read_as_qty

        items = [
            {"opening_qty": 3000, "receipts_qty": 1300, "sales_qty": 1200, "closing_qty": 3100},
            {"opening_qty": 2864, "receipts_qty": 1321, "sales_qty": 1251, "closing_qty": 2934},
        ]
        footer = {"opening_qty": 779687.0, "receipts_qty": 352368.0, "sales_qty": 346361.0, "closing_qty": 793474.0}
        out = _remap_money_footer_read_as_qty(footer, items)
        self.assertEqual(out["sales_value"], 346361.0)
        self.assertEqual(out["closing_value"], 793474.0)
        self.assertNotIn("sales_qty", out)

    def test_real_qty_footer_kept(self):
        from services.stock_native_resolver import _remap_money_footer_read_as_qty

        items = [{"opening_qty": 600, "receipts_qty": 200, "sales_qty": 300, "closing_qty": 500}] * 3
        footer = {"opening_qty": 1800.0, "receipts_qty": 600.0, "sales_qty": 900.0, "closing_qty": 1500.0}
        self.assertIs(_remap_money_footer_read_as_qty(footer, items), footer)


class TestStockStatementWithAmount(unittest.TestCase):
    """STOCK STATEMENT WITH AMOUNT (PHARMA AGENCIES, BASTI): amounts not qty."""

    LINES = [
        "PHARMA AGENCIES",
        "STOCK STATEMENT WITH AMOUNT FROM 01-10-2026 TO 31-10-2026",
        "SRNO PRODUCT NAME UNIT COMPANY GST <--OPENING--> <--PURCHASE--> <--SALES--> <--CLOSING-->",
        "Qunatity AMOUNT Qunatity AMOUNT Qunatity AMOUNT Qunatity NET AVR RATE AMOUNT",
        "PRODUCT OF : HIM3 HIMALAYA WELLNESS ZEAL",
        "40 ABANA TAB. 60TAB. HIMALAYA 0 87.00 12895.89 0.00 0.00 11.00 1760.02 76.00 148.23 11265.37",
        "WELLNESS ZEAL",
        "48 HERBOLAX CAP. 10CAP. HIMALAYA 0 75.00 4105.26 100.00 5659.82 98.00 6015.74 77.00 55.80 4296.64",
        "WELLNESS ZEAL",
        "66 TENTEX FORTE TAB. 10' HIMALAYA 0 36.00 3276.01 0.00 0.00 17.00 1732.41 19.00 91.00 1729.01",
        "WELLNESS ZEAL",
        "HIMALAYA WELLNESS ZEAL TOTAL 20277.16 5659.82 9508.17 17291.02",
        "REPORT TOTAL 20277.16 5659.82 9508.17 17291.02",
    ]

    def test_qty_and_amount_columns(self):
        import fitz
        from services.sales_statement_extractor import _parse_stock_statement_with_amount

        doc = fitz.open()
        page = doc.new_page(width=842, height=595)
        for n, ln in enumerate(self.LINES):
            page.insert_text((10, 30 + n * 14), ln, fontsize=7)
        res = _parse_stock_statement_with_amount(doc, "stock.pdf")
        items = {i["product_name"]: i for i in res["line_items"]}
        self.assertEqual(len(items), 3)
        h = items["HERBOLAX CAP."]
        self.assertEqual(h["packing"], "10CAP.")
        self.assertEqual((h["opening_qty"], h["receipts_qty"], h["sales_qty"], h["closing_qty"]), (75.0, 100.0, 98.0, 77.0))
        self.assertEqual((h["sales_value"], h["closing_value"]), (6015.74, 4296.64))
        self.assertEqual(h["extra"]["company_group"], "HIMALAYA WELLNESS ZEAL")
        self.assertEqual(res["totals"]["sales_qty"], 126.0)
        self.assertEqual(res["totals"]["sales_value"], 9508.17)
        self.assertEqual(res["period_from"], "2026-10-01")
        self.assertEqual(res["stockist_name"], "PHARMA AGENCIES")


class TestOricPhotoBigSkuAndMoneyAsQty(unittest.TestCase):
    """#28155 ARYA: a big SKU row is not a TOTAL; OCR money-as-qty never wins."""

    @staticmethod
    def _row(name, oq, ov, rq, sq, sv, cq, cv):
        return {"product_name": name, "opening_qty": oq, "receipts_qty": rq, "sales_qty": sq,
                "sales_value": sv, "closing_qty": cq, "closing_value": cv,
                "extra": {"opening_value": ov, "receipts_value": 0.0}}

    def test_big_sku_row_kept(self):
        from services.sales_statement_extractor import _main_stock_peel_oric_total_contamination

        rows = [self._row("PILEX TAB 1X100", 690, 114177.75, 0, 74, 12245.15, 616, 101932.6)]
        rows += [self._row(f"SKU {i}", 300, 30000.0, 0, 20, 2000.0, 280, 28000.0) for i in range(14)]
        res = {"line_items": rows, "totals": {"extra": {}}}
        _main_stock_peel_oric_total_contamination(res)
        names = [i["product_name"] for i in res["line_items"]]
        self.assertIn("PILEX TAB 1X100", names)

    def test_statement_scale_total_row_still_peeled(self):
        from services.sales_statement_extractor import _main_stock_peel_oric_total_contamination

        rows = [self._row(f"SKU {i}", 100, 10000.0, 0, 10, 1000.0, 90, 9000.0) for i in range(5)]
        rows.append(self._row("ZZ SUMMARY", 500, 50000.0, 0, 50, 5000.0, 450, 45000.0))
        res = {"line_items": rows, "totals": {"extra": {}}}
        _main_stock_peel_oric_total_contamination(res)
        names = [i["product_name"] for i in res["line_items"]]
        self.assertNotIn("ZZ SUMMARY", names)

    def test_ocr_money_as_qty_not_merged(self):
        from services.sales_statement_extractor import _main_stock_merge_balanced_ocr_rows

        vision = {"line_items": [self._row("SEPTILIN SYRP 200ML", 56, 8509.76, 0, 0, 0.0, 56, 8509.76)]}
        ocr = {"line_items": [self._row("SEPTILIN SYRP 200ML", 8509, 76.0, 0, 8453, 0.0, 56, 8509.0)]}
        _main_stock_merge_balanced_ocr_rows(vision, ocr)
        v = vision["line_items"][0]
        self.assertEqual((v["opening_qty"], v["sales_qty"], v["closing_qty"]), (56, 0, 56))


if __name__ == "__main__":
    unittest.main()


class TestOricBandPrefixTwins(unittest.TestCase):
    def test_short_name_twin_dropped(self):
        from services.sales_statement_extractor import _ssa_oric_drop_band_prefix_twins
        rows = [
            {"product_name": "LIV 52 DS 200ML SYP.", "opening_qty": 272, "receipts_qty": 140, "sales_qty": 73, "closing_qty": 339},
            {"product_name": "LIV 52 DS", "opening_qty": 272, "receipts_qty": 140, "sales_qty": 73, "closing_qty": 339},
            {"product_name": "LUKOL SYP", "opening_qty": 5, "receipts_qty": 0, "sales_qty": 5, "closing_qty": 0},
            {"product_name": "LUKOL SYP 200ML", "opening_qty": 5, "receipts_qty": 0, "sales_qty": 5, "closing_qty": 0},
            {"product_name": "LIV 52 TAB", "opening_qty": 10, "receipts_qty": 0, "sales_qty": 2, "closing_qty": 8},
        ]
        out = _ssa_oric_drop_band_prefix_twins(rows)
        names = [r["product_name"] for r in out]
        self.assertEqual(names, ["LIV 52 DS 200ML SYP.", "LUKOL SYP 200ML", "LIV 52 TAB"])

    def test_different_qtys_kept(self):
        from services.sales_statement_extractor import _ssa_oric_drop_band_prefix_twins
        rows = [
            {"product_name": "LIV 52 DS", "opening_qty": 1, "receipts_qty": 0, "sales_qty": 1, "closing_qty": 0},
            {"product_name": "LIV 52 DS SYP", "opening_qty": 0, "receipts_qty": 910, "sales_qty": 186, "closing_qty": 724},
        ]
        self.assertEqual(len(_ssa_oric_drop_band_prefix_twins(rows)), 2)


class TestZandraOrderFormRealThousand(unittest.TestCase):
    def test_real_1000_kept_next_to_other_qtys(self):
        from services.sales_statement_extractor import _zandra_order_side_items
        rows = [
            {"product_name": "Liv.52 drops", "packing": "60 ml", "qty": 200},
            {"product_name": "Liv.52 DS syrup", "packing": "100 ml", "qty": 1000},
            {"product_name": "Liv.52 DS syrup", "packing": "200 ml", "qty": 350},
        ]
        out = _zandra_order_side_items(rows)
        self.assertEqual([i["sales_qty"] for i in out], [200, 1000, 350])

    def test_outlier_extra_zero_still_trimmed(self):
        from services.sales_statement_extractor import _zandra_order_side_items
        rows = [
            {"product_name": "Bresol syrup", "packing": "200 ml", "qty": 20},
            {"product_name": "Cystone syrup", "packing": "200 ml", "qty": 1500},
            {"product_name": "Lukol syrup", "packing": "200 ml", "qty": 30},
        ]
        out = _zandra_order_side_items(rows)
        self.assertEqual(out[1]["sales_qty"], 150)


class TestProductWiseQtyFreeSaleAmount(unittest.TestCase):
    """#28482: Receipt/Issues have Qty+Free sub-columns; Sale amount on right."""

    def _doc(self):
        import pymupdf
        doc = pymupdf.open()
        for rows, footer in (
            ([("ARJUNA TAB", "60'S", "54", "", "", "26", "1", "27", "6,349.24"),
              ("BONNISAN DROP", "30ML", "97", "100", "", "176", "8", "13", "12,939.54")], False),
            ([("SEPTILIN SYP", "200ML", "15", "196", "", "156", "6", "49", "26,100.40")], True),
        ):
            p = doc.new_page(width=600, height=800)
            p.insert_text((0, 20), "MODI PHARMACEUTICALS, BALANGIR", fontsize=8)
            p.insert_text((0, 32), "Product wise stock statement from 01/10/2026 to 31/10/2026", fontsize=8)
            p.insert_text((186, 45), "Receipt", fontsize=7)
            p.insert_text((258, 45), "Issues", fontsize=7)
            hdr = [(0, "Product"), (27, "Name"), (113, "Packing"), (146, "Opening"), (186, "Qty"),
                   (205, "Free"), (246, "Qty"), (264, "Free"), (303, "Issue"), (327, "Closing"),
                   (358, "Sh.Exp"), (388, "Liqudation"), (472, "Sale"), (488, "amount")]
            for x, t in hdr:
                p.insert_text((x, 57), t, fontsize=7)
            y = 72
            # right edges: open 176, rq 198, rf 220, iq 258, if 280, close 358, amt 511
            for name, pack, op, rq, rf, iq, iff, cl, amt in rows:
                p.insert_text((0, y), name, fontsize=7)
                p.insert_text((113, y), pack, fontsize=7)
                for val, right in ((op, 176), (rq, 198), (rf, 220), (iq, 258), (iff, 280), (cl, 358), (amt, 511)):
                    if val:
                        w = pymupdf.get_text_length(val, fontsize=7)
                        p.insert_text((right - w, y), val, fontsize=7)
                p.insert_text((398, y), "5", fontsize=7)
                p.insert_text((407, y), "Days", fontsize=7)
                y += 14
            if footer:
                p.insert_text((0, 170), "Total sales in this period : 45,389.18", fontsize=7)
                p.insert_text((0, 183), "Total closing stock (Sales value) : 6,49,409.00", fontsize=7)
        return doc

    def test_issue_qty_and_sale_amount(self):
        from services.sales_statement_extractor import _parse_product_wise_qty_only_stock_statement
        r = _parse_product_wise_qty_only_stock_statement(self._doc(), "x.pdf")
        self.assertIsNotNone(r)
        it = r["line_items"]
        self.assertEqual([i["product_name"] for i in it], ["ARJUNA TAB", "BONNISAN DROP", "SEPTILIN SYP"])
        self.assertEqual([i["sales_qty"] for i in it], [26, 176, 156])
        self.assertEqual([i["closing_qty"] for i in it], [27, 13, 49])
        self.assertEqual(it[0]["extra"]["sales_free"], 1)
        self.assertAlmostEqual(r["totals"]["sales_value"], 45389.18, places=2)


class TestCompanySummaryNoCodeColumn(unittest.TestCase):
    """#26956: Company [Summary] PDF without NO/code column."""

    def test_rows_parsed_without_code(self):
        import pymupdf
        from services.sales_statement_extractor import _parse_saha_in_out_stock_doc
        doc = pymupdf.open()
        p = doc.new_page(width=600, height=800)
        lines = [
            "NATIONAL MEDICAL AGENCY",
            "Sales & Stock Statement Company [Summary] From : 01/10/26 To 31/10/26",
            "PRODUCT / COMPANY   OP QTY  OP AMT  IN QTY  IN AMT  OUT QTY  OUT AMT  CL QTY  CL AMT",
            "HIMALAYA OTX [534]",
            "ASHVAGANDHA TAB 84.0 14826.84 0.0 0.00 5.0 990.50 79.0 13944.29",
            "GASEX SYP 200 ML 33.0 3343.23 420.0 42550.20 453.0 49370.64 0.0 0.00",
            "GALACTOSURE GRANULES 20 24.0 6387.12 0.0 0.00 0.0 0.00 24.0 6387.12",
            "BRAHMI SYP 28.0 2946.44 0.0 0.00 22.0 2598.20 6.0 631.38",
            "GOKSHURA CAP 38.0 6449.36 0.0 0.00 1.0 209.52 37.0 6279.64",
            "NEEM TAB 44.0 7766.44 0.0 0.00 3.0 594.30 41.0 7236.91",
            "GRAND TOTAL : 6 41719.43 42550.20 53763.16 34479.34",
        ]
        for n, ln in enumerate(lines):
            p.insert_text((20, 30 + n * 14), ln, fontsize=7)
        r = _parse_saha_in_out_stock_doc(doc, "x.pdf")
        self.assertIsNotNone(r)
        it = r["line_items"]
        self.assertEqual(len(it), 6)
        self.assertEqual(it[1]["product_name"], "GASEX SYP 200 ML")
        self.assertEqual(it[1]["sales_qty"], 453.0)
        self.assertEqual(it[2]["product_name"], "GALACTOSURE GRANULES 20")
        self.assertAlmostEqual(r["totals"]["sales_value"], 53763.16, places=2)


class TestSwilQtyRateValueHeader(unittest.TestCase):
    """#27348: SwilERP Qty / Rate / Value triples under each group."""

    def test_buckets_follow_qty(self):
        from services.sales_statement_extractor import _swil_land_build_buckets
        def row(words):
            return {"y": 0, "words": [(x0, x1, (x0 + x1) / 2.0, t) for x0, x1, t in words]}
        header = row([(10, 52, "PRODUCT"), (55, 81, "NAME"), (100, 140, "PACKING"), (165, 178, "Op."),
                      (196, 227, "Opening"), (229, 258, "Balance"), (282, 310, "Receipt"),
                      (329, 391, "Receipt/Purchase"), (427, 446, "Total"), (462, 480, "Issue"),
                      (509, 549, "Issue/Sales"), (584, 612, "Closing"), (634, 662, "Closing"),
                      (664, 693, "Balance")])
        sub = row([(162, 178, "Qty."), (208, 225, "Rate"), (254, 276, "Value"), (294, 310, "Qty."),
                   (340, 357, "Rate"), (386, 408, "Value"), (430, 446, "Qty."), (464, 480, "Qty."),
                   (510, 527, "Rate"), (556, 578, "Value"), (596, 612, "Qty."), (642, 659, "Rate"),
                   (692, 714, "Value")])
        b = _swil_land_build_buckets(header, sub)
        def at(x):
            return next(n for n, lo, hi in b if lo <= x < hi)
        self.assertEqual(at(478), "sales_qty")
        self.assertEqual(at(565), "sales_value")
        self.assertEqual(at(514), "issue_group_rate")
        self.assertEqual(at(607), "closing_qty")
        self.assertEqual(at(699), "closing_value")
        self.assertEqual(at(441), "total_qty")
        self.assertEqual(at(262), "opening_value")


class TestOpPurSlValueClStockReport(unittest.TestCase):
    """#33086: STOCK REPORT with Op/Pur/Sl.Value/Cl only - sales qty derived."""

    def test_sales_qty_derived(self):
        import pymupdf
        from services.sales_statement_extractor import _parse_op_pur_slvalue_cl_stock_report
        doc = pymupdf.open()
        p = doc.new_page(width=700, height=800)
        lines = [
            "SHRI JAI GURU DEW PHARMA",
            "STOCK REPORT",
            "01/10/26  To :31/10/26",
            " Particular                     Packing       Op.Qnt.   Pur.Qnt.   Sl.Value    Cl.Qnt.   Cl.Value",
            " BONISON SYP 200ML             |200ML     |     23.00|          |          |     23.00|   2324.30",
            " BONNISAN DROP                 |30ML      |     13.00|          |    417.00|      7.00|    486.50",
            " CYSTONE SYP                   |200ML     |    356.00|          |  54582.54|     56.00|  10224.61",
            " SPEMAN TAB                    |60TAB     |     37.00|     10.00|    327.15|     35.00|   5725.07",
            "      COMPANY Total :                         429.00    10.00  55326.69    121.00  18760.48",
            "Qnt-> OB 429.000   Pur 10.000   Sale 318.000  Closing 121.000",
        ]
        for n, ln in enumerate(lines):
            p.insert_text((10, 30 + n * 12), ln, fontsize=6, fontname="cour")
        r = _parse_op_pur_slvalue_cl_stock_report(doc, "x.pdf")
        self.assertIsNotNone(r)
        self.assertEqual([i["sales_qty"] for i in r["line_items"]], [None, None, None, None])
        derived = [
            c["fields"]["sales_qty"]
            for i in r["line_items"]
            for c in (i.get("extra") or {}).get("candidates") or []
            if c.get("source") == "op_pur_slvalue_cl"
        ]
        self.assertEqual(derived, [0, 6, 300, 12])
        self.assertEqual(r["totals"]["sales_qty"], 318)
        self.assertEqual(r["totals"]["extra"]["printed_sales_qty_total"], 318)
        self.assertAlmostEqual(r["totals"]["sales_value"], 55326.69, places=2)


class TestSaleClosingOnlyAnalysis(unittest.TestCase):
    """STOCK & SALES ANALYSIS with only SALE and CLOSING qty/value."""
    """#26071: STOCK & SALES ANALYSIS with only SALE and CLOSING qty/value."""

    def test_rows_and_running_total(self):
        import pymupdf
        from services.sales_statement_extractor import _parse_sale_closing_only_analysis
        doc = pymupdf.open()
        p = doc.new_page(width=700, height=800)
        lines = [
            "                                 MAN ENTERPRISES",
            "                 STOCK & SALES ANALYSIS 01/10/2026 - 31/10/2026",
            "                                                  <===SALE===>   <==CLOSING==>",
            "CODE       ITEM DESCRIPTION                       QTY.   VALUE    QTY.   VALUE",
            "]DF MB2861      ABANA TAB           1X1              6     936      13    2028",
            "0000050509      ALTHEA LOTION       1X100ML          0       0       0       0",
            "]DF MB1124      LIV 52  TAB         1X100           57    9029       4     634",
            "]DF MB1130      LIV 52 DS SYP       1X100ML          2     296      -1    -148",
            "TOTAL                                               65   10261      16    2514",
        ]
        for n, ln in enumerate(lines):
            p.insert_text((10, 30 + n * 12), ln, fontsize=6, fontname="cour")
        r = _parse_sale_closing_only_analysis(doc, "x.pdf")
        self.assertIsNotNone(r)
        self.assertEqual([i["sales_qty"] for i in r["line_items"]], [6, 0, 57, 2])
        self.assertEqual(r["line_items"][2]["packing"], "1X100")
        self.assertEqual(r["totals"]["sales_qty"], 65)
        self.assertEqual(r["totals"]["sales_value"], 10261)
        self.assertEqual(r["totals"]["closing_qty"], 16)
        self.assertEqual(r["totals"]["extra"]["printed_sales_qty_total"], 65)

    def test_opening_sheet_stays_on_the_other_reader(self):
        import pymupdf
        from services.sales_statement_extractor import _parse_sale_closing_only_analysis
        doc = pymupdf.open()
        p = doc.new_page()
        p.insert_text((10, 40), "OPENING RECEIPT <===SALE===> <==CLOSING==>", fontsize=8)
        self.assertIsNone(_parse_sale_closing_only_analysis(doc, "x.pdf"))


class TestSwilRetrn8Expiry(unittest.TestCase):
    """#33319: Op.Bal|Receipt|Retrn|Total|Issue|Retrn|Expiry Breakage|Closing Balance."""

    def test_schema_and_mapping(self):
        from services.sales_statement_extractor import _swil_retrn_qty_schema, _swil_retrn_map_qty_row
        hdr = ("Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)\nPRODUCT NAME      PACKING\n"
               " Op.Bal. \n Receipt \n Retrn \n   Total \n   Issue \n Retrn \n   Expiry \n Closing \n"
               "    Qty. \n Breakage \n Balance \n")
        self.assertEqual(_swil_retrn_qty_schema(hdr), "retrn8_expiry")
        m = _swil_retrn_map_qty_row([54, 0, 3, 57, 6, 0, 0, 51], schema="retrn8_expiry")
        self.assertEqual((m["sales_qty"], m["closing_qty"], m["expiry_damage_qty"]), (6, 51, 0))
        classic = hdr.replace(" Expiry \n", "").replace(" Breakage \n", "")
        self.assertEqual(_swil_retrn_qty_schema(classic), "retrn7")


class TestCollapsedSaleGuardBalancedRow(unittest.TestCase):
    """#29557: O + R == C with zero sale is not a collapsed sale."""

    def test_guard(self):
        from services.stock_vision_table import _repair_collapsed_sale_into_closing as repair
        printed = {k: "printed" for k in ("opening_qty", "opening_value", "receipts_qty", "sales_qty",
                                          "sales_value", "closing_qty", "closing_value")}
        row = {"opening_qty": 1, "opening_value": 122.12, "receipts_qty": 28, "sales_qty": 0,
               "sales_value": 0, "closing_qty": 29, "closing_value": 5234.41,
               "extra": {"field_source": dict(printed)}}
        self.assertFalse(repair(row))
        self.assertEqual(row["sales_value"], 0)
        collapsed = {"opening_qty": 10, "opening_value": 1000.50, "sales_qty": 0, "sales_value": 0,
                     "closing_qty": 4, "closing_value": 800.25, "extra": {"field_source": dict(printed)}}
        self.assertTrue(repair(collapsed))
        self.assertEqual(collapsed["sales_qty"], 4.0)


_MARG_HDR = (
    "STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS) 01-10-2026 - 31-10-2026\n"
    "-------------------------------------------------------------------\n"
    "ITEM DESCRIPTION                              OPENING               SALE  REPL./    TOTAL          PURCHASE   REPL./  CLOSING\n"
    "                                               STOCK   PURCHASES  RETURN  OTHERS    STOCK    SALES   RETURN   OTHERS   STOCK    RATE\n"
    "-------------------------------------------------------------------\n"
)


class MargAnalysisOthersOutAndRateTests(unittest.TestCase):
    """#31259: SALES 0 on every row, outward REPL./OTHERS carries the movement;
    child header ends in RATE.  #27767: qty x RATE disagrees with printed Value."""

    def _parse(self, body: str):
        from services.sales_statement_extractor import _parse_marg_sale_purchase_analysis_text
        return _parse_marg_sale_purchase_analysis_text(_MARG_HDR + body, "x.pdf", "pdf")

    def test_others_out_used_as_sales_with_rate_value(self):
        r = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        0        0        4       11   100.00\n"
            "BONISAN SYP 200ML 200ML        200ML              6        0        0        0        6        0        0        5        1    50.00\n"
            "Total Quantity                                   16        5        0        0       21        0        0        9       12\n"
        )
        items = r["line_items"]
        self.assertEqual([i["sales_qty"] for i in items], [4.0, 5.0])
        self.assertEqual([i["sales_value"] for i in items], [400.0, 250.0])
        self.assertEqual(r["totals"]["sales_qty"], 9.0)
        self.assertTrue(r["totals"]["extra"]["sales_from_others_out"])

    def test_real_sales_column_untouched(self):
        r = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        3        0        1       11   100.00\n"
            "Total Quantity                                   10        5        0        0       15        3        0        1       11\n"
        )
        self.assertEqual(r["line_items"][0]["sales_qty"], 3.0)
        self.assertNotIn("sales_from_others_out", r["totals"]["extra"])

    def test_rate_values_dropped_when_printed_value_disagrees(self):
        r = self._parse(
            "ABANA TAB                      60TAB             10        5        0        0       15        5        0        0       10   100.00\n"
            "  Quantity                                       10        5        0        0       15        5        0        0       10\n"
            "  Value in Rs.                                 1000      500        0        0     1500      400        0        0     1000\n"
        )
        self.assertIsNone(r["line_items"][0]["sales_value"])
        self.assertEqual(r["totals"]["sales_value"], 400.0)


_OCSB_TEXT = """ Page No.  1
GARG MEDICAL AGENCY
Opening and Closing Stock Balance
Date   From: 01/10/2026  To :  31/10/2026
Sl.No. Product Name        Pack  Opn. Value    Pur. Pur. Value     Sale Value    Bal. Value    Expiry
                                 Qty.  Rs.     Qty. Deal  Rs.      Qty.  Rs.     Qty.  Rs.
1      ABANA TAB           30 S  0    0.00     6    0    950.00    5    791.66   1    158.34   04/28
2      CONFIDO TAB         60 S  30   5223.77  0    0    0.00      10   1741.26  20   3482.51  06/29
3      LIV 52 SYP SF 100ML 100ML 5    498.08   0    0    0.00      0    0.00     5    498.08   03/26
Grand Total                35   5721.85 6    0    950.00     15   2532.92  26   4138.93
"""


class OpeningClosingStockBalanceTests(unittest.TestCase):
    """#26936 GARG: 'Opening and Closing Stock Balance' text PDF (live read 27107 units)."""

    def test_rows_and_printed_totals(self):
        from services.sales_statement_extractor import _parse_opening_closing_stock_balance_text
        r = _parse_opening_closing_stock_balance_text(_OCSB_TEXT, "g.pdf")
        items = r["line_items"]
        self.assertEqual(len(items), 3)  # incl. single-space name/pack row
        self.assertEqual([i["sales_qty"] for i in items], [5.0, 10.0, 0.0])
        self.assertEqual(r["totals"]["sales_value"], 2532.92)
        self.assertEqual(r["totals"]["extra"]["printed_totals"]["sales_qty"], 15.0)
        self.assertTrue(r["totals"]["extra"]["printed_values_authoritative"])

    def test_other_layouts_ignored(self):
        from services.sales_statement_extractor import _parse_opening_closing_stock_balance_text
        self.assertIsNone(_parse_opening_closing_stock_balance_text("STOCK & SALES ANALYSIS", "x.pdf"))


class NoteLedgerUnderGridTests(unittest.TestCase):
    """#24446: credit/debit-note ledger under the grid is not products."""

    def test_note_ledger_rows_skipped(self):
        import re as _re
        pat = (r"(?:^|\s)[*]?[A-Z]{0,3}(?:CN|DN|CDN|DNB|CNB|CDNB)[A-Z]?\d{3,}\s+"
               r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b")
        self.assertTrue(_re.search(pat, "HIMALAYA WELLNESS COMPANY   *DNB00043   03-02-2025   60795.00", _re.I))
        self.assertTrue(_re.search(pat, "HIMALAYA WELLNESS COMPANY   CDNB00009   22-04-2026    9206.00", _re.I))
        self.assertIsNone(_re.search(pat, "LIV 52 DS TAB          60TAB         248  -  49  199", _re.I))


class PksCompanyFourQtyVariantTests(unittest.TestCase):
    """PKS "Stock Statement for Company" with Opening|Purchase|Sales|Closing|Company
    (audit #32702, #30541): footer phone "876-5005-111" was read as a -5005 sale."""

    def test_rows_and_footer(self):
        import fitz
        from services.sales_statement_extractor import _parse_pks_company_stock_statement
        lines = [
            "Stock Statement for Company: HIMALAYA ZANDRA",
            "( From 01/10/26 to 31/10/26 )",
            "Product Name unit Opening Purchase Sales Closing Company",
            "Stock (-Return) (-Return) Stock",
            "ARJUNA TAB 1X60 44 -- 12 32 HIM-Z",
            "LIV 52 DS SYP-200ML 1X200M -15 735 108 612 HIM-Z",
            "LUKOL TAB 1X60 -4 100 88 8 HIM-Z",
            "BRESOL TAB 1X60 10 -- -- 10 HIM-Z",
            "Total Amount : 352018 337416 172481 Stock Value:Rs. 5,23,935.87",
            "Total Quantity : 35 835 208 662 Stock Qt.: 662",
            "[ Software by: PKS Data, Tel: 876-5005-111, 222]",
        ]
        doc = fitz.open()
        page = doc.new_page()
        for n, ln in enumerate(lines):
            page.insert_text((20, 40 + 14 * n), ln, fontsize=8)
        r = _parse_pks_company_stock_statement(doc, "t.pdf")
        self.assertIsNotNone(r)
        li = r["line_items"]
        self.assertEqual(len(li), 4)
        self.assertEqual(sum(x["sales_qty"] for x in li), 208)
        self.assertEqual(li[1]["opening_qty"], -15)
        self.assertEqual(li[0]["packing"], "1X60")
        self.assertEqual(r["totals"]["sales_value"], 172481)
        self.assertEqual(r["totals"]["closing_value"], 523935.87)


class SsaMexpZeroSaleRereadTests(unittest.TestCase):
    """A whole-sheet vision read with opening but no sale on any row is re-read
    by the SSA M.EXP band reader (audit #28679); a read with sales is kept."""

    def _rows(self, sales):
        return {"line_items": [{"opening_qty": 10, "sales_qty": sales} for _ in range(6)]}

    def test_zero_sale_read_is_replaced(self):
        import services.sales_statement_extractor as m
        fake = {"line_items": [{"sales_qty": 5}]}
        orig = m._extract_ssa_mexp_photo
        m._extract_ssa_mexp_photo = lambda *a, **k: fake
        try:
            self.assertIs(m._ssa_mexp_reread_zero_sale(self._rows(0), b"", "x.jpg", "jpg"), fake)
            self.assertIsNone(m._ssa_mexp_reread_zero_sale(self._rows(3), b"", "x.jpg", "jpg"))
        finally:
            m._extract_ssa_mexp_photo = orig

    def test_reread_without_sales_is_ignored(self):
        import services.sales_statement_extractor as m
        orig = m._extract_ssa_mexp_photo
        m._extract_ssa_mexp_photo = lambda *a, **k: {"line_items": [{"sales_qty": 0}]}
        try:
            self.assertIsNone(m._ssa_mexp_reread_zero_sale(self._rows(0), b"", "x.jpg", "jpg"))
        finally:
            m._extract_ssa_mexp_photo = orig


class SsaMexpReconRereadTests(unittest.TestCase):
    """Rows that break opening + receipt - issue = closing on 30%+ of a photo
    read trigger the band re-read; it is kept only when it balances better (#31325)."""

    def test_identity_ratio(self):
        from services.sales_statement_extractor import _ssa_identity_fail_ratio
        rows = [{"opening_qty": 10, "receipts_qty": 0, "sales_qty": 2, "closing_qty": 8},
                {"opening_qty": 10, "receipts_qty": 5, "sales_qty": 2, "closing_qty": 4}]
        self.assertEqual(_ssa_identity_fail_ratio(rows), (0.5, 2))

    def test_recon_reread_kept_only_when_better(self):
        import services.sales_statement_extractor as m
        bad = {"line_items": [{"opening_qty": 10, "receipts_qty": 0, "sales_qty": 2, "closing_qty": 1}] * 10}
        good = {"line_items": [{"opening_qty": 10, "receipts_qty": 0, "sales_qty": 2, "closing_qty": 8}] * 10}
        orig = m._extract_ssa_mexp_photo
        try:
            m._extract_ssa_mexp_photo = lambda *a, **k: good
            self.assertIs(m._ssa_mexp_reread_zero_sale(bad, b"", "x.jpg", "jpg"), good)
            m._extract_ssa_mexp_photo = lambda *a, **k: bad
            self.assertIsNone(m._ssa_mexp_reread_zero_sale(bad, b"", "x.jpg", "jpg"))
            self.assertIsNone(m._ssa_mexp_reread_zero_sale(good, b"", "x.jpg", "jpg"))
        finally:
            m._extract_ssa_mexp_photo = orig


class SalesStockPeriodShiftedTests(unittest.TestCase):
    """Right block printed one line above the names (#28234, #28724): pair the
    blocks by TOTAL = OP-ST + RECPT + F_RE."""

    def test_align_finds_offset(self):
        from services.sales_statement_extractor import _ssp_align_blocks
        left = [{"op": 2, "recpt": 0, "f_re": 0}, {"op": 14, "recpt": 0, "f_re": 0},
                {"op": 64, "recpt": 0, "f_re": 0}, {"op": 25, "recpt": 5, "f_re": 0}]
        right = [{"total": 999}, {"total": 2}, {"total": 14}, {"total": 64}, {"total": 30}]
        self.assertEqual(_ssp_align_blocks(left, right), (1, 4))
        self.assertEqual(_ssp_align_blocks(left, right[1:]), (0, 4))


class SsaQtyValuePageBreakTotalTests(unittest.TestCase):
    """Photo spanning a page break carries page-1 TOTAL + 'Continued ..2'
    mid-frame (#28911): clear that total only when it is the sole reject."""

    def _result(self):
        return {"line_items": [{"product_name": "X"}], "totals": {"sales_value": 76767.2, "closing_value": 150647.29}}

    def test_clears_total_when_continued_in_frame(self):
        from unittest import mock
        import services.sales_statement_extractor as s
        r = self._result()
        with mock.patch("services.stock_direct_vision._detail_op_qty_val_alignment_signals",
                        return_value={"soft_reasons": ["header_total_mismatch"]}), \
             mock.patch.object(s, "_ocr_image_to_text", return_value="TOTAL 839 ...\n Continued ..2\nPage No.2"):
            self.assertTrue(s._ssa_qty_value_drop_page_break_total(r, b"x"))
        self.assertIsNone(r["totals"]["sales_value"])

    def test_keeps_total_without_page_break_or_with_other_reasons(self):
        from unittest import mock
        import services.sales_statement_extractor as s
        r = self._result()
        with mock.patch("services.stock_direct_vision._detail_op_qty_val_alignment_signals",
                        return_value={"soft_reasons": ["header_total_mismatch"]}), \
             mock.patch.object(s, "_ocr_image_to_text", return_value="TOTAL 839 126746.70"):
            self.assertFalse(s._ssa_qty_value_drop_page_break_total(r, b"x"))
        with mock.patch("services.stock_direct_vision._detail_op_qty_val_alignment_signals",
                        return_value={"soft_reasons": ["header_total_mismatch", "op_copied_into_closing_majority"]}), \
             mock.patch.object(s, "_ocr_image_to_text", return_value="Continued ..2"):
            self.assertFalse(s._ssa_qty_value_drop_page_break_total(r, b"x"))
        self.assertEqual(r["totals"]["sales_value"], 76767.2)


class SsaQtyValueCarriedGrandTotalTests(unittest.TestCase):
    """Header-less last strip: 3 balanced rows under the statement's grand
    TOTAL (#28906). The total covers earlier pages, so it is cleared."""

    def test_small_balanced_strip_clears_grand_total(self):
        from unittest import mock
        import services.sales_statement_extractor as s
        r = {"line_items": [
            {"product_name": "SEPTILIN TAB", "opening_qty": -3, "receipts_qty": 90, "sales_qty": 77, "closing_qty": 10, "sales_value": 13006.13, "closing_value": 1715.03},
            {"product_name": "TENTEX FORTE TAB", "opening_qty": 0, "receipts_qty": 1120, "sales_qty": 140, "closing_qty": 980, "sales_value": 12698.3, "closing_value": 88642.27},
            {"product_name": "TENTEX ROYAL CAP", "opening_qty": 72, "receipts_qty": 0, "sales_qty": 6, "closing_qty": 66, "sales_value": 1108.29, "closing_value": 11728.75},
        ], "totals": {"sales_value": 928503.22, "closing_value": 896846.46}}
        with mock.patch("services.stock_direct_vision._detail_op_qty_val_alignment_signals",
                        return_value={"soft_reasons": ["header_total_mismatch"]}), \
             mock.patch.object(s, "_ocr_image_to_text", side_effect=AssertionError("no OCR needed")):
            self.assertTrue(s._ssa_qty_value_drop_page_break_total(r, b"x"))
        self.assertIsNone(r["totals"]["sales_value"])


class SsaOricGluedPackDuplicateTests(unittest.TestCase):
    """OCR pass glued the unit onto the name (#26755): same row twice."""

    def test_prefix_name_same_qtys_is_one_row(self):
        from services.sales_statement_extractor import _ssa_oric_find_near_dup_key
        merged = {"pilex tab|1": {"product_name": "PILEX TAB", "packing": "1*1", "opening_qty": 334, "receipts_qty": -3, "sales_qty": 134, "closing_qty": 197}}
        dup = {"product_name": "PILEX TAB L*1 STR", "packing": None, "opening_qty": 334, "receipts_qty": -3, "sales_qty": 134, "closing_qty": 197}
        self.assertEqual(_ssa_oric_find_near_dup_key(merged, dup), "pilex tab|1")
        other = dict(dup, sales_qty=4, closing_qty=327)
        self.assertIsNone(_ssa_oric_find_near_dup_key(merged, other))


class SsaOricEchoRowDropTests(unittest.TestCase):
    """OCR echoes of the same row with typo'd names (#24699)."""

    def test_drops_echoes_keeps_distinct_skus(self):
        from services.sales_statement_extractor import _ssa_oric_drop_echo_rows
        r = lambda n, o, rc, s, c: {"product_name": n, "opening_qty": o, "receipts_qty": rc, "sales_qty": s, "closing_qty": c}
        items = [r("SHALAKHI", 99, 0, 6, 93), r("SHALAKHT uly in", 99, 0, 6, 93),
                 r("PILEX FORTE OINTMENT 1*306M", 507, 0, 186, 321), r("PILEX FORTE OINTMENT 1*30G6M", 507, 0, 186, 321),
                 r("QUISTA ACTIVE 200GM CHOC", 5, 0, 5, 0), r("QUISTA ACTIVE 200GM MMF", 5, 0, 5, 0),
                 r("LIV 52 SYP 100ML", 0, 0, 0, 0), r("LIV 52 SYP 200ML", 0, 0, 0, 0)]
        out = [i["product_name"] for i in _ssa_oric_drop_echo_rows(items)]
        self.assertEqual(out, ["SHALAKHI", "PILEX FORTE OINTMENT 1*306M", "QUISTA ACTIVE 200GM CHOC",
                               "QUISTA ACTIVE 200GM MMF", "LIV 52 SYP 100ML", "LIV 52 SYP 200ML"])


class ClosingAmountParkedInSalesValueTests(unittest.TestCase):
    """#24868 UMA PHARMA: OP-ST|..|ISSUE|..|CL STOCK|RATE|AMOUNT read AMOUNT as sales_value."""

    def _row(self, name, o, s, c, v, rate):
        return {"product_name": name, "opening_qty": o, "receipts_qty": 0, "sales_qty": s,
                "closing_qty": c, "sales_value": v, "closing_value": None, "extra": {"rate": rate}}

    def test_moves_amount_to_closing_value(self):
        from services.gemini_extraction_fallback import repair_closing_amount_parked_in_sales_value
        r = {"line_items": [
            self._row("CYSTONE TAB", 64, 21, 43, 6521.38, 151.66),
            self._row("CONFIDO TAB", 14, 0, 14, 1763.3, 125.95),
            self._row("LIV 52 TAB", 100, 42, 58, 9049.74, 156.03),
            self._row("PILEX TAB", 85, 18, 67, 9673.46, 144.38),
        ], "totals": {"sales_value": 27007.88, "closing_value": None}}
        out = repair_closing_amount_parked_in_sales_value(r)
        self.assertIsNone(out["line_items"][0]["sales_value"])
        self.assertEqual(out["line_items"][0]["closing_value"], 6521.38)
        self.assertIsNone(out["totals"]["sales_value"])
        self.assertEqual(out["totals"]["closing_value"], 27007.88)

    def test_keeps_real_sales_value(self):
        from services.gemini_extraction_fallback import repair_closing_amount_parked_in_sales_value
        r = {"line_items": [
            self._row("A", 64, 21, 43, 21 * 151.66, 151.66),
            self._row("B", 100, 42, 58, 42 * 156.03, 156.03),
            self._row("C", 85, 18, 67, 18 * 144.38, 144.38),
        ], "totals": {"sales_value": 1.0}}
        out = repair_closing_amount_parked_in_sales_value(r)
        self.assertEqual(out["line_items"][0]["sales_value"], 21 * 151.66)
        self.assertIsNone(out["line_items"][0]["closing_value"])


class SspRepairJsonTests(unittest.TestCase):
    """#28234 UMA: Gemini closed the sheets array with } instead of ]."""

    def test_unclosed_sheets_array(self):
        from services.sales_statement_extractor import _ssp_repair_json
        raw = '```json\n{"sheets":[{"left":[{"op":2}],"right":[{"cl":0}],\n"footer":{"issue_value":46690.64}}}\n```'
        out = _ssp_repair_json(raw)
        self.assertEqual(out["sheets"][0]["footer"]["issue_value"], 46690.64)
        self.assertEqual(out["sheets"][0]["right"][0]["cl"], 0)

    def test_brace_inside_string(self):
        from services.sales_statement_extractor import _ssp_repair_json
        out = _ssp_repair_json('{"sheets":[{"left":[{"name":"PILEX }] KIT"}]}}')
        self.assertEqual(out["sheets"][0]["left"][0]["name"], "PILEX }] KIT")


class ZlOpeningBalPhotoTests(unittest.TestCase):
    """ZA company template photo Mrp|Secondaryrate|Opening|Primary|Closing (#967953, #967950)."""

    def _row(self, opening, mrp, rate, primary=0.0, closing=0.0):
        return {"product_name": "X", "opening_qty": opening, "receipts_qty": primary,
                "closing_qty": closing, "extra": {"mrp": mrp, "unit_rate": rate}}

    def test_repairs_mrp_rate_opening_left_shift(self):
        from services.sales_statement_extractor import _zl_repair_mrp_rate_opening_shift
        # Read as opening=Mrp, mrp=Secondaryrate, rate=real opening ("66.19 250").
        rows = [self._row(98, 66.19, 250, -200, 38), self._row(89, 60.1, 66, 0, 47),
                self._row(159, 107.39, 38, 0, 22), self._row(271, 183.04, 22, 0, 18)]
        self.assertTrue(_zl_repair_mrp_rate_opening_shift(rows))
        self.assertEqual(rows[0]["opening_qty"], 250)
        self.assertEqual(rows[0]["extra"]["mrp"], 98)
        self.assertEqual(rows[0]["extra"]["unit_rate"], 66.19)

    def test_correct_read_is_left_alone(self):
        from services.sales_statement_extractor import _zl_repair_mrp_rate_opening_shift
        rows = [self._row(250, 98, 66.19), self._row(66, 89, 60.1), self._row(38, 159, 107.39)]
        self.assertFalse(_zl_repair_mrp_rate_opening_shift(rows))
        self.assertEqual(rows[0]["opening_qty"], 250)

    def test_band_with_mrp_in_opening_is_nulled(self):
        from services.sales_statement_extractor import _zl_ob_band_mrp_in_opening
        part = {"line_items": [self._row(266, None, 179.66), self._row(489, None, 330.29),
                               self._row(394, None, 266.13), self._row(215, None, 145.21)]}
        self.assertTrue(_zl_ob_band_mrp_in_opening(part, null_out=True))
        self.assertIsNone(part["line_items"][0]["opening_qty"])
        self.assertEqual(part["line_items"][0]["extra"]["mrp"], 266)

    def test_band_with_real_openings_kept(self):
        from services.sales_statement_extractor import _zl_ob_band_mrp_in_opening
        part = {"line_items": [self._row(57, 98, 66.19, 0, 25), self._row(50, 89, 60.1, 0, 20),
                               self._row(343, 243, 164.13, 0, 140)]}
        self.assertFalse(_zl_ob_band_mrp_in_opening(part, null_out=True))
        self.assertEqual(part["line_items"][0]["opening_qty"], 57)

    def test_row_tail_regex(self):
        from services.sales_statement_extractor import _ZL_OB_PHOTO_ROW_TAIL_RE
        self.assertTrue(_ZL_OB_PHOTO_ROW_TAIL_RE.search("MEDICINE POINT 7000114 2026 11 ZA 0000728269"))
        self.assertTrue(_ZL_OB_PHOTO_ROW_TAIL_RE.search("2026 110A Qo00728269"))
        self.assertFalse(_ZL_OB_PHOTO_ROW_TAIL_RE.search("LIV 52 DS TAB 115 3000 3022 93"))


class ZlOpeningBalPhotoRowGuardTests(unittest.TestCase):
    def test_opening_equal_to_own_mrp_derives_no_sale(self):
        from unittest import mock
        import services.sales_statement_extractor as sse
        rows = [{"product_name": f"P{i}", "opening_qty": o, "receipts_qty": 0.0, "closing_qty": c,
                 "extra": {"mrp": m, "unit_rate": r}} for i, (o, c, m, r) in enumerate(
                     [(57, 25, 98, 66.19), (159, 22, 159, 107.39), (50, 20, 89, 60.1)])]
        fake = {"line_items": rows, "totals": {"extra": {}}}
        with mock.patch.object(sse, "_zl_ob_photo_bands", return_value=[b"x"]), \
             mock.patch.object(sse, "_extract_zl_opening_bal_sheet_vision", return_value=fake), \
             mock.patch.object(sse, "_exif_upright_jpeg", return_value=None), \
             mock.patch.object(sse, "_zl_secondary_write_derived_sales_enabled", return_value=True):
            out = sse._extract_zl_opening_bal_photo(b"x", "t.jpg", ".jpg")
        by = {i["product_name"]: i for i in out["line_items"]}
        self.assertEqual(by["P0"]["sales_qty"], 32)
        self.assertIsNone(by["P1"]["opening_qty"])
        self.assertIsNone(by["P1"].get("sales_qty"))
        self.assertEqual(out["totals"]["sales_qty"], 62)


class SsaOricSidewaysTests(unittest.TestCase):
    """#42220 KASTURI: sideways dot-matrix ORIC print read as one upright page."""

    def _jpeg(self, w, h):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (w, h), "white").save(buf, format="JPEG")
        return buf.getvalue()

    def test_landscape_page_is_not_split_into_bands(self):
        from services.sales_statement_extractor import _ssa_oric_qty_only_band_jpegs
        self.assertEqual(_ssa_oric_qty_only_band_jpegs(self._jpeg(2886, 2062)), [])

    def test_tall_page_still_banded(self):
        from services.sales_statement_extractor import _ssa_oric_qty_only_band_jpegs
        self.assertEqual(len(_ssa_oric_qty_only_band_jpegs(self._jpeg(1200, 2600))), 2)

    def test_landscape_input_is_not_rotated(self):
        from services.sales_statement_extractor import _ssa_oric_sideways_vision
        self.assertIsNone(_ssa_oric_sideways_vision(self._jpeg(2886, 2062), "x.jpg"))


class SspExcelHeaderAliasTests(unittest.TestCase):
    """#39192 MANIT: SALES & STOCK STATEMENT Excel OP-ST. / RECPT headers."""

    def test_op_st_and_recpt_headers_map(self):
        from services.sales_statement_extractor import _xls_norm_header
        self.assertEqual(_xls_norm_header("OP-ST."), "op")
        self.assertEqual(_xls_norm_header("RECPT"), "pur")
        self.assertEqual(_xls_norm_header("ISSUE"), "sale")
        self.assertEqual(_xls_norm_header("CL_STOCK"), "bal")
