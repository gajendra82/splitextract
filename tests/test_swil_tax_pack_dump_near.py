"""SwilERP Tax Rate + Packing + Closing/Dump/Near (Apex Agencies)."""

from __future__ import annotations

import unittest
import fitz
from pathlib import Path
from unittest import mock

from services.sales_statement_extractor import (
    _is_swil_stacked_opbal_expiry_near_format,
    _is_swil_tax_pack_dump_near_text,
    _parse_swil_stacked_opbal_expiry_near_statement,
    extract_sales_statement,
)


APEX_PDF = Path(
    r"C:\Users\anuja\Downloads\ZA_2026_August"
    r"\0000700218_2026_08_ZA_18_613_08092026041706.PDF"
)

APEX_HEADER = """
APEX AGENCIES
DHENKIKOTE,
Page No.1
Sales & Stock Statement(From 01/08/2026 Upto 29/08/2026)
HIMALAYA WELLNESS CO (ZANDRA)
PRODUCT NAME
Shelf
Tax
PACKING
Op.Bal.
Receipt
Total
Issue
Closing
Dump
Near
MSR
ID
Rate
Qty.
Qty.
Qty.
Qty.
Balance
Stock
Expiry
Price
ARJUNA TABLETS 60S
5.00
60TAB
11
0
11
11
0
0
0
0.00
"""

# Tax Rate + PACKING + Closing + MSR, Dump/Near not printed (stacked PDF text).
TAX_PACK_MSR_HEADER = """
STOCKIST NAME
COL. ROAD
Page No.1
Sales & Stock Statement(From 01/09/2026 Upto 30/09/2026)
HIMALAYA WELLNESS
PRODUCT NAME        Shelf
Tax
PACKING    Op.Bal.  Receipt
   Total
   Issue  Closing      MSR
ID
Rate
    Qty.
    Qty.
    Qty.
    Qty.  Balance
   Price
BONNISAN DROPS     S24
  5.00
30ML
      25
      50
      75
       5
      70
    0.00
"""

PACK_MSR_NO_TAX_HEADER = """
Sales & Stock Statement(From 01/08/2026 Upto 31/08/2026)
PRODUCT NAME PACKING Op.Bal. Qty. Receipt Qty. Total Qty.
Issue Qty. Closing Balance MSR Price
CYSTONE FORTE TAB 0 174 0 174 62 112 0.00
"""

EXPIRY_NEAR_HEADER = """
MEDIKING
Sales & Stock Statement(From 01/08/2026 Upto 31/08/2026)
HIMALAYA ZEAL
PRODUCT NAME         PACKING
Op.Bal.
Receipt
Total
Issue
Expiry
Closing
Near
Qty.
Breakage  Balance
Expiry
CONFIDO TAB
1X60
0
3
3
2
0
1
0
"""


