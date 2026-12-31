"""Statement 24208: ZANDRA Rec.Qty / Issue Free text PDF (zandra (7).pdf).

The printed sheet is the expected result. Issue Free stays out of sales_qty.
A negative Issue Qty and a closing qty that does not balance stay as printed.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from services.sales_statement_extractor import extract_sales_statement

PDF = Path(__file__).resolve().parents[1] / "zandra (7).pdf"


class TestZandraStatement24208(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PDF.is_file():
            raise unittest.SkipTest(f"missing {PDF}")
        cls.result = extract_sales_statement(PDF.read_bytes(), "zandra (7).pdf")

    def test_metadata_and_method(self):
        res = self.result
        extra = (res.get("totals") or {}).get("extra") or {}
        self.assertIsNone(extra.get("extraction_failed"))
        self.assertEqual(extra.get("extraction_method"), "pdf_words_free_columns")
        self.assertEqual(res.get("stockist_name"), "SRI DURGA ENTERPRISERS- BARGARH")
        self.assertEqual(res.get("company_name"), "ZANDRA")
        self.assertEqual(res.get("report_title"), "ZANDRA - Statement")
        self.assertEqual(res.get("period_from"), "2026-10-01")
        self.assertEqual(res.get("period_to"), "2026-10-31")
        self.assertEqual(len(res.get("line_items") or []), 66)
        self.assertEqual((res.get("totals") or {}).get("sales_value"), 283984.01)
        self.assertEqual((res.get("totals") or {}).get("closing_value"), 922985.29)

    def test_printed_rows(self):
        by = {
            (it.get("product_name"), it.get("packing")): it
            for it in self.result.get("line_items") or []
        }
        arjuna = by[("ARJUNA CAP", "60'S")]
        self.assertEqual(arjuna.get("opening_qty"), 19.0)
        self.assertEqual(arjuna.get("receipts_qty"), 60.0)
        self.assertEqual(arjuna["extra"].get("free_in_qty"), 0.0)
        self.assertEqual(arjuna.get("sales_qty"), 8.0)
        self.assertEqual(arjuna["extra"].get("free_out_qty"), 0.0)
        self.assertEqual(arjuna.get("closing_qty"), 71.0)
        self.assertEqual(arjuna.get("sales_value"), 1950.01)
        self.assertEqual(arjuna.get("closing_value"), 18471.36)

        bonni = by[("BONNISON DRO", "30ML")]
        self.assertEqual(bonni.get("opening_qty"), 101.0)
        self.assertEqual(bonni.get("receipts_qty"), 100.0)
        self.assertEqual(bonni.get("sales_qty"), 61.0)
        self.assertEqual(bonni["extra"].get("free_out_qty"), 1.0)
        self.assertEqual(bonni.get("closing_qty"), 139.0)
        self.assertEqual(bonni.get("sales_value"), 4404.09)
        self.assertEqual(bonni.get("closing_value"), 10903.16)

        liv = by[("LIV 52 DROP", "60ML")]
        self.assertEqual(liv.get("sales_qty"), 99.0)
        self.assertEqual(liv["extra"].get("free_out_qty"), 1.0)
        self.assertEqual(liv.get("sales_value"), 10792.97)
        self.assertEqual(liv.get("closing_qty"), 0.0)
        self.assertEqual(liv.get("closing_value"), 0.0)

        # Printed Issue Qty is negative and closing stays 0. Do not balance it.
        shud = by[("SHUDDHA GUG", "60'S")]
        self.assertEqual(shud.get("opening_qty"), 35.0)
        self.assertEqual(shud.get("sales_qty"), -35.0)
        self.assertEqual(shud.get("closing_qty"), 0.0)
        self.assertEqual(shud.get("sales_value"), 0.0)

        # Printed closing does not equal opening + receipts - issue. Keep it.
        lukol = by[("LUKOL SYP", "200ML")]
        self.assertEqual(lukol.get("opening_qty"), 27.0)
        self.assertEqual(lukol.get("sales_qty"), 5.0)
        self.assertEqual(lukol.get("closing_qty"), 20.0)
        self.assertEqual(lukol.get("sales_value"), 1061.41)

        vgel = by[("V GEL", "30GM")]
        self.assertEqual(vgel.get("opening_qty"), 25.0)
        self.assertEqual(vgel.get("receipts_qty"), 25.0)
        self.assertEqual(vgel.get("sales_qty"), 5.0)
        self.assertEqual(vgel.get("closing_qty"), 43.0)
        self.assertEqual(vgel.get("sales_value"), 658.9)
        self.assertEqual(vgel.get("closing_value"), 4991.01)


if __name__ == "__main__":
    unittest.main()
