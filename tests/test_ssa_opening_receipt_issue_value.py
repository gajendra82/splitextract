"""STOCK & SALES ANALYSIS Opening/Receipt/Issue/Closing qty+value + DUMP."""

from __future__ import annotations

import unittest
from pathlib import Path

from services.sales_statement_extractor import (
    _is_order_form_stock_statement_text,
    _is_saleable_stock_report_text,
    _is_ssa_opening_receipt_issue_value_text,
    extract_sales_statement,
)


FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "0000736167_2026_08_ZA_24_8137_03092026173805.pdf"
)

HEADER = (
    "PRAKASH MEDICAL STORE\n"
    "STOCK & SALES ANALYSIS 01/08/2026 - 31/08/2026\n"
    "ITEM DESCRIPTION  OPENING  RECEIPT  ISSUE  CLOSING  DUMP\n"
    "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY.\n"
)

BUSY = (
    "STOCK & SALES ANALYSIS\n"
    "Item Description Opening Purchases Return Others Total Sales Closing Rate\n"
)

SALE_PURCHASES = (
    "STOCK & SALES ANALYSIS  (HIMALAYA ZEAL) 01/09/2026 - 23/09/2026\n"
    "ITEM DESCRIPTION                              OPENING               SALE  REPL./    TOTAL          PURCHASE   REPL./  CLOSING   RE-\n"
    "                                               STOCK   PURCHASES  RETURN  OTHERS    STOCK    SALES   RETURN   OTHERS   STOCK   ORDER   AUG N/EXP\n"
    "Value in Rs.                                  381687        0     1047        0   382734   138206        0        0   259092\n"
)

SALEABLE = (
    "Saleable Stock Report\n"
    "Particular | | Opn | Rec | Issue | Bal\n"
)


