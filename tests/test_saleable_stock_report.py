"""Saleable Stock Report Particular | Opn | Rec | Issue | Bal PDF."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from services.sales_statement_extractor import (
    _is_saleable_stock_report_text,
    _parse_saleable_stock_report,
    _saleable_parse_qty_cell,
    _saleable_amt_pair_layout,
    _saleable_expand_metric_token,
    _saleable_image_ocr_usable,
    _saleable_match_row,
    extract_sales_statement,
)


FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "0000720977_2026_08_ZL_07_223_05092026080848.pdf"
)

HEADER = (
    "PARAS MEDICOS\n"
    "(From 01/08/2026 To 31/08/2026)\n"
    "Saleable Stock Report\n"
    "Particular | | Opn | Rec | Issue | Bal\n"
)

OTHER = (
    "GANESH AGENCY\n"
    "Stock Statment : HIMALAYA ZEAL\n"
    "Code  Item Description  Packing  Opening Purchase  Sales  Closing\n"
)


class TestSaleableStockReportDetection(unittest.TestCase):
    def test_detects_layout_from_headers_not_filename(self):
        self.assertTrue(_is_saleable_stock_report_text(HEADER))
        self.assertFalse(_is_saleable_stock_report_text(OTHER))
        self.assertFalse(_is_saleable_stock_report_text("Product Stock Report"))
        self.assertFalse(_is_saleable_stock_report_text(""))

    def test_grand_total_is_not_a_product_line(self):
        """Printed Grand Total qty/value rows stay in totals, never line_items."""
        text = (
            HEADER
            + "AACTARIL SOAP             |75 GM  | |      21.00|         —|       5.00|      16.00\n"
            + "Grand Total               |       | |    7092.00|     591.00|    2665.00|    5018.00\n"
            + "                          |       |A|  176496.51|    7435.70|   39498.46|  663700.61\n"
        )
        result = _parse_saleable_stock_report(text, "rad3DF82.pdf", "pdf")
        self.assertIsNotNone(result)
        names = [str(i.get("product_name") or "").upper() for i in result["line_items"]]
        self.assertEqual(names, ["AACTARIL SOAP"])
        self.assertFalse(any("TOTAL" in n for n in names))
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "saleable_stock_report")
        self.assertEqual(extra.get("total_row_source"), "saleable_grand_total")
        self.assertEqual(extra.get("opening_qty"), 7092.0)
        self.assertEqual(extra.get("receipts_qty"), 591.0)
        self.assertEqual(extra.get("sales_qty"), 2665.0)
        self.assertEqual(extra.get("closing_qty"), 5018.0)
        self.assertEqual(extra.get("opening_value"), 176496.51)
        self.assertEqual(extra.get("receipts_value"), 7435.70)
        self.assertEqual(extra.get("printed_sales_value"), 39498.46)
        self.assertEqual(extra.get("printed_closing_value"), 663700.61)
        self.assertTrue(extra.get("has_printed_sales_value"))
        self.assertTrue(extra.get("footer_financial_complete"))
        self.assertTrue(extra.get("qty_only"))
        self.assertEqual(result["totals"].get("sales_value"), 39498.46)
        self.assertEqual(result["totals"].get("closing_value"), 663700.61)

    def test_medical_store_letterhead_and_printed_negative_qty(self):
        """Singular STORE letterhead + printed -10 stay native (no Gemini wipe)."""
        from services.extraction_quality import evaluate_extraction_quality
        from services.stock_reconciliation import apply_printed_financial_validation

        text = (
            "SHYAM MEDICAL STORE\n"
            "DADWA BAZAR\n"
            "(From 01/10/2026 To 31/10/2026)\n"
            "Saleable Stock Report\n"
            "Particular |Packing| |        Opn|        Rec|      Issue|        Bal\n"
            "GASEX SYP                 |200 ML | |      16.00|     224.00|     175.00|      65.00\n"
            "KOFLET EX SYP             |100 ML | |     -10.00|         ——|         ——|     -10.00\n"
            "KOFLET H LOZENGES         |       | |         ——|         ——|         ——|         ——\n"
            "Grand Total               |       | |    1240.00|    2096.00|    2212.00|    1124.00\n"
            "                          |       |A|  136356.10|  282494.29|  300113.08|  137504.02\n"
        )
        result = _parse_saleable_stock_report(text, "radB3C73.pdf", "pdf")
        self.assertIsNotNone(result)
        self.assertEqual(result.get("stockist_name"), "SHYAM MEDICAL STORE")
        by_name = {
            str(i.get("product_name") or "").upper(): i for i in result["line_items"]
        }
        koflet = by_name["KOFLET EX SYP"]
        self.assertEqual(koflet["opening_qty"], -10.0)
        self.assertEqual(koflet["closing_qty"], -10.0)
        # All-dash SKUs stay products (not grey category banners).
        self.assertIn("KOFLET H LOZENGES", by_name)
        self.assertEqual(by_name["KOFLET H LOZENGES"]["opening_qty"], 0.0)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertTrue(extra.get("has_printed_sales_value"))
        self.assertTrue(extra.get("footer_financial_complete"))
        self.assertEqual(extra.get("closing_qty"), 1124.0)
        apply_printed_financial_validation(result)
        quality = evaluate_extraction_quality(result)
        self.assertFalse(quality.get("should_fallback"))
        self.assertNotIn("missing_footer_financials", quality.get("reasons") or [])

    def test_1x_pack_and_amount_are_not_opening_or_closing_qty(self):
        text = (
            HEADER
            + "SHIGRU TAB 60TAB-HIMALAY 1 26 0 0 0 26 2852.64\n"
            + "TULASI TAB 60TAB-HIMALAY 1 23 0 2 0 21 1854.12\n"
        )
        result = _parse_saleable_stock_report(text, "rad111EC.pdf", "pdf")
        self.assertIsNotNone(result)
        by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in result["line_items"]
        }
        shigru = next(item for key, item in by_name.items() if "SHIGRU" in key)
        self.assertEqual(shigru["opening_qty"], 26.0)
        self.assertEqual(shigru["receipts_qty"], 0.0)
        self.assertEqual(shigru["sales_qty"], 0.0)
        self.assertEqual(shigru["closing_qty"], 26.0)
        self.assertNotEqual(shigru["closing_qty"], 2852.64)
        self.assertNotEqual(shigru["opening_qty"], 1.0)
        tulasi = next(item for key, item in by_name.items() if "TULASI" in key)
        self.assertEqual(tulasi["opening_qty"], 23.0)
        self.assertEqual(tulasi["sales_qty"], 2.0)
        self.assertEqual(tulasi["closing_qty"], 21.0)

    def test_qty_amt_pairs_are_not_shifted_into_qty(self):
        """Opn/Rec/Issue/Bal each print QTY then Amount; Amount is never qty."""
        text = (
            "SARVAHITHA AYURVEDALAYA PVT. LTD.\n"
            "(From 01/09/2026 To 30/09/2026)\n"
            "Saleable Stock Report\n"
            "Particular |Packing| Opn | Opn | Rec | Rec | Issue | Issue | Bal | Bal\n"
            "           |       | (Q+F)| Amt(Q+F)| (Q+F)| Amt | (Q+F)| Amt | (Q+F)| Amt(Q+F)\n"
            "AACTARIL SOAP 75GM-HIMALAY |1 | 84.00| — | 72.00| 5592.97| 63.00| 5253.68| 93.00| 7224.25\n"
            "ALTHEA LOTION 100ML-HIMALAY |1 | 51.00| 164.13| — | — | 7.00| 1245.99| 44.00| 7221.72\n"
            "ARJUNA TAB 60CAPS-HIMALAY |1 | 75.00| 3309.45| 60.00| 13237.83| 67.00| 15864.79| 68.00| 15002.87\n"
            "AMALAKI TAB 60TAB-HIMALAY |1 | 18.00| —— | 60.00| 13237.74| 19.00| 4475.00| 59.00| 13017.11\n"
            "KOFLET-H LOZENGES (ORANGE) 6TAB-HIMALAY |1 | 195.00| 672.00| 160.00| 3072.01| 95.00| 1856.50| 260.00| 4896.01\n"
            "TULASI SYRUP 200ML-HIMALAY |1 | 25.00| 2885.00| — | — | 5.00| 615.22| 20.00| 2308.00\n"
            "LIV 52 SYRUP S.F 100 ML - HIMALAYA |100 ML | 68.00| — | — | — | 5.00| 608.00| 63.00| 7148.61\n"
        )
        result = _parse_saleable_stock_report(text, "rad111EC.pdf", "pdf")
        self.assertIsNotNone(result)
        by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in result["line_items"]
        }
        aactaril = next(item for key, item in by_name.items() if "AACTARIL" in key)
        self.assertEqual(aactaril["opening_qty"], 84.0)
        self.assertEqual(aactaril["receipts_qty"], 72.0)
        self.assertEqual(aactaril["sales_qty"], 63.0)
        self.assertEqual(aactaril["closing_qty"], 93.0)
        self.assertEqual(aactaril["sales_value"], 5253.68)
        self.assertEqual(aactaril["closing_value"], 7224.25)
        self.assertNotEqual(aactaril["opening_qty"], 1.0)
        althea = next(item for key, item in by_name.items() if "ALTHEA" in key)
        self.assertEqual(althea["opening_qty"], 51.0)
        self.assertEqual(althea["receipts_qty"], 0.0)
        self.assertEqual(althea["sales_qty"], 7.0)
        self.assertEqual(althea["closing_qty"], 44.0)
        arjuna = next(item for key, item in by_name.items() if "ARJUNA" in key)
        self.assertEqual(arjuna["opening_qty"], 75.0)
        self.assertEqual(arjuna["receipts_qty"], 60.0)
        self.assertEqual(arjuna["sales_qty"], 67.0)
        self.assertEqual(arjuna["closing_qty"], 68.0)
        amalaki = next(item for key, item in by_name.items() if "AMALAKI" in key)
        self.assertEqual(amalaki["opening_qty"], 18.0)
        self.assertEqual(amalaki["receipts_qty"], 60.0)
        self.assertEqual(amalaki["sales_qty"], 19.0)
        self.assertEqual(amalaki["closing_qty"], 59.0)
        koflet = next(item for key, item in by_name.items() if "KOFLET-H" in key)
        self.assertEqual(koflet["opening_qty"], 195.0)
        self.assertEqual(koflet["receipts_qty"], 160.0)
        self.assertEqual(koflet["sales_qty"], 95.0)
        self.assertEqual(koflet["closing_qty"], 260.0)
        self.assertNotEqual(koflet["opening_qty"], 672.0)
        tulasi = next(item for key, item in by_name.items() if "TULASI SYRUP" in key)
        self.assertEqual(tulasi["opening_qty"], 25.0)
        self.assertEqual(tulasi["receipts_qty"], 0.0)
        self.assertEqual(tulasi["sales_qty"], 5.0)
        self.assertEqual(tulasi["closing_qty"], 20.0)
        self.assertNotEqual(tulasi["receipts_qty"], 2885.0)
        liv = next(item for key, item in by_name.items() if "LIV 52" in key)
        self.assertEqual(liv["packing"], "100 ML")
        self.assertEqual(liv["opening_qty"], 68.0)
        self.assertEqual(liv["receipts_qty"], 0.0)
        self.assertEqual(liv["sales_qty"], 5.0)
        self.assertEqual(liv["closing_qty"], 63.0)


@unittest.skipUnless(FIXTURE.is_file(), "missing Paras Medicos fixture")
class TestSaleableStockReportFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = extract_sales_statement(FIXTURE.read_bytes(), FIXTURE.name)
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}
        cls.by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in cls.result["line_items"]
        }
        cls.names = [
            str(item.get("product_name") or "") for item in cls.result["line_items"]
        ]

    def test_uses_saleable_parser(self):
        self.assertEqual(self.extra.get("extraction_method"), "saleable_stock_report")
        self.assertEqual(len(self.result["line_items"]), 15)
        self.assertEqual(self.result["stockist_name"], "PARAS MEDICOS")
        self.assertIn("HIMALAYA", str(self.result.get("company_name") or "").upper())
        self.assertEqual(self.result["period_from"], "2026-08-01")
        self.assertEqual(self.result["period_to"], "2026-08-31")
        self.assertNotIn("Invoices", self.result)

    def test_date_header_and_totals_are_not_products(self):
        joined = " | ".join(self.names).upper()
        self.assertNotIn("(FROM", joined)
        self.assertNotIn("FROM 01", joined)
        self.assertNotIn("PARTICULAR", joined)
        self.assertNotIn("COMPANY TOTAL", joined)
        self.assertNotIn("FIRM TOTAL", joined)
        self.assertNotIn("GRAND TOTAL", joined)
        self.assertFalse(any(name.strip().startswith("(") for name in self.names))

    def test_sample_rows_qty_not_shifted(self):
        confido = self.by_name["CONFIDO TAB."]
        self.assertEqual(confido["packing"], "1X60 TAB")
        self.assertEqual(confido["opening_qty"], 25.0)
        self.assertEqual(confido["receipts_qty"], 0.0)
        self.assertEqual(confido["sales_qty"], 3.0)
        self.assertEqual(confido["closing_qty"], 22.0)

        gasex = self.by_name["GASEX TAB"]
        self.assertEqual(gasex["packing"], "60 TAB")
        self.assertEqual(gasex["opening_qty"], 54.0)
        self.assertEqual(gasex["sales_qty"], 1.0)
        self.assertEqual(gasex["closing_qty"], 53.0)

        hadjod = self.by_name["HADJOD TAB"]
        self.assertEqual(hadjod["opening_qty"], 23.0)
        self.assertEqual(hadjod["sales_qty"], 6.0)
        self.assertEqual(hadjod["closing_qty"], 17.0)

        liv_rows = [
            item
            for item in self.result["line_items"]
            if str(item.get("product_name") or "").upper() == "LIV.52 SYP"
        ]
        self.assertEqual(len(liv_rows), 2)
        liv200 = next(r for r in liv_rows if r.get("packing") == "200 ML")
        self.assertEqual(liv200["opening_qty"], 303.0)
        self.assertEqual(liv200["receipts_qty"], 1120.0)
        self.assertEqual(liv200["sales_qty"], 307.0)
        self.assertEqual(liv200["closing_qty"], 1116.0)

        bleminor = self.by_name["BLEMINOR ANTIBLCR"]
        self.assertEqual(bleminor["opening_qty"], 15.0)
        self.assertEqual(bleminor["sales_qty"], 0.0)
        self.assertEqual(bleminor["closing_qty"], 15.0)

        tentex = next(
            item
            for item in self.result["line_items"]
            if "TENTEX" in str(item.get("product_name") or "").upper()
        )
        self.assertEqual(tentex["opening_qty"], 54.0)
        self.assertEqual(tentex["sales_qty"], 4.0)
        self.assertEqual(tentex["closing_qty"], 50.0)

    def test_printed_company_totals_not_allocated_to_lines(self):
        extra = self.extra
        self.assertEqual(extra.get("opening_qty"), 942.0)
        self.assertEqual(extra.get("receipts_qty"), 1130.0)
        self.assertEqual(extra.get("sales_qty"), 401.0)
        self.assertEqual(extra.get("closing_qty"), 1671.0)
        self.assertEqual(extra.get("opening_value"), 153640.3)
        self.assertEqual(extra.get("receipts_value"), 202161.3)
        self.assertEqual(extra.get("printed_sales_value"), 68099.63)
        self.assertEqual(extra.get("printed_closing_value"), 285333.70)
        for item in self.result["line_items"]:
            self.assertFalse(item.get("sales_value"))
            self.assertFalse(item.get("closing_value"))


PAIR_HEADER = (
    "PRINCE PHARMA\n"
    "(From 01/09/2026 To 30/09/2026)\n"
    "Saleable Stock Report Of Transactional Item\n"
    "Particular                 |      Opn|      Opn|      Rec|      Rec|      Issue|      Issue|        Bal|        Bal\n"
    "                           |    (Q+F)| Amt(Q+F)|    (Q+F)|      Amt|      (Q+F)|        Amt|      (Q+F)|   Amt(Q+F)\n"
)


class TestSaleableQtyValuePairs(unittest.TestCase):
    """Opn/Rec/Issue/Bal each have a (Q+F) column and a following Amt column."""

    def _parse(self, body: str):
        return _parse_saleable_stock_report(PAIR_HEADER + body, "statement.pdf", "pdf")

    def test_receipt_and_sale_are_qty_columns_not_amounts(self):
        text = (
            "AACTARIL SOAP 75GM         |   201.00| 15194.18|       ——|       ——|      10.00|     933.86|     191.00|   14460.77\n"
            "ASHVAGANDA CAP.            |    80.00| 14826.85|   120.00| 22238.90|     119.00|   21670.24|      81.00|   15012.19\n"
            "CYSTONE TAB                |    99.00| 12833.36|  1800.00|295641.21|    1465.00|  243685.41|     434.00|   71001.58\n"
            "GASEX TAB                  |  5663.50|710871.72|   300.00| 42516.00|    1928.00|  261263.55|    4035.50|  490799.98\n"
        )
        result = self._parse(text)
        by_name = {
            item["product_name"].upper(): item for item in result["line_items"]
        }
        soap = by_name["AACTARIL SOAP"]
        self.assertEqual(soap["packing"], "75GM")
        self.assertEqual(soap["opening_qty"], 201.0)
        self.assertEqual(soap["receipts_qty"], 0.0)
        self.assertEqual(soap["sales_qty"], 10.0)
        self.assertEqual(soap["closing_qty"], 191.0)
        self.assertEqual(soap["extra"]["opening_value"], 15194.18)
        self.assertEqual(soap["sales_value"], 933.86)
        self.assertNotEqual(soap["receipts_qty"], 15194.18)
        self.assertNotEqual(soap["closing_qty"], 14460.77)

        cap = by_name["ASHVAGANDA CAP."]
        self.assertEqual(cap["opening_qty"], 80.0)
        self.assertEqual(cap["receipts_qty"], 120.0)
        self.assertEqual(cap["sales_qty"], 119.0)
        self.assertEqual(cap["closing_qty"], 81.0)
        self.assertEqual(cap["extra"]["receipts_value"], 22238.90)
        self.assertNotEqual(cap["receipts_qty"], 14826.85)
        self.assertNotEqual(cap["sales_qty"], 120.0)

        cystone = by_name["CYSTONE TAB"]
        self.assertEqual(cystone["receipts_qty"], 1800.0)
        self.assertEqual(cystone["sales_qty"], 1465.0)
        self.assertNotEqual(cystone["receipts_qty"], 295641.21)

        gasex = by_name["GASEX TAB"]
        self.assertEqual(gasex["opening_qty"], 5663.50)
        self.assertEqual(gasex["sales_qty"], 1928.0)
        self.assertEqual(gasex["closing_qty"], 4035.50)
        self.assertTrue(gasex["extra"]["stock_identity_ok"])

    def test_negative_receipt_stays_negative(self):
        text = (
            "CLARINA CREAM              |   457.00| 58802.99|   -25.00| -3210.23|      18.00|    2474.04|     414.00|   53315.42\n"
        )
        result = self._parse(text)
        item = result["line_items"][0]
        self.assertEqual(item["opening_qty"], 457.0)
        self.assertEqual(item["receipts_qty"], -25.0)
        self.assertEqual(item["sales_qty"], 18.0)
        self.assertEqual(item["closing_qty"], 414.0)
        self.assertTrue(item["extra"]["stock_identity_ok"])

    def test_identity_mismatch_is_reported_not_rewritten(self):
        text = (
            "BONISHAN SYP 200ML         |    18.00|  1196.45|    -7.00|  -636.45|      14.00|    1408.09|      -2.00|      82.56\n"
        )
        result = self._parse(text)
        item = result["line_items"][0]
        self.assertEqual(item["receipts_qty"], -7.0)
        self.assertEqual(item["sales_qty"], 14.0)
        self.assertEqual(item["closing_qty"], -2.0)
        self.assertFalse(item["extra"]["stock_identity_ok"])
        self.assertEqual(item["extra"]["stock_identity_delta"], 1.0)

    def test_date_like_cell_is_uncertain(self):
        text = (
            "SAMPLE ROW                 |    10.00|   100.00| 01/09/2026|   50.00|       2.00|     20.00|       8.00|     80.00\n"
        )
        result = self._parse(text)
        item = result["line_items"][0]
        self.assertIsNone(item["receipts_qty"])
        self.assertEqual(item["extra"]["field_source"]["receipts_qty"], "uncertain")
        self.assertEqual(item["sales_qty"], 2.0)
        self.assertEqual(item["closing_qty"], 8.0)
        self.assertIsNone(item["extra"]["stock_identity_ok"])

    def test_broken_decimal_is_uncertain(self):
        text = (
            "SAMPLE ROW                 |    10.00|   100.00|    12.3.4|   50.00|       2.00|     20.00|       8.00|     80.00\n"
        )
        result = self._parse(text)
        item = result["line_items"][0]
        self.assertIsNone(item["receipts_qty"])
        self.assertEqual(item["extra"]["field_source"]["receipts_qty"], "uncertain")
        self.assertEqual(item["opening_qty"], 10.0)

    def test_repeated_header_and_firm_total_are_not_products(self):
        text = (
            "Particular                 |      Opn|      Opn|      Rec|      Rec|      Issue|      Issue|        Bal|        Bal\n"
            "                           |    (Q+F)| Amt(Q+F)|    (Q+F)|      Amt|      (Q+F)|        Amt|      (Q+F)|   Amt(Q+F)\n"
            "PURIM TAB.                 |   102.00| 12953.61|    50.00|  5980.86|      22.00|    2832.51|     130.00|   16170.38\n"
            "Firm Total                 | 39873.50|5169150.6| 31721.00|4429526.5|   32923.00| 4807873.35|   38690.50| 4886910.54\n"
        )
        result = self._parse(text)
        names = [item["product_name"].upper() for item in result["line_items"]]
        self.assertEqual(names, ["PURIM TAB."])
        extra = result["totals"]["extra"]
        self.assertEqual(extra["opening_qty"], 39873.50)
        self.assertEqual(extra["receipts_qty"], 31721.0)
        self.assertEqual(extra["sales_qty"], 32923.0)
        self.assertEqual(extra["closing_qty"], 38690.50)
        self.assertNotEqual(extra["receipts_qty"], 5169150.6)
        self.assertEqual(extra["opening_value"], 5169150.6)
        self.assertEqual(extra["printed_sales_value"], 4807873.35)

    def test_four_column_report_is_unchanged(self):
        text = (
            HEADER
            + "AACTARIL SOAP             |75 GM  | |      21.00|         —|       5.00|      16.00\n"
        )
        result = _parse_saleable_stock_report(text, "paras.pdf", "pdf")
        item = result["line_items"][0]
        self.assertEqual(item["opening_qty"], 21.0)
        self.assertEqual(item["receipts_qty"], 0.0)
        self.assertEqual(item["sales_qty"], 5.0)
        self.assertEqual(item["closing_qty"], 16.0)
        self.assertEqual(
            result["totals"]["extra"]["layout"], "saleable_opn_rec_issue_bal"
        )


PACKING_PAIR_HEADER = (
    "M/S RENUKA ENTERPRISE\n"
    "(From 01/10/2026 To 31/10/2026)\n"
    "Saleable Stock Report\n"
    "Particular                       |Packing|        Opn|        Opn|        Rec|        Rec|      Issue|      Issue|        Bal|        Bal\n"
    "                                 |       |      (Q+F)|   Amt(Q+F)|      (Q+F)|        Amt|      (Q+F)|        Amt|      (Q+F)|   Amt(Q+F)\n"
)


class TestSaleablePackingColumnUnitCodes(unittest.TestCase):
    """Packing codes like 60T/10T must not shift into opening_qty."""

    def test_compact_pack_codes_do_not_shift_qty_value_pairs(self):
        text = (
            PACKING_PAIR_HEADER
            + "AACTARIL SOAP                    |75GM   |         ——|         ——|      72.00|    6308.64|       5.00|     438.10|      67.00|    5870.54\n"
            + "CONFIDO TAB                      |60T    |         ——|         ——|     100.00|   19428.00|      11.00|    2137.08|      89.00|   17290.92\n"
            + "NEEM TAB                         |PH 60'S|         ——|         ——|      60.00|   11886.00|         ——|         ——|      60.00|   11886.00\n"
            + "SPEMAN TAB 60 TAB                |60T    |       5.00|     823.45|      50.00|    9448.00|         ——|         ——|      55.00|   10305.10\n"
            + "TENTEX FORTE TABS                |10T    |         ——|         ——|     300.00|   31998.00|       5.00|     533.30|     295.00|   31464.70\n"
            + "Firm Total                       |       |      17.00|    1909.65|    5175.00|  766553.10|     298.00|   48109.54|    4894.00|  720325.70\n"
        )
        result = _parse_saleable_stock_report(text, "rad7B368.pdf", "pdf")
        self.assertIsNotNone(result)
        by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in result["line_items"]
        }
        soap = by_name["AACTARIL SOAP"]
        self.assertEqual(soap["packing"], "75GM")
        self.assertEqual(soap["opening_qty"], 0.0)
        self.assertEqual(soap["receipts_qty"], 72.0)
        self.assertEqual(soap["sales_qty"], 5.0)
        self.assertEqual(soap["closing_qty"], 67.0)
        self.assertEqual(soap["sales_value"], 438.10)
        self.assertEqual(soap["closing_value"], 5870.54)

        confido = by_name["CONFIDO TAB"]
        self.assertEqual(confido["packing"], "60T")
        self.assertEqual(confido["opening_qty"], 0.0)
        self.assertEqual(confido["receipts_qty"], 100.0)
        self.assertEqual(confido["sales_qty"], 11.0)
        self.assertEqual(confido["closing_qty"], 89.0)
        self.assertNotEqual(confido["opening_qty"], None)
        self.assertNotEqual(confido["receipts_qty"], 19428.0)
        self.assertNotEqual(confido["sales_qty"], 2137.08)

        neem = by_name["NEEM TAB"]
        self.assertEqual(neem["packing"], "PH 60'S")
        self.assertEqual(neem["receipts_qty"], 60.0)
        self.assertEqual(neem["closing_qty"], 60.0)

        speman = by_name["SPEMAN TAB 60 TAB"]
        self.assertEqual(speman["packing"], "60T")
        self.assertEqual(speman["opening_qty"], 5.0)
        self.assertEqual(speman["receipts_qty"], 50.0)
        self.assertEqual(speman["sales_qty"], 0.0)
        self.assertEqual(speman["closing_qty"], 55.0)
        self.assertNotEqual(speman["receipts_qty"], 823.45)

        tentex = by_name["TENTEX FORTE TABS"]
        self.assertEqual(tentex["packing"], "10T")
        self.assertEqual(tentex["receipts_qty"], 300.0)
        self.assertEqual(tentex["sales_qty"], 5.0)
        self.assertEqual(tentex["closing_qty"], 295.0)
        self.assertNotEqual(tentex["receipts_qty"], 31998.0)

        names = [str(i.get("product_name") or "").upper() for i in result["line_items"]]
        self.assertNotIn("FIRM TOTAL", names)
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("opening_qty"), 17.0)
        self.assertEqual(extra.get("receipts_qty"), 5175.0)
        self.assertEqual(extra.get("sales_qty"), 298.0)
        self.assertEqual(extra.get("closing_qty"), 4894.0)
        self.assertEqual(extra.get("opening_value"), 1909.65)
        self.assertEqual(extra.get("receipts_value"), 766553.10)
        self.assertEqual(extra.get("printed_sales_value"), 48109.54)
        self.assertEqual(extra.get("printed_closing_value"), 720325.70)
        self.assertNotEqual(extra.get("receipts_qty"), 1909.65)


HARYANA_AMT_PAIR_HEADER = (
    "Haryana Pharma\n"
    "1-B/224, NIT Faridabad, Faridabad-121001 (Haryana)\n"
    "(From 01/09/2026 To 30/09/2026)\n"
    "Saleable Stock Report\n"
    "Particular|Packing|Opn|Opn|Rec|Rec|Issue|Issue|Bal|Bal\n"
    "|(Q+F)|Amt(Q+F)|(Q+F)|Amt(Q+F)|(Q+F)|Amt(Q+F)|(Q+F)|Amt(Q+F)\n"
    "Company : HIMALAYA(ZEAL)\n"
)

HARYANA_PHOTO = Path(
    r"C:\Users\Prerana Bhalerao\Downloads"
    r"\53a540d8-620c-47e2-8699-05163983b4071999335024012078139.jpg"
)


class TestSaleableOpnRecIssueBalAmtPairsHaryanaLayout(unittest.TestCase):
    """Particular|Packing|Opn/Rec/Issue/Bal each as qty then Amt(Q+F).

    Layout family (not stockist-named): ten metric columns, Issue→sales,
    Bal→closing, Company Total keeps printed qty and value footers.
    """

    def _sample_result(self):
        text = (
            HARYANA_AMT_PAIR_HEADER
            + "AACTARIL SOAP|75GM|7.00|369.95|—|—|—|—|7.00|369.95\n"
            + "ABANA TAB|60TAB|197.00|27789.23|—|—|30.00|4234.80|167.00|23554.43\n"
            + "DIABECON DS TAB|60TAB|161.00|28817.34|—|—|67.00|11994.34|94.00|16823.00\n"
            + "LIV 52 SYP 100ML|100ML|16.00|1467.53|70.00|6619.20|83.00|7811.56|3.00|275.17\n"
            + "PURIM TAB|60TAB|24.00|2885.52|250.00|30057.50|252.00|30297.96|22.00|2645.06\n"
            + "YASHTI MADHU CAP|60CAP|65.00|13056.70|—|—|2.00|407.32|63.00|12649.38\n"
            + "Company Total||10049.00|1450276.12|320.00|36676.70|4545.00|637525.49|5824.00|849427.35\n"
        )
        return _parse_saleable_stock_report(text, "haryana_saleable.jpg", "jpg")

    def test_qty_amt_pairs_preserve_decimals_and_company_totals(self):
        result = self._sample_result()
        self.assertIsNotNone(result)
        items = result["line_items"]
        self.assertEqual(len(items), 6)
        by_name = {
            str(item.get("product_name") or "").upper(): item for item in items
        }
        diabecon = by_name["DIABECON DS TAB"]
        self.assertEqual(diabecon["opening_qty"], 161.0)
        self.assertEqual(diabecon["opening_value"], 28817.34)
        self.assertEqual(diabecon["extra"]["opening_value"], 28817.34)
        self.assertNotEqual(diabecon["opening_qty"], 161.002881734)
        self.assertNotEqual(diabecon["opening_value"], 2881734)
        self.assertEqual(diabecon["sales_qty"], 67.0)
        self.assertEqual(diabecon["sales_value"], 11994.34)
        self.assertEqual(diabecon["closing_qty"], 94.0)
        self.assertEqual(diabecon["closing_value"], 16823.00)

        names = [str(i.get("product_name") or "").upper() for i in items]
        self.assertNotIn("COMPANY TOTAL", names)

        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("layout"), "saleable_opn_rec_issue_bal_qty_value")
        self.assertEqual(extra.get("opening_qty"), 10049.0)
        self.assertEqual(extra.get("receipts_qty"), 320.0)
        self.assertEqual(extra.get("sales_qty"), 4545.0)
        self.assertEqual(extra.get("closing_qty"), 5824.0)
        self.assertEqual(extra.get("opening_value"), 1450276.12)
        self.assertEqual(extra.get("receipts_value"), 36676.70)
        self.assertEqual(extra.get("printed_sales_value"), 637525.49)
        self.assertEqual(extra.get("printed_closing_value"), 849427.35)
        self.assertEqual(
            extra["opening_qty"] + extra["receipts_qty"] - extra["sales_qty"],
            extra["closing_qty"],
        )

    def test_liv_52_syp_100ml_receipt_not_mapped_to_sales(self):
        """Rec qty/amt stay in receipts; Issue qty/amt stay in sales."""
        result = self._sample_result()
        liv = next(
            item
            for item in result["line_items"]
            if "LIV 52 SYP 100ML" in str(item.get("product_name") or "").upper()
        )
        self.assertEqual(liv["opening_qty"], 16.0)
        self.assertEqual(liv["opening_value"], 1467.53)
        self.assertEqual(liv["receipts_qty"], 70.0)
        self.assertEqual(liv["receipts_value"], 6619.20)
        self.assertEqual(liv["extra"]["purchase_value"], 6619.20)
        self.assertEqual(liv["sales_qty"], 83.0)
        self.assertEqual(liv["sales_value"], 7811.56)
        self.assertEqual(liv["closing_qty"], 3.0)
        self.assertEqual(liv["closing_value"], 275.17)
        # Receipt must never land in sales fields.
        self.assertNotEqual(liv["sales_qty"], 70.0)
        self.assertNotEqual(liv["sales_value"], 6619.20)
        self.assertNotEqual(liv["receipts_qty"], 83.0)
        self.assertNotEqual(liv["receipts_value"], 7811.56)
        self.assertEqual(
            liv["opening_qty"] + liv["receipts_qty"] - liv["sales_qty"],
            liv["closing_qty"],
        )

    def test_purim_tab_keeps_receipt_and_sales_amounts_independent(self):
        result = self._sample_result()
        purim = next(
            item
            for item in result["line_items"]
            if str(item.get("product_name") or "").upper() == "PURIM TAB"
        )
        self.assertEqual(purim["opening_qty"], 24.0)
        self.assertEqual(purim["opening_value"], 2885.52)
        self.assertEqual(purim["receipts_qty"], 250.0)
        self.assertEqual(purim["receipts_value"], 30057.50)
        self.assertEqual(purim["sales_qty"], 252.0)
        self.assertEqual(purim["sales_value"], 30297.96)
        self.assertEqual(purim["closing_qty"], 22.0)
        self.assertEqual(purim["closing_value"], 2645.06)
        self.assertNotEqual(purim["receipts_value"], purim["sales_value"])
        self.assertNotEqual(purim["receipts_qty"], purim["sales_qty"])

    def test_opening_amounts_present_on_every_sample_row(self):
        result = self._sample_result()
        for item in result["line_items"]:
            self.assertIsNotNone(
                item.get("opening_value"),
                msg=f"missing opening_value for {item.get('product_name')}",
            )
            self.assertGreater(float(item["opening_value"]), 0.0)

    def test_glued_ocr_qty_amt_token_is_split_not_merged(self):
        self.assertEqual(
            _saleable_expand_metric_token("161.002881734"),
            ["161.00", "2881734"],
        )
        # After unglue the row has 8 metric cells again (qty|amt|…); Amt stays
        # out of opening_qty even when OCR dropped the amount decimal.
        matched = _saleable_match_row(
            "DIABECON DS TAB|60TAB|161.002881734|—|—|67.00|11994.34|94.00|16823.00",
            amt_pairs=True,
        )
        self.assertIsNotNone(matched)
        self.assertEqual(matched["opn"], "161.00")
        self.assertEqual(matched["opn_amt"], "2881734")
        self.assertEqual(matched["issue"], "67.00")
        self.assertEqual(matched["bal"], "94.00")
        # Incomplete amt-pair rows must not fall back to age-bucket mapping.
        self.assertIsNone(
            _saleable_match_row(
                "DIABECON DS TAB|60TAB|161.00|2881734|—|67.00",
                amt_pairs=True,
            )
        )

    def test_image_ocr_does_not_lock_shifted_sparse_rows(self):
        bad = {
            "line_items": [
                {
                    "product_name": "DIABECON DS TAB",
                    "opening_qty": 161.002881734,
                    "sales_qty": 67.0,
                    "closing_qty": 16823.0,
                }
            ]
            * 9,
            "totals": {"extra": {"layout": "saleable_opn_rec_issue_bal_amt"}},
        }
        ocr = (
            "Saleable Stock Report\nParticular Packing Opn Opn Rec Rec Issue Issue Bal Bal\n"
            "Amt(Q+F)\n" + "\n".join(f"PRODUCT{i} TAB 60TAB 1.00" for i in range(30))
            + "\nCompany Total 10049.00 4545.00\n"
        )
        self.assertFalse(_saleable_image_ocr_usable(bad, ocr))

    def test_header_resolver_maps_rec_issue_amt_pairs(self):
        """Bare Rec|Rec / Issue|Issue and lone Amt(Q+F) must be qty|value."""
        from services.stock_header_resolver import resolve_columns

        def _cols(texts):
            cells = [
                {"text": t, "col_index": i, "x_center": (i + 0.5) / len(texts)}
                for i, t in enumerate(texts)
            ]
            return resolve_columns(cells)["columns"]

        bare = _cols(
            [
                "Particular",
                "Packing",
                "Opn",
                "Opn",
                "Rec",
                "Rec",
                "Issue",
                "Issue",
                "Bal",
                "Bal",
            ]
        )
        self.assertEqual(
            [c["canonical"] for c in bare],
            [
                "product_name",
                "pack",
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
        amt = _cols(
            [
                "Particular",
                "Packing",
                "Opn",
                "Amt(Q+F)",
                "Rec",
                "Amt(Q+F)",
                "Issue",
                "Amt(Q+F)",
                "Bal",
                "Amt(Q+F)",
            ]
        )
        self.assertEqual(
            [c["canonical"] for c in amt],
            [
                "product_name",
                "pack",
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

    def test_bare_issue_issue_promotes_sales_value_not_ignore(self):
        """Saleable Issue|Issue must become sales_qty|sales_value.

        Regression: prerana SL|/Iss guard also blocked identical Issue|Issue
        pairs, leaving the second column as DUPLICATE_CANONICAL ignore.
        """
        from services.stock_header_resolver import resolve_columns

        with patch.dict(
            os.environ,
            {
                "STOCK_HEADER_ADJACENT_QTY_VALUE_PAIR": "true",
                "STOCK_HEADER_GROUP_WISE_SEQUENCE": "true",
            },
            clear=False,
        ):
            cols = resolve_columns(
                [
                    {
                        "text": t,
                        "col_index": i,
                        "x_center": (i + 0.5) / 10,
                    }
                    for i, t in enumerate(
                        [
                            "Particular",
                            "Packing",
                            "Opn",
                            "Opn",
                            "Rec",
                            "Rec",
                            "Issue",
                            "Issue",
                            "Bal",
                            "Bal",
                        ]
                    )
                ]
            )["columns"]
        self.assertEqual(
            [c["canonical"] for c in cols],
            [
                "product_name",
                "pack",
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
        self.assertEqual(cols[7]["reason"], "adjacent_qty_value_pair")

    def test_amt_q_plus_f_inherits_as_value_after_normalize_plus(self):
        """Amt(Q+F) must stay a value column after normalize turns + into plus."""
        from services.stock_header_resolver import resolve_columns

        cols = resolve_columns(
            [
                {
                    "text": t,
                    "col_index": i,
                    "x_center": (i + 0.5) / 10,
                }
                for i, t in enumerate(
                    [
                        "Particular",
                        "Packing",
                        "Opn",
                        "Amt(Q+F)",
                        "Rec",
                        "Amt(Q+F)",
                        "Issue",
                        "Amt(Q+F)",
                        "Bal",
                        "Amt(Q+F)",
                    ]
                )
            ]
        )["columns"]
        self.assertEqual(
            [c["canonical"] for c in cols],
            [
                "product_name",
                "pack",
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


@unittest.skipUnless(HARYANA_PHOTO.is_file(), "missing Haryana Saleable photo fixture")
class TestSaleableHaryanaPhotoOptional(unittest.TestCase):
    """Live photo check — skipped when the Downloads fixture is absent."""

    @classmethod
    def setUpClass(cls):
        cls.result = extract_sales_statement(
            HARYANA_PHOTO.read_bytes(), HARYANA_PHOTO.name
        )
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}
        cls.items = cls.result.get("line_items") or []

    def test_extracts_all_products_and_printed_totals(self):
        self.assertGreaterEqual(len(self.items), 35)
        opening = float(
            self.extra.get("opening_qty")
            or self.result["totals"].get("opening_qty")
            or 0
        )
        receipts = float(
            self.extra.get("receipts_qty")
            or self.result["totals"].get("receipts_qty")
            or 0
        )
        sales = float(
            self.extra.get("sales_qty") or self.result["totals"].get("sales_qty") or 0
        )
        closing = float(
            self.extra.get("closing_qty")
            or self.result["totals"].get("closing_qty")
            or 0
        )
        self.assertAlmostEqual(opening, 10049.0, delta=1.0)
        self.assertAlmostEqual(receipts, 320.0, delta=1.0)
        self.assertAlmostEqual(sales, 4545.0, delta=1.0)
        self.assertAlmostEqual(closing, 5824.0, delta=1.0)
        self.assertAlmostEqual(opening + receipts - sales, closing, delta=1.0)
        sales_value = float(
            self.extra.get("printed_sales_value")
            or self.result["totals"].get("sales_value")
            or 0
        )
        closing_value = float(
            self.extra.get("printed_closing_value")
            or self.result["totals"].get("closing_value")
            or 0
        )
        self.assertAlmostEqual(sales_value, 637525.49, delta=1.0)
        self.assertAlmostEqual(closing_value, 849427.35, delta=1.0)


RAD7B368 = Path("/var/www/html/splitextract/rad7B368.pdf")


@unittest.skipUnless(RAD7B368.is_file(), "missing rad7B368.pdf fixture")
class TestSaleableRad7B368Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = extract_sales_statement(
            RAD7B368.read_bytes(), RAD7B368.name
        )
        cls.extra = (cls.result.get("totals") or {}).get("extra") or {}
        cls.items = cls.result.get("line_items") or []

    def test_saleable_pair_layout_and_row_count(self):
        self.assertEqual(self.extra.get("extraction_method"), "saleable_stock_report")
        self.assertEqual(
            self.extra.get("layout"), "saleable_opn_rec_issue_bal_qty_value"
        )
        self.assertEqual(len(self.items), 74)

    def test_sample_rows_and_firm_totals(self):
        by_name = {
            str(item.get("product_name") or "").upper(): item for item in self.items
        }
        soap = by_name["AACTARIL SOAP"]
        self.assertEqual(soap["packing"], "75GM")
        self.assertEqual(soap["receipts_qty"], 72.0)
        self.assertEqual(soap["sales_qty"], 5.0)
        self.assertEqual(soap["closing_qty"], 67.0)
        confido = by_name["CONFIDO TAB"]
        self.assertEqual(confido["packing"], "60T")
        self.assertEqual(confido["receipts_qty"], 100.0)
        self.assertEqual(confido["sales_qty"], 11.0)
        self.assertEqual(confido["closing_qty"], 89.0)
        tentex = by_name["TENTEX FORTE TABS"]
        self.assertEqual(tentex["packing"], "10T")
        self.assertEqual(tentex["receipts_qty"], 300.0)
        self.assertEqual(tentex["sales_qty"], 5.0)
        self.assertEqual(tentex["closing_qty"], 295.0)
        self.assertEqual(self.extra.get("opening_qty"), 17.0)
        self.assertEqual(self.extra.get("receipts_qty"), 5175.0)
        self.assertEqual(self.extra.get("sales_qty"), 298.0)
        self.assertEqual(self.extra.get("closing_qty"), 4894.0)


class SaleableQtyCellTests(unittest.TestCase):
    def test_colon_qf_is_the_printed_combined_qty(self):
        value, status = _saleable_parse_qty_cell("37:0")
        self.assertEqual(value, 37.0)
        self.assertEqual(status, "printed")
        value, status = _saleable_parse_qty_cell("37:5")
        self.assertEqual(value, 42.0)
        self.assertEqual(status, "printed")

    def test_dash_is_printed_zero_and_replacement_char_is_unreadable(self):
        value, status = _saleable_parse_qty_cell("---")
        self.assertEqual(value, 0.0)
        self.assertEqual(status, "printed")
        value, status = _saleable_parse_qty_cell("\ufffd")
        self.assertIsNone(value)
        self.assertEqual(status, "uncertain")


if __name__ == "__main__":
    unittest.main()
