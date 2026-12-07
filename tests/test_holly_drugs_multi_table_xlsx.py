"""Regression: multi-table PDF-to-XLSX Marg STOCK & SALES ANALYSIS (Table 1..6)."""

from __future__ import annotations

import io
import unittest

from openpyxl import Workbook

from services.sales_statement_extractor import extract_sales_statement


def _build_holly_style_xlsx() -> bytes:
    """Build a synthetic Table 1..Table 6 Marg STOCK & SALES ANALYSIS workbook.

    Mirrors every structural hazard from Holly Drugs PDF-to-XLSX exports:
    - Table 1 wrapped header A1:N1, split title A2:C2 + D2:K2, CODE+OPENING merged C3:D3,
      merged A:B data rows, separate PACKING column under OPENING, company banner row,
      and a no-packing row ("METHI TAB").
    - Table 2 merged E:F data spacer column, page-1 cumulative Total Quantity / Value in Rs.,
      repeated multi-line header Continued ..2 + (-1..-8) subheader, continuation items.
    - Table 3 dense 12-column continuation without spacers + page-2 Total Quantity.
    - Table 4 single-cell Value in Rs. summary string, page-3 header, E:F merged items.
    - Table 5 J:K merged items -> page-3 totals -> page-4 header -> I:J shifted merges
      including negative opening/closing balance (-28 -> -35) and purchase_return.
    - Table 6 dense 12-column continuation + Grand Quantity and Value in Rs. footers.
    """
    wb = Workbook()

    # Table 1
    ws1 = wb.active
    ws1.title = "Table 1"
    ws1.append(
        [
            "HOLLY DRUGS PVT. LTD.\n"
            "SCO 117-118,BASEMENT, SECTOR 17-B CHANDIGARH.\n"
            "Phone : 9814301396 E-Mail : hollydrugs@gmail.com GSTIN : 04AABCH8895A1ZN",
        ]
        + [None] * 13
    )
    ws1.merge_cells("A1:N1")
    ws1.append(
        [
            "STOCK & SALES ANALYSIS",
            None,
            None,
            "(HIMALAYA DRUG CO) 01-10-2026 - 31-10-2026  Store :   Reorder : Sale X 1.50",
        ]
        + [None] * 10
    )
    ws1.merge_cells("A2:C2")
    ws1.merge_cells("D2:K2")
    ws1.append(
        [
            "CODE",
            "ITEM DESCRIPTION",
            "OPENING",
            None,
            "SALE",
            None,
            "REPL./",
            "TOTAL",
            "PURCHASE",
            None,
            "REPL./",
            "CLOSING",
            "RE-",
            None,
        ]
    )
    ws1.merge_cells("C3:D3")
    ws1.merge_cells("E3:F3")
    ws1.merge_cells("I3:J3")
    ws1.append(
        [
            None,
            None,
            None,
            "STOCK",
            "PURCHASES",
            "RETURN",
            "OTHERS",
            "STOCK",
            "SALES",
            "RETURN",
            "OTHERS",
            "STOCK",
            "ORDER",
            None,
        ]
    )
    ws1.merge_cells("A4:B4")
    ws1.append(["HIMALAYA DRUG CO"] + [None] * 13)
    ws1.merge_cells("A5:B5")
    ws1.append(["AACTARIL SOAP", None, "75G", 0, 0, 0, 0, 0, 0, 0, 0, 0, "-", None])
    ws1.merge_cells("A6:B6")
    ws1.append(["ABANA TABS(SC)60'S", None, "60'S", 31, 100, 0, 0, 131, 46, 0, 0, 85, "-", None])
    ws1.merge_cells("A7:B7")
    ws1.append(["METHI TAB", None, None, 5, 0, 0, 0, 5, 0, 0, 0, 5, "-", None])
    ws1.merge_cells("A8:B8")

    # Table 2: merged A:B and E:F + page 1 subtotal + repeated Page 2 header
    ws2 = wb.create_sheet("Table 2")
    ws2.append(["EVECARE SYP 200ML", None, "200ML", 18, 28, None, 0, 0, 46, 17, 0, 0, 29, "-", None])
    ws2.merge_cells("A1:B1")
    ws2.merge_cells("E1:F1")
    ws2.append(["HIMCOCID-SF SUSP MF", None, "200ML", -14, 0, None, 0, 0, -14, 0, 0, 0, -14, 14, None])
    ws2.merge_cells("A2:B2")
    ws2.merge_cells("E2:F2")
    ws2.append(["Total Quantity", None, None, 40, 128, None, 0, 0, 168, 63, 0, 0, 105, 14, None])
    ws2.merge_cells("A3:B3")
    ws2.merge_cells("E3:F3")
    ws2.append(["Value in Rs.", None, None, 1000, 2000, None, 0, 0, 3000, 1500, 0, 0, 1800, 100, None])
    ws2.merge_cells("A4:B4")
    ws2.merge_cells("E4:F4")
    ws2.append(
        [
            "HOLLY DRUGS PVT. LTD. HIMALAYA DRUG CO\nSTOCK & SALES ANALYSIS  (HIMALAYA DRUG CO)",
            None,
            None,
            None,
            None,
            "Continued ..2\nPage No..2",
        ]
        + [None] * 9
    )
    ws2.append(["Store :                                                  Reorder : Sale X 1.50"] + [None] * 14)
    ws2.append(
        [
            "CODE",
            "ITEM DESCRIPTION",
            "OPENING STOCK",
            None,
            "PURCHASES",
            None,
            "SALE RETURN",
            "REPL./ OTHERS",
            "TOTAL STOCK",
            "SALES",
            "PURCHASE RETURN",
            "REPL./ OTHERS",
            "CLOSING STOCK",
            "RE-ORDER",
            None,
        ]
    )
    ws2.append([None, None, None, -1, -2, None, -3, -4, "(5=1+2+3+4)", -6, -7, -8, "(5-6+7+8)", None, None])
    ws2.append(["HIMCOLIN  GEL", None, "30G", 0, 0, None, 0, 0, 0, 0, 0, 0, 0, "-", None])
    ws2.merge_cells("A9:B9")
    ws2.merge_cells("E9:F9")

    # Table 3: dense 12 columns + zero-qty duplicate names distinguished by pack
    ws3 = wb.create_sheet("Table 3")
    ws3.append(["HIORA TOOTHPASTE", "100G", 0, 0, 0, 0, 0, 0, 0, 0, 0, "-"])
    ws3.append(["HIORA TOOTHPASTE", "50G", 0, 0, 0, 0, 0, 0, 0, 0, 0, "-"])
    ws3.append(["Total Quantity", None, 40, 128, 0, 0, 168, 63, 0, 0, 105, 14])

    # Table 4: single-cell Value in Rs. line + Page 3 header + item
    ws4 = wb.create_sheet("Table 4")
    ws4.append(
        [
            "Value in Rs.                                  1000    2000        0        0    3000    1500        0        0    1800    100"
        ]
        + [None] * 14
    )
    ws4.append(
        [
            "HOLLY DRUGS PVT. LTD. HIMALAYA DRUG CO\nSTOCK & SALES ANALYSIS  (HIMALAYA DRUG CO)",
            None,
            None,
            None,
            None,
            "Continued ..3\nPage No..3",
        ]
        + [None] * 9
    )
    ws4.append(
        [
            "CODE",
            "ITEM DESCRIPTION",
            "OPENING STOCK",
            None,
            "PURCHASES",
            None,
            "SALE RETURN",
            "REPL./ OTHERS",
            "TOTAL STOCK",
            "SALES",
            "PURCHASE RETURN",
            "REPL./ OTHERS",
            "CLOSING STOCK",
            "RE-ORDER",
            None,
        ]
    )
    ws4.append([None, None, None, -1, -2, None, -3, -4, "(5=1+2+3+4)", -6, -7, -8, "(5-6+7+8)", None, None])
    ws4.append(["PILEX FORTE TAB", None, "1*56", 20, 0, None, 2, 0, 22, 8, 2, 0, 12, "-", None])
    ws4.merge_cells("A5:B5")
    ws4.merge_cells("E5:F5")

    # Table 5: J:K merged block + page 3 totals + page 4 header + I:J merged block
    ws5 = wb.create_sheet("Table 5")
    ws5.append(["LIV 52 TABS", None, "100'S", -28, 100, None, 1, 0, 73, 108, None, 0, 0, -35, "-", None])
    ws5.merge_cells("A1:B1")
    ws5.merge_cells("E1:F1")
    ws5.merge_cells("J1:K1")
    ws5.append(["Total Quantity", None, None, 32, 228, None, 3, 0, 263, 179, None, 2, 0, 82, 14, None])
    ws5.merge_cells("A2:B2")
    ws5.merge_cells("E2:F2")
    ws5.merge_cells("J2:K2")
    ws5.append(["Value in Rs.", None, None, 4000, 12000, None, 450, 0, 16450, 9500, None, 216, 0, 6734, 900, None])
    ws5.merge_cells("A3:B3")
    ws5.merge_cells("E3:F3")
    ws5.merge_cells("J3:K3")
    ws5.append(
        [
            "HOLLY DRUGS PVT. LTD. HIMALAYA DRUG CO\nSTOCK & SALES ANALYSIS  (HIMALAYA DRUG CO)",
            None,
            None,
            None,
            None,
            "Continued ..4\nPage No..4",
        ]
        + [None] * 10
    )
    ws5.append(
        [
            "CODE",
            "ITEM DESCRIPTION",
            "OPENING STOCK",
            None,
            "PURCHASES",
            None,
            "SALE RETURN",
            "REPL./ OTHERS",
            "TOTAL STOCK",
            None,
            "SALES",
            "PURCHASE RETURN",
            "REPL./ OTHERS",
            "CLOSING STOCK",
            "RE-ORDER",
            None,
        ]
    )
    ws5.append(["TRIPHALA TAB", None, "60'S", 60, 0, None, 0, 0, 60, None, 24, 0, 0, 36, "-", None])
    ws5.merge_cells("A6:B6")
    ws5.merge_cells("E6:F6")
    ws5.merge_cells("I6:J6")

    # Table 6: dense 12 cols + Grand Quantity and Value in Rs.
    # Item sums across all 10 SKUs:
    # op = 0+31+5+18-14+0+0+0+20-28+60 = 92
    # pur = 0+100+0+28+0+0+0+0+0+100+0 = 228
    # sret = 0+0+0+0+0+0+0+0+2+1+0 = 3
    # tot = 92 + 228 + 3 = 323
    # sales = 0+46+0+17+0+0+0+0+8+108+24 = 203
    # pret = 0+0+0+0+0+0+0+0+2+0+0 = 2
    # cl = 323 - 203 - 2 = 118
    ws6 = wb.create_sheet("Table 6")
    ws6.append(["YASHTIMADHU TAB", "60'S", 10, 0, 0, 0, 10, 2, 0, 0, 8, "-"])
    # Adding YASHTIMADHU TAB: op=102, pur=228, sret=3, tot=333, sales=205, pret=2, cl=126
    ws6.append(["Quantity", None, 102, 228, 3, 0, 333, 205, 2, 0, 126, 612])
    ws6.append(["Value in Rs.", None, 15511, 20157, 2288, 0, 37956, 31062, 216, 0, 18461, 9712])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestHollyMultiTableStockAndSalesXlsx(unittest.TestCase):
    def test_consolidates_all_tables_and_reconciles(self):
        result = extract_sales_statement(_build_holly_style_xlsx(), "holly_drugs.xlsx")
        extra = (result.get("totals") or {}).get("extra") or {}

        self.assertEqual(extra.get("extraction_method"), "marg_sale_purchase_analysis")
        self.assertEqual(result.get("stockist_name"), "HOLLY DRUGS PVT. LTD.")
        self.assertIn("SECTOR 17-B CHANDIGARH", result.get("stockist_address") or "")
        self.assertEqual(result.get("company_name"), "HIMALAYA DRUG CO")
        self.assertEqual(result.get("period_from"), "2026-10-01")
        self.assertEqual(result.get("period_to"), "2026-10-31")
        self.assertEqual(result.get("report_title"), "STOCK & SALES ANALYSIS")
        self.assertEqual(
            extra.get("consolidated_sheets"),
            ["Table 1", "Table 2", "Table 3", "Table 4", "Table 5", "Table 6"],
        )

        items = result["line_items"]
        self.assertEqual(len(items), 12)
        names = [i["product_name"] for i in items]
        self.assertNotIn("HIMALAYA DRUG CO", names)
        self.assertNotIn("Quantity", names)
        self.assertNotIn("Total Quantity", names)
        self.assertNotIn("Value in Rs.", names)

        by_key = {(i["product_name"], i.get("packing")): i for i in items}
        self.assertEqual(by_key[("AACTARIL SOAP", "75G")]["opening_qty"], 0.0)
        abana = by_key[("ABANA TABS(SC)60'S", "60'S")]
        self.assertEqual((abana["opening_qty"], abana["receipts_qty"], abana["sales_qty"], abana["closing_qty"]), (31.0, 100.0, 46.0, 85.0))
        self.assertEqual(by_key[("METHI TAB", None)]["opening_qty"], 5.0)

        # Table 2 merged E:F must not duplicate purchases=28
        evecare = by_key[("EVECARE SYP", "200ML")]
        self.assertEqual((evecare["opening_qty"], evecare["receipts_qty"], evecare["sales_qty"], evecare["closing_qty"]), (18.0, 28.0, 17.0, 29.0))
        # Negative opening & closing preserved cleanly
        him = by_key[("HIMCOCID-SF SUSP MF", "200ML")]
        self.assertEqual((him["opening_qty"], him["closing_qty"], him["reorder_qty"]), (-14.0, -14.0, 14.0))

        # Distinct zero-qty packings in Table 3 kept separate
        self.assertIn(("HIORA TOOTHPASTE", "100G"), by_key)
        self.assertIn(("HIORA TOOTHPASTE", "50G"), by_key)

        # Purchase return in Table 4
        pilex = by_key[("PILEX FORTE TAB", "1*56")]
        self.assertEqual((pilex["sales_return_qty"], pilex["purchase_return_qty"], pilex["closing_qty"]), (2.0, 2.0, 12.0))

        # Table 5 shifted merges (J:K before header, I:J after header)
        liv = by_key[("LIV 52 TABS", "100'S")]
        self.assertEqual((liv["opening_qty"], liv["receipts_qty"], liv["sales_return_qty"], liv["sales_qty"], liv["closing_qty"]), (-28.0, 100.0, 1.0, 108.0, -35.0))
        self.assertEqual(by_key[("TRIPHALA TAB", "60'S")]["sales_qty"], 24.0)
        self.assertEqual(by_key[("YASHTIMADHU TAB", "60'S")]["closing_qty"], 8.0)

        # Grand totals from Table 6 win over earlier page subtotals
        totals = result["totals"]
        self.assertEqual(totals["opening_qty"], 102.0)
        self.assertEqual(totals["receipts_qty"], 228.0)
        self.assertEqual(totals["sales_return_qty"], 3.0)
        self.assertEqual(totals["sales_qty"], 205.0)
        self.assertEqual(totals["purchase_return_qty"], 2.0)
        self.assertEqual(totals["closing_qty"], 126.0)
        self.assertEqual(extra["opening_value"], 15511.0)
        self.assertEqual(extra["purchase_value"], 20157.0)
        self.assertEqual(extra["sales_return_value"], 2288.0)
        self.assertEqual(extra["purchase_return_value"], 216.0)
        self.assertEqual(totals["sales_value"], 31062.0)
        self.assertEqual(totals["closing_value"], 18461.0)

        self.assertEqual(extra.get("stock_identity_fail_count"), 0)
        self.assertTrue((extra.get("stock_validation") or {}).get("is_valid"))
        self.assertTrue((extra.get("financial_validation") or {}).get("is_valid"))
        self.assertTrue((extra.get("source_reconciliation") or {}).get("is_valid"))
        self.assertEqual((extra.get("shadow_row_classification") or {}).get("valid_ratio"), 1.0)

    def test_does_not_merge_conflicting_company_sheet(self):
        wb = Workbook()
        ws1 = wb.active
        ws1.title = "Table 1"
        ws1.append(["TEST PHARMA"])
        ws1.append(["STOCK & SALES ANALYSIS  (HIMALAYA DRUG CO) 01-10-2026 - 31-10-2026"])
        ws1.append(["CODE", "ITEM DESCRIPTION", "OPENING", None, "SALE", None, "REPL./", "TOTAL", "PURCHASE", None, "REPL./", "CLOSING", "RE-"])
        ws1.append([None, None, None, "STOCK", "PURCHASES", "RETURN", "OTHERS", "STOCK", "SALES", "RETURN", "OTHERS", "STOCK", "ORDER"])
        ws1.append(["ABANA TAB", None, "60'S", 10, 0, 0, 0, 10, 2, 0, 0, 8, "-"])

        ws2 = wb.create_sheet("Table 2")
        ws2.append(["STOCK & SALES ANALYSIS  (HIMALAYA ZEAL) 01-10-2026 - 31-10-2026"])
        ws2.append(["CONFIDO TAB", "60'S", 20, 0, 0, 0, 20, 5, 0, 0, 15, "-"])

        buf = io.BytesIO()
        wb.save(buf)
        result = extract_sales_statement(buf.getvalue(), "split_companies.xlsx")
        extra = (result.get("totals") or {}).get("extra") or {}
        self.assertEqual(len(result["line_items"]), 1)
        self.assertEqual(result["line_items"][0]["product_name"], "ABANA TAB")
        self.assertIsNone(extra.get("consolidated_sheets"))


if __name__ == "__main__":
    unittest.main()
