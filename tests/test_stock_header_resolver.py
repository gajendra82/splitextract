"""Phase 2a: shared stock header resolver (offline, unwired)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from services.stock_header_resolver import (
    assign_cells,
    decode_pdf_pseudo_digits,
    normalize_header,
    parse_number,
    resolve_columns,
)


def _cells(*texts, subheaders=None):
    subs = subheaders or [None] * len(texts)
    return [
        {
            "text": t,
            "x_center": None,
            "col_index": i,
            "subheader_text": subs[i] if i < len(subs) else None,
        }
        for i, t in enumerate(texts)
    ]


def _canons(result):
    return [c["canonical"] for c in result["columns"]]


class HeaderSamplesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parent / "data" / "header_samples.json"
        cls.samples = json.loads(path.read_text(encoding="utf-8"))

    def test_at_least_ten_formats(self):
        self.assertGreaterEqual(len(self.samples), 10)

    def test_every_sample_resolves(self):
        # Samples encode default-OFF mappings; flag-ON covered by MedicaInOtFreeInTests.
        with patch.dict("os.environ", {"STOCK_MEDICA_IN_OT_AS_FREE_IN": "false"}):
            for name, sample in self.samples.items():
                with self.subTest(format=name):
                    result = resolve_columns(sample["header_cells"])
                    self.assertEqual(
                        _canons(result),
                        sample["expected"],
                        msg=f"{name}: got {_canons(result)} errors={result['errors']}",
                    )


class ResolveColumnsUnitTests(unittest.TestCase):
    def test_p_return_is_purchase_return_not_sales_return(self):
        result = resolve_columns(
            _cells(
                "ITEM",
                "PACK",
                "OPENING",
                "PURCHASE",
                "P.RETURN",
                "SALE",
                "S.RETURN",
                "OTHERS",
                "CLOSING",
                "REORDER - QTY",
                "ITEMCODE",
            )
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "pack",
                "opening_qty",
                "purchase_qty",
                "purchase_return_qty",
                "sales_qty",
                "sales_return_qty",
                "other_outward_qty",
                "closing_qty",
                "order_qty",
                "ignore",
            ],
        )
        self.assertEqual(result["columns"][4]["canonical"], "purchase_return_qty")
        self.assertEqual(result["columns"][10]["reason"], "item_code")

    def test_blm_lm_op_stock_adj_sal_val(self):
        result = resolve_columns(
            _cells(
                "Product Name",
                "Pack",
                "BLM Qty",
                "LM Qty",
                "Op. Stock",
                "Pur. Qty",
                "Pur. Free",
                "Sales Qty",
                "Sales Free",
                "SR Qty",
                "SR Free",
                "Adj Qty",
                "Cl.Stock",
                "Stock Value",
                "Sal. Val",
            )
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "pack",
                "ignore",
                "ignore",
                "opening_qty",
                "purchase_qty",
                "free_in_qty",
                "sales_qty",
                "free_out_qty",
                "sales_return_qty",
                "ignore",
                "other_outward_qty",
                "closing_qty",
                "closing_value",
                "sales_value",
            ],
        )
        self.assertEqual(result["columns"][2]["reason"], "blm_lm")
        self.assertEqual(result["columns"][3]["reason"], "blm_lm")

    def test_pack_free_preturn_sreturn_keeps_sale_free(self):
        result = resolve_columns(
            _cells(
                "PRODUCT",
                "PACK",
                "OPENING",
                "PURCHASE",
                "FREE",
                "P.RETURN",
                "FREE",
                "SALE",
                "FREE",
                "S.RETURN",
                "FREE",
                "OTHERS",
                "CLOSING",
            )
        )
        canons = _canons(result)
        self.assertEqual(canons[0], "product_name")
        self.assertEqual(canons[1], "pack")
        self.assertEqual(canons[2], "opening_qty")
        self.assertEqual(canons[3], "purchase_qty")
        self.assertEqual(canons[4], "free_in_qty")
        self.assertEqual(canons[5], "purchase_return_qty")
        self.assertEqual(canons[6], "ignore")  # return-free after P.RETURN
        self.assertEqual(canons[7], "sales_qty")
        self.assertEqual(canons[8], "free_out_qty")
        self.assertEqual(canons[9], "sales_return_qty")
        self.assertEqual(canons[12], "closing_qty")

    def test_pr_and_replace_others_and_expiry_stock(self):
        result = resolve_columns(
            _cells(
                "PRODUCT DESCRIPTION",
                "UNIT",
                "OPENING STOCK",
                "PURCHASE QUANTITY",
                "SALE RETURN QUANTITY",
                "REPLACE+ OTHERS",
                "TOTAL RECEIVE",
                "SALE QUANTITY",
                "P/R QUANTITY",
                "REPLACE+ OTHERS",
                "CLOSING STOCK",
                "RATE",
                "LAST MONTH SALE",
                "EXPIRY STOCK",
            )
        )
        canons = _canons(result)
        self.assertEqual(canons[0], "product_name")
        self.assertEqual(canons[1], "pack")
        self.assertEqual(canons[2], "opening_qty")
        self.assertEqual(canons[3], "purchase_qty")
        self.assertEqual(canons[4], "sales_return_qty")
        self.assertEqual(canons[6], "total_qty")
        self.assertEqual(canons[7], "sales_qty")
        self.assertEqual(canons[8], "purchase_return_qty")
        self.assertEqual(canons[10], "closing_qty")
        self.assertEqual(canons[11], "rate")
        self.assertEqual(canons[12], "lms")
        self.assertEqual(canons[13], "ignore")
        self.assertEqual(result["columns"][13]["reason"], "date_or_near_expiry")
        others = [c for c in canons if c == "other_outward_qty"]
        self.assertEqual(len(others), 1)

    def test_gap_token_prefers_product_and_closing_not_rate(self):
        from services.stock_header_resolver import _disambiguate_gap_token

        product = {"canonical": "product_name", "col_index": 0, "x_center": 0.2}
        pack = {"canonical": "pack", "col_index": 1, "x_center": 0.45}
        self.assertEqual(
            _disambiguate_gap_token("60", product, pack)["canonical"],
            "product_name",
        )
        closing = {"canonical": "closing_qty", "col_index": 10, "x_center": 1.48}
        rate = {"canonical": "rate", "col_index": 11, "x_center": 1.56}
        self.assertEqual(
            _disambiguate_gap_token("7", closing, rate)["canonical"],
            "closing_qty",
        )
        self.assertEqual(
            _disambiguate_gap_token("141.17", closing, rate)["canonical"],
            "rate",
        )
        sret = {"canonical": "sales_return_qty", "col_index": 4, "x_center": 0.715}
        others = {"canonical": "other_outward_qty", "col_index": 5, "x_center": 0.818}
        self.assertEqual(
            _disambiguate_gap_token("1", sret, others, 0.766)["canonical"],
            "sales_return_qty",
        )
        cl_qty = {"canonical": "closing_qty", "col_index": 9, "x_center": 0.653}
        cl_val = {"canonical": "closing_value", "col_index": 10, "x_center": 0.720}
        self.assertEqual(
            _disambiguate_gap_token("57", cl_qty, cl_val, 0.682)["canonical"],
            "closing_qty",
        )
        self.assertEqual(
            _disambiguate_gap_token("8470.20", cl_qty, cl_val, 0.700)["canonical"],
            "closing_value",
        )
        sales_val = {"canonical": "sales_value", "col_index": 8, "x_center": 0.567}
        self.assertEqual(
            _disambiguate_gap_token("23962.50", sales_val, cl_qty, 0.609)["canonical"],
            "sales_value",
        )
        sales = {"canonical": "sales_qty", "col_index": 7, "x_center": 0.510}
        ignore_lm = {"canonical": "ignore", "col_index": 6, "x_center": 0.445}
        self.assertEqual(
            _disambiguate_gap_token("101", ignore_lm, sales, 0.474)["canonical"],
            "ignore",
        )
        opening = {"canonical": "opening_qty", "col_index": 3, "x_center": 0.271}
        purchase = {"canonical": "purchase_qty", "col_index": 4, "x_center": 0.327}
        self.assertEqual(
            _disambiguate_gap_token("1", opening, purchase, 0.300)["canonical"],
            "opening_qty",
        )
        self.assertEqual(
            _disambiguate_gap_token("6", ignore_lm, sales, 0.479)["canonical"],
            "ignore",
        )

    def test_parse_number_pdf_pseudo_digits(self):
        # τυ-Sep-φϊ visual 01-Sep-26; φτ visual 20; ωϋ.φϋ visual 57.27
        self.assertEqual(decode_pdf_pseudo_digits("φτ"), "20")
        self.assertEqual(decode_pdf_pseudo_digits("ωϋ.φϋ"), "57.27")
        self.assertEqual(parse_number("φτ"), 20.0)
        self.assertEqual(parse_number("ωϋ.φϋ"), 57.27)
        self.assertEqual(parse_number("20"), 20.0)

    def test_wrapped_receive_quant_issue_quant_closing_stoc(self):
        result = resolve_columns(
            _cells(
                "PRODUCT DESCRIPTION",
                "OPENING STOCK",
                "OPENING VALUE",
                "RECEIVE QUANT",
                "RECEIVE VALUE",
                "ISSUE QUANTITY",
                "ISSUE VALUE",
                "CLOSING STOC",
                "CLOSING VALUE",
            )
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "opening_qty",
                "opening_value",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )

    def test_op_qty_value_strip(self):
        cells = _cells(
            "Op Qty",
            "Value",
            "Pur Qty",
            "Value",
            "Sale Qty",
            "Value",
            "Cls Qty",
            "Value",
        )
        result = resolve_columns(cells)
        self.assertEqual(
            _canons(result),
            [
                "opening_qty",
                "opening_value",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )

    def test_cl_qnt_not_branch_split(self):
        """Cl.Qnt. is closing qty; Cl Panaji stays a non-stock branch split."""
        result = resolve_columns(
            _cells(
                "Particular",
                "Op.Qnt.",
                "Op.Value",
                "Expiry",
                "Pur.Qnt.",
                "Pur.Value",
                "Sl.Qnt.",
                "Sl.Value",
                "Cl.Qnt.",
                "Cl.Value",
            )
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "opening_qty",
                "opening_value",
                "ignore",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )
        self.assertEqual(result["columns"][3]["reason"], "date_or_near_expiry")
        branch = resolve_columns(_cells("Product", "Opening", "Cl Panaji", "Cl Mapusa"))
        self.assertEqual(branch["columns"][2]["canonical"], "ignore")
        self.assertEqual(branch["columns"][2]["reason"], "branch_split_header")

    def test_glued_op_value_expiry_prefers_opening_value(self):
        """Clustered 'Op.Value Expiry' is opening value, not expiry_damage qty."""
        result = resolve_columns(
            _cells(
                "Particular",
                "Op.Qnt.",
                "Op.Value Expiry",
                "Pur.Qnt.",
                "Pur.Value",
                "Sl.Qnt.",
                "Sl.Value",
                "Cl.Qnt.",
                "Cl.Value",
            )
        )
        self.assertEqual(result["columns"][2]["canonical"], "opening_value")
        self.assertNotEqual(result["columns"][2]["canonical"], "expiry_damage_qty")

    def test_parse_number_strips_pipe_gutter(self):
        self.assertEqual(parse_number("33.00|"), 33.0)
        self.assertEqual(parse_number("1884.14|05/2029|"), 1884.14)
        self.assertIsNone(parse_number("05/2029"))

    def test_parse_number_peels_trailing_expiry_date(self):
        """Vision merges CLOSING VALUE + EXPIRY: keep money, drop date."""
        import os
        from unittest.mock import patch

        with patch.dict(
            os.environ, {"STOCK_PARSE_PEEL_TRAILING_EXPIRY": "true"}, clear=False
        ):
            self.assertEqual(parse_number("81.56 01-Nov-28"), 81.56)
            self.assertEqual(
                parse_number("1904.62 01-Dec-28", allow_internal_spaces=True),
                1904.62,
            )
            self.assertEqual(parse_number("1,904.62 01-Dec-28"), 1904.62)
            self.assertEqual(parse_number("2805.13 01-Aug-27"), 2805.13)
            # STOCK REPORT Cl.Value glued to MM/YYYY expiry.
            self.assertEqual(parse_number("1957.54 11/2028"), 1957.54)
            self.assertEqual(parse_number("297.62 01/2028"), 297.62)
            self.assertEqual(parse_number("28215.43 05/2029"), 28215.43)
            # Bare date still unreadable as money.
            self.assertIsNone(parse_number("01-Nov-28"))
            self.assertIsNone(parse_number("11/2028"))
            # Digit-group spaces still require the allow flag.
            self.assertIsNone(parse_number("1 234"))
            self.assertEqual(
                parse_number("1 234", allow_internal_spaces=True), 1234.0
            )
            # OCR space for decimal point (Primary_qty / rate paisa).
            self.assertEqual(
                parse_number("28 00", allow_internal_spaces=True), 28.0
            )
            self.assertEqual(
                parse_number("176 51", allow_internal_spaces=True), 176.51
            )
        with patch.dict(
            os.environ, {"STOCK_PARSE_PEEL_TRAILING_EXPIRY": "false"}, clear=False
        ):
            self.assertIsNone(parse_number("81.56 01-Nov-28"))

    def test_two_row_header(self):
        cells = [
            {"text": "Opening", "x_center": None, "col_index": 0, "subheader_text": "Qty"},
            {"text": "Opening", "x_center": None, "col_index": 1, "subheader_text": "Value"},
            {"text": "Purchase", "x_center": None, "col_index": 2, "subheader_text": "Qty"},
            {"text": "Purchase", "x_center": None, "col_index": 3, "subheader_text": "Value"},
            {"text": "Sale", "x_center": None, "col_index": 4, "subheader_text": "Qty"},
            {"text": "Sale", "x_center": None, "col_index": 5, "subheader_text": "Value"},
            {"text": "Closing", "x_center": None, "col_index": 6, "subheader_text": "Qty"},
            {"text": "Closing", "x_center": None, "col_index": 7, "subheader_text": "Value"},
        ]
        result = resolve_columns(cells)
        self.assertEqual(
            _canons(result),
            [
                "opening_qty",
                "opening_value",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
            ],
        )

    def test_free_neighbour_direction(self):
        after_pur = resolve_columns(
            _cells("Product", "Opening", "Purchase", "Free", "Sale", "Closing")
        )
        self.assertEqual(after_pur["columns"][3]["canonical"], "free_in_qty")
        self.assertEqual(after_pur["columns"][3]["reason"], "neighbour")

        after_sale = resolve_columns(
            _cells("Product", "Opening", "Purchase", "Sale", "Free", "Closing")
        )
        self.assertEqual(after_sale["columns"][4]["canonical"], "free_out_qty")

        alone = resolve_columns(_cells("Product", "Opening", "Free", "Closing"))
        self.assertEqual(alone["columns"][2]["canonical"], "ignore")
        self.assertTrue(
            any(e["code"] == "AMBIGUOUS_FREE" for e in alone["errors"])
        )

    def test_rate_not_value_amt_inherits_closing(self):
        result = resolve_columns(
            _cells("Product", "Opening", "Sale", "Rate", "Cls", "Amt")
        )
        canons = _canons(result)
        self.assertEqual(canons[3], "rate")
        self.assertFalse(result["columns"][3]["is_value"])
        self.assertEqual(canons[4], "closing_qty")
        self.assertEqual(canons[5], "closing_value")

    def test_short_in_token_rules(self):
        inward = resolve_columns(
            _cells("Product", "Opening", "Inward", "Sale", "Closing")
        )
        self.assertEqual(inward["columns"][2]["canonical"], "purchase_qty")

        batch = resolve_columns(
            _cells("Product", "Batch No", "Opening", "Sale", "Closing")
        )
        self.assertEqual(batch["columns"][1]["canonical"], "batch")

        # "Min" must not match short alias "in".
        min_col = resolve_columns(
            _cells("Product", "Min", "Opening", "Sale", "Closing")
        )
        self.assertEqual(min_col["columns"][1]["canonical"], "ignore")

    def test_opening_receipt_total_sale_without_closing(self):
        result = resolve_columns(
            _cells("Opening", "Receipt", "Total", "Sale")
        )
        self.assertEqual(
            _canons(result),
            ["opening_qty", "purchase_qty", "total_qty", "sales_qty"],
        )
        self.assertFalse(
            any(e["code"] == "MISSING_CORE_COLUMNS" for e in result["errors"])
        )

    def test_receipt_aliases_and_total_variants(self):
        for label in ("Receipt", "Receipts", "Rcpt", "Recpt", "Received", "Purchase"):
            result = resolve_columns(
                _cells("Opening", label, "Sale", "Closing")
            )
            self.assertEqual(
                result["columns"][1]["canonical"],
                "purchase_qty",
                msg=label,
            )
        for label in ("Total", "Tot", "Total Qty", "Op+Rec"):
            result = resolve_columns(
                _cells("Opening", "Receipt", label, "Sale")
            )
            self.assertEqual(
                result["columns"][2]["canonical"],
                "total_qty",
                msg=label,
            )

    def test_ostk_purc_tot_sale_qoh_value_age(self):
        """Profitmaker Stock & Sales: O.Stk / Purc / Tot / Sale / Qoh / Value / Age."""
        with patch.dict("os.environ", {"STOCK_HEADER_IGNORE_NON_QTY": "true"}):
            result = resolve_columns(
                _cells(
                    "Product Name",
                    "Packing",
                    "O.Stk",
                    "Purc",
                    "Tot",
                    "Sale",
                    "Qoh",
                    "Value",
                    "Age",
                )
            )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "pack",
                "opening_qty",
                "purchase_qty",
                "total_qty",
                "sales_qty",
                "closing_qty",
                "closing_value",
                "ignore",
            ],
        )
        self.assertEqual(result["columns"][7]["reason"], "inherit_left_qty")
        out = assign_cells(
            [
                {"col_index": 0, "text": "BONNISAN DROPS"},
                {"col_index": 1, "text": "30ML"},
                {"col_index": 2, "text": "50"},
                {"col_index": 3, "text": "150"},
                {"col_index": 4, "text": "200"},
                {"col_index": 5, "text": "39"},
                {"col_index": 6, "text": "161"},
                {"col_index": 7, "text": "10668.09"},
                {"col_index": 8, "text": "3"},
            ],
            result["columns"],
        )
        self.assertEqual(out["fields"]["product_name"], "BONNISAN DROPS")
        self.assertEqual(out["fields"]["opening_qty"], "50")
        self.assertEqual(out["fields"]["purchase_qty"], "150")
        self.assertEqual(out["fields"]["total_qty"], "200")
        self.assertEqual(out["fields"]["sales_qty"], "39")
        self.assertEqual(out["fields"]["closing_qty"], "161")
        self.assertEqual(out["fields"]["closing_value"], "10668.09")

    def test_no_sales_return_without_return_header(self):
        result = resolve_columns(
            _cells("Opening", "Receipt", "Total", "Sale")
        )
        self.assertNotIn("sales_return_qty", _canons(result))

    def test_non_qty_column_before_opening_is_ignored_when_flagged(self):
        with patch.dict("os.environ", {"STOCK_HEADER_IGNORE_NON_QTY": "true"}):
            result = resolve_columns(
                _cells("Product", "NRV", "Opening", "Purchase", "Sale", "Closing")
            )
            self.assertEqual(
                _canons(result),
                [
                    "product_name",
                    "ignore",
                    "opening_qty",
                    "purchase_qty",
                    "sales_qty",
                    "closing_qty",
                ],
            )

            out = assign_cells(
                [
                    {"col_index": 0, "text": "LIV 52"},
                    {"col_index": 1, "text": "123.45"},
                    {"col_index": 2, "text": "8"},
                    {"col_index": 3, "text": "2"},
                    {"col_index": 4, "text": "3"},
                    {"col_index": 5, "text": "7"},
                ],
                result["columns"],
            )
            self.assertEqual(out["fields"]["product_name"], "LIV 52")
            self.assertEqual(out["fields"]["opening_qty"], "8")
            self.assertEqual(out["fields"]["purchase_qty"], "2")
            self.assertEqual(out["fields"]["sales_qty"], "3")
            self.assertEqual(out["fields"]["closing_qty"], "7")
            self.assertNotIn("nrv", out["fields"])

    def test_glued_opening_sto_value_maps_to_opening_qty_when_flagged(self):
        """Vision glues Opening stock + Value; qty must not land in opening_value."""
        with patch.dict("os.environ", {"STOCK_HEADER_IGNORE_NON_QTY": "true"}):
            result = resolve_columns(
                _cells(
                    "Product",
                    "NRV",
                    "Opening sto Value",
                    "Primary sale Value",
                    "Secondary s Value",
                    "Closing stoc Value",
                    "Value",
                )
            )
            by_idx = {c["col_index"]: c["canonical"] for c in result["columns"]}
            self.assertEqual(by_idx[2], "opening_qty")
            self.assertEqual(by_idx[5], "closing_qty")
            self.assertEqual(by_idx[6], "closing_value")
            self.assertNotEqual(by_idx[2], "opening_value")

            # Exact Opening Value still stays a value column.
            classic = resolve_columns(
                _cells("Product", "Opening Value", "Purchase Qty", "Sales Qty", "Closing Qty")
            )
            self.assertEqual(_canons(classic)[1], "opening_value")

    def test_multi_stock_first_opening_last_closing_when_flagged(self):
        """Vision flattens OPENING/CLOSING STOCK into bare STOCK repeats."""
        headers = (
            "ITEM DESCRIPTION",
            "STOCK",
            "PURCHASE",
            "S/R",
            "REPL/",
            "TOTAL",
            "SALES",
            "QTY.",
            "FREE",
            "STOCK",
            "P/R",
            "REPL/",
            "STOCK",
        )
        with patch.dict("os.environ", {"STOCK_HEADER_MULTI_STOCK": "false"}, clear=False):
            off = resolve_columns(_cells(*headers))
            off_by = {c["col_index"]: c["canonical"] for c in off["columns"]}
            self.assertEqual(off_by[1], "closing_qty")
            self.assertEqual(off_by[12], "ignore")

        with patch.dict("os.environ", {"STOCK_HEADER_MULTI_STOCK": "true"}, clear=False):
            on = resolve_columns(_cells(*headers))
            by = {c["col_index"]: c for c in on["columns"]}
            self.assertEqual(by[1]["canonical"], "opening_qty")
            self.assertEqual(by[1]["reason"], "multi_stock_opening")
            self.assertEqual(by[12]["canonical"], "closing_qty")
            self.assertEqual(by[12]["reason"], "multi_stock_closing")
            self.assertEqual(by[9]["canonical"], "ignore")
            self.assertEqual(by[6]["canonical"], "ignore")  # SALES section label
            self.assertEqual(by[7]["canonical"], "sales_qty")
            self.assertEqual(by[2]["canonical"], "purchase_qty")
            self.assertEqual(by[8]["canonical"], "free_out_qty")

            # AACTARIL-style identity: open 53, sale 19, free 2, close 32.
            assigned = assign_cells(
                [
                    {"col_index": 0, "text": "AACTARIL SOAP 750M"},
                    {"col_index": 1, "text": "53"},
                    {"col_index": 2, "text": "0"},
                    {"col_index": 3, "text": "0"},
                    {"col_index": 4, "text": "0"},
                    {"col_index": 5, "text": "0"},
                    {"col_index": 6, "text": "53"},
                    {"col_index": 7, "text": "19"},
                    {"col_index": 8, "text": "2"},
                    {"col_index": 9, "text": "0"},
                    {"col_index": 10, "text": "0"},
                    {"col_index": 11, "text": "0"},
                    {"col_index": 12, "text": "32"},
                ],
                on["columns"],
            )
            fields = assigned["fields"]
            self.assertEqual(fields["opening_qty"], "53")
            self.assertEqual(fields["purchase_qty"], "0")
            self.assertEqual(fields["sales_qty"], "19")
            self.assertEqual(fields["free_out_qty"], "2")
            self.assertEqual(fields["closing_qty"], "32")

    def test_group_wise_sales_sequence_maps_sales_qty_not_first_sales(self):
        """Repeated bare Sales headers: Sales Qty is before Cl.Stock, not first Sales."""
        headers = (
            "Product Name",
            "Strength",
            "Op.",
            "Purchase",
            "Free",
            "Purchase",
            "Purchase",
            "Sales",
            "Sales",
            "Sales",
            "Sales",
            "Cl.Stock",
        )
        with patch.dict(
            "os.environ", {"STOCK_HEADER_GROUP_WISE_SEQUENCE": "false"}, clear=False
        ):
            off = resolve_columns(_cells(*headers))
            off_by = {c["col_index"]: c["canonical"] for c in off["columns"]}
            self.assertEqual(off_by[1], "pack")  # Strength alias always on
            self.assertEqual(off_by[7], "sales_qty")  # first Sales kept
            self.assertEqual(off_by[9], "ignore")

        with patch.dict(
            "os.environ", {"STOCK_HEADER_GROUP_WISE_SEQUENCE": "true"}, clear=False
        ):
            on = resolve_columns(_cells(*headers))
            by = {c["col_index"]: c for c in on["columns"]}
            self.assertEqual(by[1]["canonical"], "pack")
            self.assertEqual(by[2]["canonical"], "opening_qty")
            self.assertEqual(by[3]["canonical"], "purchase_qty")
            self.assertEqual(by[4]["canonical"], "free_in_qty")
            self.assertEqual(by[5]["canonical"], "purchase_return_qty")
            self.assertEqual(by[7]["canonical"], "sales_return_qty")
            self.assertEqual(by[9]["canonical"], "sales_qty")
            self.assertEqual(by[10]["canonical"], "free_out_qty")
            self.assertEqual(by[11]["canonical"], "closing_qty")
            self.assertTrue(
                any(
                    e.get("code") == "GROUP_WISE_SALES_SEQUENCE"
                    for e in on["errors"]
                    if isinstance(e, dict)
                )
            )

            hair = assign_cells(
                [
                    {"col_index": 0, "text": "HAIR ZONE SOLUTION"},
                    {"col_index": 1, "text": "60'S"},
                    {"col_index": 2, "text": "53"},
                    {"col_index": 3, "text": "0"},
                    {"col_index": 4, "text": "0"},
                    {"col_index": 5, "text": "0"},
                    {"col_index": 6, "text": "0"},
                    {"col_index": 7, "text": "0"},
                    {"col_index": 8, "text": "0"},
                    {"col_index": 9, "text": "3"},
                    {"col_index": 10, "text": "0"},
                    {"col_index": 11, "text": "50"},
                ],
                on["columns"],
            )["fields"]
            self.assertEqual(hair["opening_qty"], "53")
            self.assertEqual(hair["sales_qty"], "3")
            self.assertEqual(hair["closing_qty"], "50")
            self.assertEqual(hair["pack"], "60'S")

    def test_exactly_three_sales_headers_map_qty_free_value(self):
        """RioSaathi Sales|Sales|Sales is qty, free, value. A fourth Sales is not."""
        out = resolve_columns(_cells("Product", "Sales", "Sales", "Sales", "Closing"))
        by = {c["col_index"]: c["canonical"] for c in out["columns"]}
        self.assertEqual(by[1], "sales_qty")
        self.assertEqual(by[2], "free_out_qty")
        self.assertEqual(by[3], "sales_value")


class AssignCellsTests(unittest.TestCase):
    def _qty_columns(self, centers):
        labels = [
            ("product_name", "Product"),
            ("opening_qty", "Opening"),
            ("purchase_qty", "Purchase"),
            ("sales_qty", "Issue"),
            ("closing_qty", "Closing"),
        ]
        cols = []
        for i, ((canon, text), x) in enumerate(zip(labels, centers)):
            cols.append(
                {
                    "col_index": i,
                    "header_text": text,
                    "canonical": canon,
                    "confidence": 0.9,
                    "is_value": False,
                    "reason": "test",
                    "x_center": x,
                }
            )
        return cols

    def test_missing_issue_does_not_shift(self):
        # Marg-style: ISSUE token missing — sales_qty None, closing stays correct.
        columns = resolve_columns(
            _cells("Product", "Opening", "Receive", "Issue", "Closing")
        )["columns"]
        # Cell-index tokens: skip issue col (index 3).
        tokens = [
            {"col_index": 0, "text": "LIV 52"},
            {"col_index": 1, "text": "10"},
            {"col_index": 2, "text": "5"},
            {"col_index": 4, "text": "12"},
        ]
        out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["product_name"], "LIV 52")
        self.assertEqual(out["fields"]["opening_qty"], "10")
        self.assertEqual(out["fields"]["purchase_qty"], "5")
        self.assertIsNone(out["fields"]["sales_qty"])
        self.assertEqual(out["fields"]["closing_qty"], "12")

    def test_equidistant_ambiguous(self):
        columns = self._qty_columns([0, 100, 200, 300, 400])
        # Midway between opening (100) and purchase (200) => x=150.
        tokens = [
            {"x": 0, "text": "NAME"},
            {"x": 150, "text": "7"},
            {"x": 400, "text": "9"},
        ]
        out = assign_cells(tokens, columns)
        self.assertTrue(any(e["code"] == "AMBIGUOUS_CELL" for e in out["errors"]))
        self.assertIsNone(out["fields"]["opening_qty"])
        self.assertIsNone(out["fields"]["purchase_qty"])
        self.assertEqual(out["fields"]["closing_qty"], "9")

    def test_cell_collision(self):
        # Two whole qty tokens in an opening band: RIGHTMOST_IN_BAND keeps the
        # rightmost printed qty (PTR rate bleed / dual-token bands). Do not
        # blank the column with CELL_COLLISION — that drops a readable qty.
        columns = self._qty_columns([0, 100, 200, 300, 400])
        tokens = [
            {"x": 100, "text": "1"},
            {"x": 105, "text": "2"},
            {"x": 400, "text": "9"},
        ]
        out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["opening_qty"], "2")
        self.assertEqual(out["fields"]["closing_qty"], "9")
        self.assertFalse(any(e["code"] == "CELL_COLLISION" for e in out["errors"]))

    def test_cell_collision_non_qty_still_errors(self):
        """Non-qty columns still emit CELL_COLLISION when two tokens collide."""
        columns = [
            {
                "canonical": "product_name",
                "x_center": 0,
                "col_index": 0,
                "is_value": False,
                "group": "product",
            },
            {
                "canonical": "opening_value",
                "x_center": 100,
                "col_index": 1,
                "is_value": True,
                "group": "opening",
            },
            {
                "canonical": "closing_qty",
                "x_center": 400,
                "col_index": 2,
                "is_value": False,
                "group": "closing",
            },
        ]
        tokens = [
            {"x": 100, "text": "10.5"},
            {"x": 105, "text": "20.5"},
            {"x": 400, "text": "9"},
        ]
        out = assign_cells(tokens, columns)
        self.assertTrue(any(e["code"] == "CELL_COLLISION" for e in out["errors"]))
        self.assertIsNone(out["fields"]["opening_value"])

    def test_pack_token_in_opening_band_does_not_null_qty(self):
        columns = self._qty_columns([15, 119, 157, 295, 374])
        tokens = [
            {"x": 15, "text": "BONNISAN"},
            {"x": 48, "text": "DROPS"},
            {"x": 86, "text": "30ML"},
            {"x": 125, "text": "13"},
            {"x": 183, "text": "0"},
            {"x": 307, "text": "0"},
            {"x": 396, "text": "13"},
        ]
        out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["opening_qty"], "13")
        self.assertEqual(out["fields"]["pack"], "30ML")
        self.assertFalse(any(e["code"] == "CELL_COLLISION" for e in out["errors"]))

    def test_truncated_pack_fragment_does_not_null_opening_qty(self):
        columns = self._qty_columns([0.267, 0.383, 0.500, 0.618, 0.734])
        tokens = [
            {"x": 0.221, "text": "OPTHACARE"},
            {"x": 0.278, "text": "EYE"},
            {"x": 0.314, "text": "DROP"},
            {"x": 0.349, "text": "10M"},
            {"x": 0.395, "text": "444"},
            {"x": 0.514, "text": "0"},
            {"x": 0.632, "text": "156"},
            {"x": 0.746, "text": "288"},
        ]
        out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["opening_qty"], "444")
        self.assertEqual(out["fields"]["sales_qty"], "156")
        self.assertEqual(out["fields"]["closing_qty"], "288")
        self.assertFalse(any(e["code"] == "CELL_COLLISION" for e in out["errors"]))


class ParseNumberTests(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(parse_number("1,23,456.00"), 123456.0)
        self.assertEqual(parse_number("(123)"), -123.0)
        self.assertEqual(parse_number("123-"), -123.0)
        self.assertIsNone(parse_number("--"))
        self.assertIsNone(parse_number("-"))
        self.assertIsNone(parse_number(""))
        self.assertIsNone(parse_number("nil"))
        self.assertEqual(parse_number("0"), 0.0)
        self.assertEqual(parse_number("0.00"), 0.0)
        self.assertIsNone(parse_number("1 234"))
        self.assertEqual(parse_number("1 234", allow_internal_spaces=True), 1234.0)
        self.assertIsNone(parse_number("abc"))


class NormalizeTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_header("Op.Bal."), "op bal")
        self.assertEqual(normalize_header("Exp/Dmg"), "exp dmg")
        self.assertEqual(normalize_header("Stock-Value"), "stock value")
        # SALE+FREE must not collapse into free-out alias "sale free".
        self.assertEqual(normalize_header("SALE+FREE"), "sale plus free")
        self.assertEqual(normalize_header("** CL. STCK **"), "cl stck")


class OpenBalCloseBalBillAmtTests(unittest.TestCase):
    """OpenBalQty must not become closing via infix 'bal qty'; Amt cols are values."""

    _HDR = (
        "ITEM NAME",
        "OpenBalQty",
        "PurchBillQty",
        "PurchBillAmt",
        "Sales BillQty",
        "Sales BillAmt",
        "CloseBalQty",
        "ClosingBal tQty",
        "atestSales Rate",
    )

    def test_openbalqty_is_opening_not_closing(self):
        cols = resolve_columns(_cells(*self._HDR))["columns"]
        by_text = {c["header_text"]: c["canonical"] for c in cols}
        self.assertEqual(by_text["OpenBalQty"], "opening_qty")
        self.assertEqual(by_text["CloseBalQty"], "closing_qty")
        self.assertEqual(by_text["PurchBillAmt"], "purchase_value")
        self.assertEqual(by_text["Sales BillAmt"], "sales_value")
        self.assertEqual(by_text["ClosingBal tQty"], "closing_value")
        self.assertEqual(
            _canons(resolve_columns(_cells(*self._HDR))),
            [
                "product_name",
                "opening_qty",
                "purchase_qty",
                "purchase_value",
                "sales_qty",
                "sales_value",
                "closing_qty",
                "closing_value",
                "rate",
            ],
        )

    def test_assign_cells_maps_open_sale_close(self):
        resolved = resolve_columns(_cells(*self._HDR))
        # BONNISAN DROPS: open 58, sale 6, close 52, sale amt 447.96, close amt 3882.32
        tokens = [
            {"col_index": 0, "text": "BONNISAN DROPS"},
            {"col_index": 1, "text": "58.000"},
            {"col_index": 4, "text": "6.000"},
            {"col_index": 5, "text": "447.96"},
            {"col_index": 6, "text": "52.000"},
            {"col_index": 7, "text": "3882.320"},
        ]
        out = assign_cells(tokens, resolved["columns"])
        fields = out["fields"]
        self.assertEqual(fields["product_name"], "BONNISAN DROPS")
        self.assertEqual(fields["opening_qty"], "58.000")
        self.assertEqual(fields["sales_qty"], "6.000")
        self.assertEqual(fields["closing_qty"], "52.000")
        self.assertEqual(fields["sales_value"], "447.96")
        self.assertEqual(fields["closing_value"], "3882.320")
        self.assertIsNone(fields.get("purchase_qty"))


class MedicaInOtFreeInTests(unittest.TestCase):
    _HDR = ("OPSTK", "PURCH", "SALE", "SALE VAL", "IN/OT", "STOCK", "STK VAL")

    def test_flag_off_in_ot_ignored(self):
        with patch.dict("os.environ", {"STOCK_MEDICA_IN_OT_AS_FREE_IN": "false"}):
            cols = resolve_columns(_cells(*self._HDR))["columns"]
        self.assertEqual(cols[4]["canonical"], "ignore")
        self.assertEqual(cols[4]["reason"], "medica_in_ot")

    def test_flag_on_in_ot_is_free_in_and_stock_is_closing(self):
        with patch.dict("os.environ", {"STOCK_MEDICA_IN_OT_AS_FREE_IN": "true"}):
            for in_ot in ("IN/OT", "IN/OUT", "INOT"):
                hdr = list(self._HDR)
                hdr[4] = in_ot
                cols = resolve_columns(_cells(*hdr))["columns"]
                self.assertEqual(cols[4]["canonical"], "free_in_qty")
                self.assertEqual(cols[4]["reason"], "medica_in_ot")
                self.assertEqual(cols[5]["canonical"], "closing_qty")

    def test_flag_on_glued_in_ot_stock_stays_closing(self):
        hdr = list(self._HDR[:4]) + ["INOTSTOCK", "STK VAL"]
        with patch.dict("os.environ", {"STOCK_MEDICA_IN_OT_AS_FREE_IN": "true"}):
            cols = resolve_columns(_cells(*hdr))["columns"]
        self.assertEqual(cols[4]["canonical"], "closing_qty")
        self.assertIn("medica_in_ot_glued", cols[4]["reason"])


class OpeningObSlashTests(unittest.TestCase):
    def test_ob_slash_is_opening_not_unknown(self):
        cols = resolve_columns(
            _cells(
                "SNo",
                "Item",
                "MRP",
                "O/B",
                "Receipts",
                "Issues",
                "Balance",
                "Sales Value",
                "Stock Value",
            )
        )["columns"]
        by_header = {c["header_text"]: c["canonical"] for c in cols}
        self.assertEqual(by_header["O/B"], "opening_qty")
        self.assertEqual(by_header["Receipts"], "purchase_qty")
        self.assertEqual(by_header["Issues"], "sales_qty")
        self.assertEqual(by_header["Balance"], "closing_qty")
        self.assertEqual(by_header["Sales Value"], "sales_value")
        self.assertEqual(by_header["Stock Value"], "closing_value")
        self.assertEqual(by_header["SNo"], "ignore")
class TrailingSalesClosingMoneyTests(unittest.TestCase):
    def _value_columns(self):
        labels = [
            ("product_name", 0.05),
            ("closing_qty", 0.55),
            ("sales_value", 0.70),
            ("closing_value", 0.82),
            ("order_qty", 0.92),
        ]
        return [
            {
                "col_index": i,
                "header_text": canon,
                "canonical": canon,
                "confidence": 0.9,
                "is_value": canon.endswith("value"),
                "reason": "test",
                "x_center": x,
            }
            for i, (canon, x) in enumerate(labels)
        ]

    def test_two_trailing_money_overwrite_band_swap(self):
        columns = self._value_columns()
        # Nearest-band would put 762.15 on sales and 9092.28 on order; pair
        # assign must force left→sales_value, right→closing_value.
        tokens = [
            {"x": 0.05, "text": "LIV 52 DS SYP"},
            {"x": 0.55, "text": "144"},
            {"x": 0.68, "text": "762.15"},
            {"x": 0.84, "text": "9092.28"},
        ]
        with patch.dict(
            "os.environ",
            {"STOCK_HEADER_TRAILING_SALES_CLOSING_MONEY": "true"},
        ):
            out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["sales_value"], "762.15")
        self.assertEqual(out["fields"]["closing_value"], "9092.28")
        self.assertIsNone(out["fields"].get("order_qty"))

    def test_pack_collision_keeps_unit_token(self):
        columns = [
            {
                "col_index": 0,
                "header_text": "Product",
                "canonical": "product_name",
                "confidence": 0.9,
                "is_value": False,
                "reason": "test",
                "x_center": 0.1,
            },
            {
                "col_index": 1,
                "header_text": "Pack",
                "canonical": "pack",
                "confidence": 0.9,
                "is_value": False,
                "reason": "test",
                "x_center": 0.3,
            },
            {
                "col_index": 2,
                "header_text": "Opening",
                "canonical": "opening_qty",
                "confidence": 0.9,
                "is_value": False,
                "reason": "test",
                "x_center": 0.5,
            },
        ]
        tokens = [
            {"x": 0.1, "text": "EVECARE FORTE LIQ"},
            {"x": 0.28, "text": "60`S"},
            {"x": 0.32, "text": "60`S"},
            {"x": 0.5, "text": "10"},
        ]
        out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["pack"], "60`S")
        self.assertFalse(any(e["code"] == "CELL_COLLISION" for e in out["errors"]))

    def test_pack_band_joins_split_count_and_unit(self):
        """'1' + 'JAR' in the packing band is one pack, not a qty fragment."""
        columns = [
            {
                "col_index": 0,
                "header_text": "Particular",
                "canonical": "product_name",
                "confidence": 0.9,
                "is_value": False,
                "reason": "test",
                "x_center": 0.07,
            },
            {
                "col_index": 1,
                "header_text": "Packing",
                "canonical": "pack",
                "confidence": 0.9,
                "is_value": False,
                "reason": "test",
                "x_center": 0.28,
            },
            {
                "col_index": 2,
                "header_text": "Op.Qnt.",
                "canonical": "opening_qty",
                "confidence": 0.9,
                "is_value": False,
                "reason": "test",
                "x_center": 0.40,
            },
        ]
        tokens = [
            {"x": 0.05, "text": "KOFLET LOZENGE"},
            {"x": 0.255, "text": "1"},
            {"x": 0.276, "text": "JAR"},
        ]
        out = assign_cells(tokens, columns)
        self.assertEqual(out["fields"]["pack"], "1 JAR")
        self.assertIsNone(out["fields"].get("opening_qty"))
        ml = assign_cells(
            [
                {"x": 0.05, "text": "TALEKT SYRUP"},
                {"x": 0.25, "text": "120"},
                {"x": 0.276, "text": "ML"},
            ],
            columns,
        )
        self.assertEqual(ml["fields"]["pack"], "120 ML")
        self.assertIsNone(ml["fields"].get("opening_qty"))


class OpeingStockLmsSalesQtyLayoutTests(unittest.TestCase):
    """Opeing Stock | … | L.M.S. | Purc. Retrun | SALES QTY | SALES Free | Closing.

    Printed typos (Opeing / Retrun) and Vision-truncated Sales/Purc./SALES
    headers must still map opening / sales_return / purchase_return /
    sales_qty / free_out — never drop opening or park SALES QTY under Purc.
    """

    def test_opeing_stock_and_retrun_aliases(self):
        result = resolve_columns(
            _cells(
                "PRODUCT NAME & PACKING",
                "RATE",
                "Opeing Stock",
                "Purchase QTY.",
                "Sales Return",
                "L.M.S. QTY",
                "Purc. Retrun",
                "SALES QTY.",
                "SALES Free",
                "Closing QTY",
            )
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "rate",
                "opening_qty",
                "purchase_qty",
                "sales_return_qty",
                "lms",
                "purchase_return_qty",
                "sales_qty",
                "free_out_qty",
                "closing_qty",
            ],
        )

    def test_truncated_sales_purc_sales_around_lms(self):
        result = resolve_columns(
            _cells(
                "PRODUCT NAME & PACKING",
                "RATE",
                "Opeing",
                "Purchase",
                "Sales",
                "L.M.S.",
                "Purc.",
                "SALES",
                "SALES",
                "Closing",
            )
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "rate",
                "opening_qty",
                "purchase_qty",
                "sales_return_qty",
                "lms",
                "purchase_return_qty",
                "sales_qty",
                "free_out_qty",
                "closing_qty",
            ],
        )
        by_idx = {c["col_index"]: c for c in result["columns"]}
        self.assertEqual(by_idx[4]["canonical"], "sales_return_qty")
        self.assertEqual(by_idx[6]["canonical"], "purchase_return_qty")
        self.assertEqual(by_idx[7]["canonical"], "sales_qty")
        self.assertEqual(by_idx[8]["canonical"], "free_out_qty")


class SalePlusFreeOrderValueLayoutTests(unittest.TestCase):
    """PRODUCT NAME & PACKING | RATE | OPNG | … | SALE+FREE | … | ORDER VALUE.

    SALE+FREE is period sales_qty (not free_out). ORDER VALUE after CL STCK is
    printed closing stock money (rate×closing) — never sales_value.
    """

    _HDR = (
        "PRODUCT NAME & PACKING",
        "RATE",
        "OPNG",
        "PURCHASE",
        "Rtn",
        "L.M.S.",
        "SALE+FREE",
        "PURC Rtn",
        "CL STCK",
        "ORDER VALUE",
        "ORDER QTY",
    )

    def test_headers_map_sale_plus_free_and_order_value(self):
        result = resolve_columns(_cells(*self._HDR))
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "rate",
                "opening_qty",
                "purchase_qty",
                "sales_return_qty",
                "lms",
                "sales_qty",
                "purchase_return_qty",
                "closing_qty",
                "closing_value",
                "order_qty",
            ],
        )
        by = {c["header_text"]: c for c in result["columns"]}
        self.assertEqual(by["SALE+FREE"]["canonical"], "sales_qty")
        self.assertEqual(by["ORDER VALUE"]["canonical"], "closing_value")
        self.assertEqual(by["ORDER VALUE"]["reason"], "order_value_after_closing")
        self.assertNotIn("sales_value", _canons(result))

    def test_assign_keeps_sale_qty_and_closing_money(self):
        cols = resolve_columns(_cells(*self._HDR))["columns"]
        row = [
            {"col_index": 0, "text": "INTIMA WASH 100ML"},
            {"col_index": 1, "text": "106.04"},
            {"col_index": 2, "text": "23"},
            {"col_index": 3, "text": "0"},
            {"col_index": 4, "text": "0"},
            {"col_index": 5, "text": "0"},
            {"col_index": 6, "text": "3"},
            {"col_index": 7, "text": "0"},
            {"col_index": 8, "text": "20"},
            {"col_index": 9, "text": "2120.80"},
            {"col_index": 10, "text": ""},
        ]
        fields = assign_cells(row, cols)["fields"]
        self.assertEqual(fields["sales_qty"], "3")
        self.assertEqual(fields["closing_qty"], "20")
        self.assertEqual(fields["closing_value"], "2120.80")
        self.assertEqual(fields["opening_qty"], "23")
        self.assertEqual(fields["lms"], "0")
        # No printed sales_value column on this layout.
        self.assertTrue(
            "sales_value" not in fields or fields.get("sales_value") in (None, "")
        )

    def test_plain_sale_free_still_free_out(self):
        result = resolve_columns(
            _cells("ITEM", "OPENING", "SALE", "Sale Free", "CLOSING", "SALE VALUE")
        )
        self.assertEqual(
            _canons(result),
            [
                "product_name",
                "opening_qty",
                "sales_qty",
                "free_out_qty",
                "closing_qty",
                "sales_value",
            ],
        )


if __name__ == "__main__":
    unittest.main()