class TestSsaOriDetection(unittest.TestCase):
    def test_detects_receipt_issue_dump_not_other_layouts(self):
        self.assertTrue(_is_ssa_opening_receipt_issue_value_text(HEADER))
        self.assertFalse(_is_ssa_opening_receipt_issue_value_text(BUSY))
        self.assertFalse(_is_ssa_opening_receipt_issue_value_text(SALE_PURCHASES))
        self.assertFalse(_is_ssa_opening_receipt_issue_value_text(SALEABLE))
        self.assertFalse(_is_ssa_opening_receipt_issue_value_text(""))
        self.assertFalse(_is_saleable_stock_report_text(HEADER))
        self.assertFalse(_is_order_form_stock_statement_text(HEADER))

    def test_stockist_is_shop_name_not_phone_email_line(self):
        from services.sales_statement_extractor import (
            _parse_ssa_opening_receipt_issue_value,
        )

        text = (
            "M\\s INDIAN DRUGS & SURGICALS\n"
            "SARUPATHAR TOWN, PIN- 785601 DIST- GOLAGHAT (ASSAM)\n"
            "Phone : 7002629113 E-Mail : dasmedical989@gmail.com\n"
            "GSTIN : 18BADPD9210M1ZO\n"
            "STOCK & SALES ANALYSIS  (HIMALAYA ZANDRA) 01-08-2026 - 03-09-2026\n"
            "ITEM DESCRIPTION  OPENING  RECEIPT  ISSUE  CLOSING  DUMP\n"
            "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY.\n"
            "BONNISAN 30ML DROP 30ML 34 1968.60 - 0.00 - 0.00 34 1968.60 34\n"
            "BONNISON 100ML SYP 100ML 92 4991.56 112 6731.20 122 7666.77 82 4449.00 82\n"
            "TOTAL 1319 166385.92 990 141336.34 1010 156029.52 1299 158923.33 0\n"
        )
        parsed = _parse_ssa_opening_receipt_issue_value(text, "das.pdf", "pdf")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["stockist_name"], "M/S INDIAN DRUGS & SURGICALS")
        self.assertNotIn("Phone", parsed["stockist_name"])
        self.assertIn("SARUPATHAR", str(parsed.get("stockist_address") or ""))

    def test_stockist_without_medical_pharma_keyword(self):
        from services.sales_statement_extractor import (
            _parse_ssa_opening_receipt_issue_value,
        )

        text = (
            "R P AND SON'S.\n"
            "KHIRIYA GHAT\n"
            "BETTIAH\n"
            "PIN CODE 845438\n"
            "STOCK & SALES ANALYSIS  (HIMALAYA WELLNESS COMPANY (ZEAL)) "
            "01-08-2026 - 31-08-2026\n"
            "ITEM DESCRIPTION  OPENING  RECEIPT  ISSUE  CLOSING  DUMP\n"
            "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY.\n"
            "AACTARIL SOAP 75 GM 75 GM 51 3743.69 0 0.00 20 1673.54 31 2275.57 31\n"
            "TOTAL 100 1000.00 0 0.00 20 200.00 80 800.00 80\n"
        )
        parsed = _parse_ssa_opening_receipt_issue_value(text, "rp.pdf", "pdf")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["stockist_name"], "R P AND SON'S.")
        self.assertEqual(parsed["period_from"], "2026-08-01")
        self.assertEqual(parsed["period_to"], "2026-08-31")

    def test_decimal_qty_and_scrap_column_do_not_shift_pairs(self):
        from services.sales_statement_extractor import (
            _parse_ssa_opening_receipt_issue_value,
        )

        text = (
            "SHEETHAL PHARMA\n"
            "STOCK & SALES ANALYSIS  (HIMALAYA-ZINDEL) 01-09-2026 - 30-09-2026\n"
            "ITEM DESCRIPTION  OPENING  RECEIPT  ISSUE  CLOSING  DUMP\n"
            "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY. SCRAP\n"
            "ASHWAGANDA TAB 60'S(HIM) 60'S 0 0.00 5.00 990.50 0 0.00 5.00 990.50 0 0\n"
            "GASEX ELACHI 200ML 200ML 28.00 2836.40 0 0.00 3.00 342.84 25.00 2532.50 25.00 0\n"
            "TOTAL 242 26722.19 400 26357.75 136 13047.77 506 40921.16\n"
        )
        parsed = _parse_ssa_opening_receipt_issue_value(text, "zindel.pdf", "pdf")
        self.assertIsNotNone(parsed)
        by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in parsed["line_items"]
        }
        ash = next(
            item
            for key, item in by_name.items()
            if key.startswith("ASHWAGANDA")
        )
        self.assertEqual(ash["opening_qty"], 0.0)
        self.assertEqual(ash["extra"]["opening_value"], 0.0)
        self.assertEqual(ash["receipts_qty"], 5.0)
        self.assertEqual(ash["extra"]["receipts_value"], 990.5)
        self.assertEqual(ash["sales_qty"], 0.0)
        self.assertEqual(ash["closing_qty"], 5.0)
        self.assertEqual(ash["closing_value"], 990.5)
        gasex = next(
            item
            for key, item in by_name.items()
            if key.startswith("GASEX ELACHI")
        )
        self.assertEqual(gasex["opening_qty"], 28.0)
        self.assertEqual(gasex["extra"]["opening_value"], 2836.4)
        self.assertEqual(gasex["receipts_qty"], 0.0)
        self.assertEqual(gasex["sales_qty"], 3.0)
        self.assertEqual(gasex["sales_value"], 342.84)
        self.assertEqual(gasex["closing_qty"], 25.0)
        self.assertEqual(gasex["closing_value"], 2532.5)
        self.assertEqual(parsed["totals"]["sales_value"], 13047.77)
        self.assertEqual(parsed["totals"]["closing_value"], 40921.16)

    def test_agrawal_opening_closing_qty_and_apostrophe_pack(self):
        """OPENING/CLOSING qty stay on printed QTY cells; 60'S is packing."""
        from services.sales_statement_extractor import (
            _parse_ssa_opening_receipt_issue_value,
        )

        text = (
            "AGRAWAL & AGRAWAL\n"
            "K-61/135,SAPTSAGAR,MAIDAGIN VARANASI (U.P.) 221001\n"
            "Phone : 8004227318,9838944133\n"
            "GSTIN : 09AXBPA3521G1Z1\n"
            "STOCK & SALES ANALYSIS  (HIMALAYA ZANDRA) "
            "01-10-2026 - 31-10-2026  Store : Sale\n"
            "ITEM DESCRIPTION  OPENING  RECEIPT  ISSUE  CLOSING  DUMP\n"
            "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY.\n"
            "HIMALAYA ZANDRA\n"
            "ARJUNA-TAB 60'S 4 926.65 60 13899.70 51 11988.63 13 3011.60 -\n"
            "BONISAN-SY(B) 200ML 120 12126.35 - 0.00 19 1976.31 101 10206.34 101\n"
            "BONISON DROP 30'ML 66 4357.62 350 23108.58 222 14754.35 194 12808.75 14\n"
            "TOTAL 10505 1555445.07 18281 3325845.15 20312 3576234.34 8474 1315480.95 0\n"
        )
        parsed = _parse_ssa_opening_receipt_issue_value(text, "zandra_oct.pdf", "pdf")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["stockist_name"], "AGRAWAL & AGRAWAL")
        by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in parsed["line_items"]
        }
        arjuna = by_name["ARJUNA-TAB"]
        self.assertEqual(arjuna.get("packing"), "60'S")
        self.assertEqual(arjuna["opening_qty"], 4.0)
        self.assertEqual(arjuna["purchase_qty"], 60.0)
        self.assertEqual(arjuna["receipts_qty"], 60.0)
        self.assertEqual(arjuna["sales_qty"], 51.0)
        self.assertEqual(arjuna["closing_qty"], 13.0)
        self.assertEqual(arjuna["closing_value"], 3011.6)
        self.assertEqual(arjuna["extra"]["opening_value"], 926.65)
        self.assertEqual(arjuna["extra"]["dump_qty"], 0.0)

        bonisan = by_name["BONISAN-SY(B)"]
        self.assertEqual(bonisan.get("packing"), "200ML")
        self.assertEqual(bonisan["opening_qty"], 120.0)
        self.assertEqual(bonisan["purchase_qty"], 0.0)
        self.assertEqual(bonisan["receipts_qty"], 0.0)
        self.assertEqual(bonisan["sales_qty"], 19.0)
        self.assertEqual(bonisan["closing_qty"], 101.0)
        self.assertEqual(bonisan["extra"]["dump_qty"], 101.0)

        drop = by_name["BONISON DROP"]
        self.assertEqual(drop.get("packing"), "30'ML")
        self.assertEqual(drop["opening_qty"], 66.0)
        self.assertEqual(drop["closing_qty"], 194.0)
        self.assertEqual(drop["purchase_qty"], 350.0)


    def test_agrawal_opening_closing_qty_and_apostrophe_pack(self):
        """OPENING/CLOSING qty stay on printed QTY cells; 60'S is packing."""
        from services.sales_statement_extractor import (
            _parse_ssa_opening_receipt_issue_value,
        )

        text = (
            "AGRAWAL & AGRAWAL\n"
            "K-61/135,SAPTSAGAR,MAIDAGIN VARANASI (U.P.) 221001\n"
            "Phone : 8004227318,9838944133\n"
            "GSTIN : 09AXBPA3521G1Z1\n"
            "STOCK & SALES ANALYSIS  (HIMALAYA ZANDRA) "
            "01-10-2026 - 31-10-2026  Store : Sale\n"
            "ITEM DESCRIPTION  OPENING  RECEIPT  ISSUE  CLOSING  DUMP\n"
            "QTY. VALUE QTY. VALUE QTY. VALUE QTY. VALUE QTY.\n"
            "HIMALAYA ZANDRA\n"
            "ARJUNA-TAB 60'S 4 926.65 60 13899.70 51 11988.63 13 3011.60 -\n"
            "BONISAN-SY(B) 200ML 120 12126.35 - 0.00 19 1976.31 101 10206.34 101\n"
            "BONISON DROP 30'ML 66 4357.62 350 23108.58 222 14754.35 194 12808.75 14\n"
            "TOTAL 10505 1555445.07 18281 3325845.15 20312 3576234.34 8474 1315480.95 0\n"
        )
        parsed = _parse_ssa_opening_receipt_issue_value(text, "zandra_oct.pdf", "pdf")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["stockist_name"], "AGRAWAL & AGRAWAL")
        by_name = {
            str(item.get("product_name") or "").upper(): item
            for item in parsed["line_items"]
        }
        arjuna = by_name["ARJUNA-TAB"]
        self.assertEqual(arjuna.get("packing"), "60'S")
        self.assertEqual(arjuna["opening_qty"], 4.0)
        self.assertEqual(arjuna["purchase_qty"], 60.0)
        self.assertEqual(arjuna["receipts_qty"], 60.0)
        self.assertEqual(arjuna["sales_qty"], 51.0)
        self.assertEqual(arjuna["closing_qty"], 13.0)
        self.assertEqual(arjuna["closing_value"], 3011.6)
        self.assertEqual(arjuna["extra"]["opening_value"], 926.65)
        self.assertEqual(arjuna["extra"]["dump_qty"], 0.0)

        bonisan = by_name["BONISAN-SY(B)"]
        self.assertEqual(bonisan.get("packing"), "200ML")
        self.assertEqual(bonisan["opening_qty"], 120.0)
        self.assertEqual(bonisan["purchase_qty"], 0.0)
        self.assertEqual(bonisan["receipts_qty"], 0.0)
        self.assertEqual(bonisan["sales_qty"], 19.0)
        self.assertEqual(bonisan["closing_qty"], 101.0)
        self.assertEqual(bonisan["extra"]["dump_qty"], 101.0)

        drop = by_name["BONISON DROP"]
        self.assertEqual(drop.get("packing"), "30'ML")
        self.assertEqual(drop["opening_qty"], 66.0)
        self.assertEqual(drop["closing_qty"], 194.0)
        self.assertEqual(drop["purchase_qty"], 350.0)