class TestSwilTaxPackDumpNear(unittest.TestCase):
    def test_gate_accepts_apex_rejects_expiry_near(self):
        self.assertTrue(_is_swil_tax_pack_dump_near_text(APEX_HEADER))
        self.assertFalse(_is_swil_stacked_opbal_expiry_near_format(APEX_HEADER))
        self.assertFalse(_is_swil_tax_pack_dump_near_text(EXPIRY_NEAR_HEADER))
        self.assertTrue(_is_swil_stacked_opbal_expiry_near_format(EXPIRY_NEAR_HEADER))

    def test_gate_msr_without_dump_is_flagged(self):
        with mock.patch.dict("os.environ", {"STOCK_SWIL_TAX_PACK_MSR": "false"}):
            self.assertFalse(_is_swil_tax_pack_dump_near_text(TAX_PACK_MSR_HEADER))
            self.assertFalse(_is_swil_tax_pack_dump_near_text(PACK_MSR_NO_TAX_HEADER))
        with mock.patch.dict("os.environ", {"STOCK_SWIL_TAX_PACK_MSR": "true"}):
            self.assertTrue(_is_swil_tax_pack_dump_near_text(TAX_PACK_MSR_HEADER))
            # PACKING + MSR without Tax Rate stays on the qty-only OpBal path.
            self.assertFalse(_is_swil_tax_pack_dump_near_text(PACK_MSR_NO_TAX_HEADER))
            self.assertFalse(_is_swil_tax_pack_dump_near_text(EXPIRY_NEAR_HEADER))
        # Dump/Near sheets still match with the flag off.
        with mock.patch.dict("os.environ", {"STOCK_SWIL_TAX_PACK_MSR": "false"}):
            self.assertTrue(_is_swil_tax_pack_dump_near_text(APEX_HEADER))

    def test_tax_pack_msr_pdf_maps_issue_not_msr_as_closing(self):
        pdf = Path("debug_uploads/df26a6330cfacb96_THE_HIMALAYA.PDF")
        if not pdf.exists():
            self.skipTest("Tax/PACKING/MSR fixture PDF not present")
        with mock.patch.dict("os.environ", {"STOCK_SWIL_TAX_PACK_MSR": "true"}):
            result = extract_sales_statement(pdf.read_bytes(), "THE HIMALAYA.PDF")
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(extra.get("extraction_method"), "swil_tax_pack_dump_near")
        items = result.get("line_items") or []
        self.assertGreaterEqual(len(items), 100)
        by_name = {i["product_name"]: i for i in items}
        drops = by_name.get("BONNISAN DROPS S24") or next(
            (i for i in items if "BONNISAN DROPS" in (i.get("product_name") or "")),
            None,
        )
        self.assertIsNotNone(drops)
        self.assertEqual(drops["packing"], "30ML")
        self.assertEqual(drops["opening_qty"], 25.0)
        self.assertEqual(drops["receipts_qty"], 50.0)
        self.assertEqual(drops["sales_qty"], 5.0)
        self.assertEqual(drops["closing_qty"], 70.0)
        self.assertNotEqual(drops["closing_qty"], 0.0)
        self.assertEqual((drops.get("extra") or {}).get("total_stock_qty"), 75.0)
        abana = next(
            (i for i in items if (i.get("product_name") or "").startswith("ABANA TAB")),
            None,
        )
        self.assertIsNotNone(abana)
        self.assertEqual(abana["opening_qty"], 97.0)
        self.assertEqual(abana["receipts_qty"], 0.0)
        self.assertEqual(abana["sales_qty"], 0.0)
        self.assertEqual(abana["closing_qty"], 97.0)
        fail = extra.get("stock_identity_fail_count")
        if fail is not None:
            self.assertEqual(fail, 0)

    def test_expiry_near_parser_does_not_claim_apex_text(self):
        self.assertIsNone(
            _parse_swil_stacked_opbal_expiry_near_statement(
                APEX_HEADER, "apex.pdf", "pdf"
            )
        )

    def test_live_apex_pdf_product_names_and_qtys(self):
        if not APEX_PDF.exists():
            self.skipTest("Apex fixture PDF not present")
        result = extract_sales_statement(APEX_PDF.read_bytes(), APEX_PDF.name)
        method = ((result.get("totals") or {}).get("extra") or {}).get(
            "extraction_method"
        )
        self.assertEqual(method, "swil_tax_pack_dump_near")
        self.assertEqual(result.get("stockist_name"), "APEX AGENCIES")
        items = result.get("line_items") or []
        self.assertGreaterEqual(len(items), 70)
        by_name = {i["product_name"]: i for i in items}
        self.assertIn("ARJUNA TABLETS 60S", by_name)
        arjuna = by_name["ARJUNA TABLETS 60S"]
        self.assertEqual(arjuna["packing"], "60TAB")
        self.assertEqual(arjuna["opening_qty"], 11.0)
        self.assertEqual(arjuna["receipts_qty"], 0.0)
        self.assertEqual(arjuna["sales_qty"], 11.0)
        self.assertEqual(arjuna["closing_qty"], 0.0)
        cystone = by_name["CYSTONE TABLETS 60S"]
        self.assertEqual(cystone["opening_qty"], 98.0)
        self.assertEqual(cystone["sales_qty"], 5.0)
        self.assertEqual(cystone["closing_qty"], 93.0)
        # Must not treat packing tokens as product names.
        pack_names = {
            i["product_name"]
            for i in items
            if i["product_name"]
            in {"60TAB", "60 TAB", "30TAB", "100GMS", "10CAP", "30 CAP"}
        }
        self.assertEqual(pack_names, set())
        self.assertFalse(
            any("SwilERP" in (i.get("product_name") or "") for i in items)
        )

    def test_synthetic_apex_multipage_money_footer_and_integer_names(self):
        doc = fitz.open()

        def _draw_hdr(page: fitz.Page, pg_no: int, *, first: bool) -> None:
            y = 40.0
            if first:
                page.insert_text((254.0, y), "APEX AGENCIES", fontsize=10, fontname="helv")
                y += 12.0
                page.insert_text((273.0, y), "DHENKIKOTE,", fontsize=9, fontname="helv")
                y += 14.0
            page.insert_text((67.6, y), f"Page No.{pg_no}", fontsize=8, fontname="helv")
            page.insert_text(
                (188.0, y),
                "Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)",
                fontsize=8,
                fontname="helv",
            )
            page.insert_text((501.3, y), "Nov 1,2026", fontsize=8, fontname="helv")
            y += 22.0
            page.insert_text((67.6, y), "HIMALAYA WELLNESS CO (ZANDRA)", fontsize=10, fontname="helv")
            y += 24.0
            for x, t in (
                (67.6, "PRODUCT NAME"),
                (160.0, "Shelf"),
                (216.7, "Tax"),
                (248.5, "PACKING"),
                (296.4, "Op.Bal."),
                (328.5, "Receipt"),
                (366.8, "Total"),
                (398.9, "Issue"),
                (423.4, "Closing"),
                (463.3, "Dump"),
                (502.4, "Near"),
                (533.0, "MSR"),
            ):
                page.insert_text((x, y), t, fontsize=7.5, fontname="helv")
            y += 8.5
            for x, t in (
                (160.0, "ID"),
                (216.7, "Rate"),
                (305.7, "Qty."),
                (337.4, "Qty."),
                (369.2, "Qty."),
                (400.9, "Qty."),
                (422.6, "Balance"),
                (464.7, "Stock"),
                (497.2, "Expiry"),
                (533.2, "Price"),
            ):
                page.insert_text((x, y), t, fontsize=7.5, fontname="helv")

        right_x1 = [318.1, 349.8, 381.6, 413.3, 445.1, 480.6, 516.0, 547.8]

        def _draw_row(page: fitz.Page, y: float, name: str, tax: str, pack: str, nums: tuple[str, ...]) -> None:
            page.insert_text((67.6, y), name, fontsize=7.5, fontname="helv")
            if tax:
                tw = fitz.get_text_length(tax, fontname="helv", fontsize=7.5)
                page.insert_text((232.5 - tw, y), tax, fontsize=7.5, fontname="helv")
            if pack:
                page.insert_text((248.5, y), pack, fontsize=7.5, fontname="helv")
            for idx, val in enumerate(nums):
                if not val:
                    continue
                tw = fitz.get_text_length(val, fontname="helv", fontsize=7.5)
                page.insert_text((right_x1[idx] - tw, y), val, fontsize=7.5, fontname="helv")

        p1 = doc.new_page(width=595, height=842)
        _draw_hdr(p1, 1, first=True)
        p1_rows = [
            ("ARJUNA TABLETS 60S", "5.00", "60TAB", ("59", "60", "119", "67", "52", "9", "9", "0.00")),
            ("BONNISAN LIQUID 200ML", "5.00", "200 ML", ("249", "1400", "1649", "1434", "215", "171", "0", "0.00")),
            ("EVECARE FORTE LIQUID 200", "5.00", "200ML", ("14", "0", "14", "2", "12", "12", "0", "0.00")),
            ("HIORA-K MOUTH WASH 150", "18.00", "150 ML", ("27", "0", "27", "2", "25", "0", "0", "0.00")),
            ("LIV 52 DS SYRUP (S.F.) 10", "5.00", "100ML", ("70", "0", "70", "0", "70", "70", "0", "0.00")),
        ]
        for i, (nm, tx, pk, nums) in enumerate(p1_rows):
            _draw_row(p1, 138.0 + i * 10.0, nm, tx, pk, nums)

        p2 = doc.new_page(width=595, height=842)
        _draw_hdr(p2, 2, first=False)
        _draw_row(p2, 120.0, "V-GEL 30GM", "5.00", "30 GM", ("18", "0", "18", "0", "18", "18", "0", "0.00"))
        _draw_row(p2, 140.0, "TOTAL", "", "", ("279166", "184373", "463539", "262673", "237541", "185717", "10603"))
        _draw_row(p2, 165.0, "GRAND TOTAL", "", "", ("279166", "184373", "463539", "262673", "237541", "185717", "10603"))
        p2.insert_text((67.6, 178.0), "Powered By SwilERP for Retail, Distribution & Chain Stores", fontsize=8, fontname="helv")

        res = extract_sales_statement(doc.tobytes(), "apex_synthetic.pdf")
        self.assertEqual(res.get("stockist_name"), "APEX AGENCIES")
        self.assertEqual(res.get("stockist_address"), "DHENKIKOTE")
        self.assertEqual(res.get("company_name"), "HIMALAYA WELLNESS CO (ZANDRA)")
        self.assertEqual(res.get("period_from"), "2026-10-01")
        self.assertEqual(res.get("period_to"), "2026-10-31")

        items = res.get("line_items") or []
        self.assertEqual(len(items), 6)
        by_name = {i["product_name"]: i for i in items}
        self.assertIn("EVECARE FORTE LIQUID 200", by_name)
        self.assertIn("HIORA-K MOUTH WASH 150", by_name)
        self.assertIn("LIV 52 DS SYRUP (S.F.) 10", by_name)
        self.assertEqual(by_name["HIORA-K MOUTH WASH 150"]["packing"], "150ML")
        self.assertIsNone(by_name["ARJUNA TABLETS 60S"]["sales_value"])
        self.assertIsNone(by_name["ARJUNA TABLETS 60S"]["closing_value"])

        tot = res.get("totals") or {}
        ex = tot.get("extra") or {}
        self.assertEqual(ex.get("extraction_method"), "swil_tax_pack_dump_near")
        self.assertEqual(tot.get("opening_qty"), 437.0)
        self.assertEqual(tot.get("receipts_qty"), 1460.0)
        self.assertEqual(tot.get("sales_qty"), 1505.0)
        self.assertEqual(tot.get("closing_qty"), 392.0)
        self.assertEqual(tot.get("sales_value"), 262673.0)
        self.assertEqual(tot.get("closing_value"), 237541.0)
        self.assertEqual(ex.get("opening_value"), 279166.0)
        self.assertEqual(ex.get("purchase_value"), 184373.0)
        self.assertEqual(ex.get("total_stock_value"), 463539.0)
        self.assertEqual(ex.get("dump_stock_value"), 185717.0)
        self.assertEqual(ex.get("near_expiry_value"), 10603.0)
        self.assertEqual(ex.get("total_value_row_source"), "footer_total_as_value")
        self.assertEqual(ex.get("gemini_fallback"), "not_called")
        self.assertTrue((ex.get("financial_validation") or {}).get("is_valid"))
        self.assertTrue((ex.get("source_reconciliation") or {}).get("is_valid"))
        self.assertTrue((ex.get("stock_validation") or {}).get("is_valid"))


if __name__ == "__main__":
    unittest.main()
