"""MediVision Op/Purc/Sale/Sep sale/Aug sale/Sa val must not use Scm indices.

Legacy Scm/Jul/Jun map parks Sep→sales_qty and Cl val→sales_value.
"""

from __future__ import annotations

import os
import unittest

from services.sales_statement_extractor import (
    _parse_medivision_op_purc_nm60d_text,
    _text_has_medivision_sep_aug_sa_val,
)

_SAMPLE = """
JHALANI MEDICOS
GROUND AND FIRST FLOOR BURUD GALLI AHILYANAGAR
Stock and Sales Statement
Company: HIMALAYA
1/10/2026 to 31/10/2026
Page No. 1
Product Name
Unit
Op
Purc
Sale
Sep sale
Aug sale
Sa val
Cl qty
Cl val
NM60D
qty
NM90D
qty
NM val
NE
ABANA TAB
60 T
91
0
4
105
9
670.00
87
12928.00
0
0
0.00
0
BONNISAN LIQ
100 ML
24
0
1
2
4
68.00
23
1382.00
0
0
0.00
0
BRESOL SYRUP
200 ML
13
0
11
1
21
1802.00
2
296.00
0
0
0.00
0
CONFIDO TABS
60 T
49
0
9
7
13
1666.00
40
6565.00
0
0
0.00
0
CYSTONE TAB
60 T
291
0
53
111
47
9760.00
238
39080.00
0
0
0.00
0
Totals
438971.00
363903.00
8513.13
""".strip()


class MedivisionSepAugSaValTests(unittest.TestCase):
    def test_chrome_detects_sep_aug_sa_val(self):
        self.assertTrue(_text_has_medivision_sep_aug_sa_val(_SAMPLE))
        self.assertFalse(
            _text_has_medivision_sep_aug_sa_val(
                "Stock and Sales\nOp\nPurc\nScm\nSale\nSa val\nCl qty\nCl val"
            )
        )

    def test_sale_and_sa_val_not_shifted_to_sep_or_cl_val(self):
        result = _parse_medivision_op_purc_nm60d_text(
            _SAMPLE, "StockAndSalesReport.pdf", "pdf"
        )
        self.assertIsNotNone(result)
        assert result is not None
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "medivision_op_purc_sep_aug_sa_val")
        self.assertEqual(extra.get("total_row_source"), "medivision_totals_footer")
        # Printed Totals band is Sa val, Cl val, NM val.
        self.assertEqual(result["totals"]["sales_value"], 438971.0)
        self.assertEqual(result["totals"]["closing_value"], 363903.0)

        abana = next(it for it in result["line_items"] if "ABANA" in it["product_name"])
        self.assertEqual(abana["opening_qty"], 91.0)
        self.assertEqual(abana["receipts_qty"], 0.0)
        self.assertEqual(abana["sales_qty"], 4.0)
        self.assertEqual(abana["sales_value"], 670.0)
        self.assertEqual(abana["closing_qty"], 87.0)
        self.assertEqual(abana["closing_value"], 12928.0)
        self.assertEqual(abana["extra"]["september_sale_qty"], 105.0)
        self.assertEqual(abana["extra"]["aug_sale_qty"], 9.0)

        bresol = next(
            it for it in result["line_items"] if "BRESOL SYRUP" in it["product_name"]
        )
        self.assertEqual(bresol["sales_qty"], 11.0)
        self.assertEqual(bresol["sales_value"], 1802.0)
        self.assertEqual(bresol["closing_qty"], 2.0)
        self.assertEqual(bresol["closing_value"], 296.0)

        cystone = next(
            it for it in result["line_items"] if "CYSTONE TAB" in it["product_name"]
        )
        self.assertEqual(cystone["sales_qty"], 53.0)
        self.assertEqual(cystone["sales_value"], 9760.0)
        self.assertEqual(cystone["closing_qty"], 238.0)
        self.assertEqual(cystone["closing_value"], 39080.0)

    @unittest.skipUnless(
        os.path.isfile(r"C:\Users\adity\Downloads\StockAndSalesReport (1).pdf"),
        "live PDF not present",
    )
    def test_live_pdf_optional(self):
        import fitz

        from services.sales_statement_extractor import (
            _parse_medivision_op_purc_nm60d_from_doc,
        )

        path = r"C:\Users\adity\Downloads\StockAndSalesReport (1).pdf"
        doc = fitz.open(path)
        try:
            result = _parse_medivision_op_purc_nm60d_from_doc(
                doc, "StockAndSalesReport (1).pdf"
            )
        finally:
            doc.close()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(
            result["totals"]["extra"]["extraction_method"],
            "medivision_op_purc_sep_aug_sa_val",
        )
        abana = next(
            it
            for it in result["line_items"]
            if "ABANA" in (it.get("product_name") or "")
        )
        self.assertEqual(abana["sales_qty"], 4.0)
        self.assertEqual(abana["sales_value"], 670.0)
        self.assertEqual(abana["closing_qty"], 87.0)
        self.assertEqual(abana["closing_value"], 12928.0)


if __name__ == "__main__":
    unittest.main()