@unittest.skipUnless(FIXTURE.is_file(), "missing Prakash SSA fixture")
class TestSsaOriFixture(unittest.TestCase):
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

    def test_uses_ssa_ori_parser(self):
        self.assertEqual(
            self.extra.get("extraction_method"), "ssa_opening_receipt_issue_value"
        )
        self.assertEqual(self.result["stockist_name"], "PRAKASH MEDICAL STORE")
        self.assertEqual(self.result["period_from"], "2026-08-01")
        self.assertEqual(self.result["period_to"], "2026-08-31")
        self.assertGreaterEqual(len(self.result["line_items"]), 28)
        self.assertNotIn("Invoices", self.result)

    def test_totals_and_purchase_detail_are_not_products(self):
        joined = " | ".join(self.names).upper()
        self.assertNotIn("TOTAL", joined)
        self.assertNotIn("PURCHASE DETAIL", joined)
        self.assertNotIn("HIMALAYA WELLNESS COMPNY", joined)
        self.assertNotIn("HIMALAYS WELLNESS COMPANY", joined)
        self.assertFalse(any(name.upper() in {"HIMALYA", "HIMALAYA"} for name in self.names))

    def test_sample_rows_and_dash_zero(self):
        liv = next(
            item
            for item in self.result["line_items"]
            if str(item.get("product_name") or "").upper().startswith("LIV 52 DS SYP")
        )
        self.assertEqual(liv["opening_qty"], 140.0)
        self.assertEqual(liv["receipts_qty"], 0.0)
        self.assertEqual(liv["sales_qty"], 70.0)
        self.assertEqual(liv["sales_value"], 16160.46)
        self.assertEqual(liv["closing_qty"], 70.0)
        self.assertEqual(liv["closing_value"], 16901.85)
        self.assertEqual(liv["extra"]["opening_value"], 33803.70)

        lukol = self.by_name["LUKOL TAB"]
        self.assertEqual(lukol["opening_qty"], 0.0)
        self.assertEqual(lukol["receipts_qty"], 50.0)
        self.assertEqual(lukol["extra"]["receipts_value"], 8544.00)
        self.assertEqual(lukol["sales_qty"], 0.0)
        self.assertEqual(lukol["closing_qty"], 50.0)

        confido = next(
            item
            for item in self.result["line_items"]
            if "CONFIDO" in str(item.get("product_name") or "").upper()
        )
        self.assertEqual(confido["packing"], "1CC")
        self.assertEqual(confido["opening_qty"], 100.0)
        self.assertEqual(confido["receipts_qty"], 100.0)
        self.assertEqual(confido["closing_qty"], 200.0)

    def test_printed_grand_totals(self):
        self.assertEqual(self.result["totals"].get("sales_value"), 94830.56)
        self.assertEqual(self.result["totals"].get("closing_value"), 430534.70)
        self.assertEqual(self.extra.get("opening_value"), 263435.48)
        self.assertEqual(self.extra.get("receipts_value"), 253268.57)
        self.assertNotEqual(self.result["totals"].get("sales_value"), 385495.67)


if __name__ == "__main__":
    unittest.main()
