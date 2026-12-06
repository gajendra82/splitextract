"""SwilERP Op.Bal/Receipt/LastPurc Date/Total/Issue/Shortage/Expiry/Closing/Near PDF tests."""

from __future__ import annotations

import unittest
from pathlib import Path

import fitz

from services.sales_statement_extractor import (
    _apply_total_row_to_result,
    _is_swil_opbal_lastpurc_pdf_text,
    _opbal_layout,
    _parse_statement_total_row,
    empty_line_item,
    empty_result,
    extract_sales_statement,
)
from services.stock_native_resolver import (
    apply_lms_nearexp_pdf_fallback,
    apply_universal_stock_footer_financials,
    force_total_value_into_line_sales_sum,
)

LIVE_PDF = Path(r"C:\Users\adity\Downloads\OCTO HIMALAYA.PDF")


def _run_http_pipeline(raw: bytes, filename: str) -> dict:
    """Mirror /extract-sales-statement extraction + post-processing boundary."""
    result = extract_sales_statement(raw, filename)
    result = apply_lms_nearexp_pdf_fallback(result, file_bytes=raw)
    result = apply_universal_stock_footer_financials(result, file_bytes=raw)
    result = force_total_value_into_line_sales_sum(result)
    return result


def _draw_row(
    page: fitz.Page,
    y: float,
    cells: list[tuple[float, str, bool]],
    fontsize: float = 8.0,
) -> None:
    """Draw word-aligned cells on a synthetic SwilERP PDF page (right=True right-aligns to x)."""
    font = fitz.Font("helv")
    for x, text, right_align in cells:
        if not text:
            continue
        draw_x = x - font.text_length(text, fontsize=fontsize) if right_align else x
        page.insert_text((draw_x, y), text, fontname="helv", fontsize=fontsize)


def _make_synthetic_lastpurc_pdf() -> bytes:
    """Build a synthetic 2-page multi-division SwilERP LastPurc Date PDF with glued packings."""
    doc = fitz.open()
    # Right-edge anchors matching SwilERP portrait printouts.
    col_rx = {
        "op": 211.0,
        "rec": 247.0,
        "date": 283.0,
        "tot": 319.0,
        "iss": 355.0,
        "shrt": 395.0,
        "exp": 435.0,
        "cl": 471.0,
        "near": 511.0,
    }

    def draw_table_hdr(page: fitz.Page, y: float) -> None:
        _draw_row(
            page,
            y,
            [
                (48, "PRODUCT NAME", False),
                (132, "PACKING", False),
                (col_rx["op"], "Op.Bal.", True),
                (col_rx["rec"], "Receipt", True),
                (col_rx["date"], "LastPurc", True),
                (col_rx["tot"], "Total", True),
                (col_rx["iss"], "Issue", True),
                (col_rx["shrt"], "Shortage", True),
                (col_rx["exp"], "Expiry", True),
                (col_rx["cl"], "Closing", True),
                (col_rx["near"], "Near", True),
            ],
        )
        _draw_row(
            page,
            y + 9,
            [
                (col_rx["op"], "Qty.", True),
                (col_rx["rec"], "Qty.", True),
                (col_rx["date"], "Date", True),
                (col_rx["tot"], "Qty.", True),
                (col_rx["iss"], "Qty.", True),
                (col_rx["shrt"], "Qty.", True),
                (col_rx["exp"], "Breakage", True),
                (col_rx["cl"], "Balance", True),
                (col_rx["near"], "Expiry", True),
            ],
        )

    # Page 1: Stockist header + Division 1 + TOTAL
    p1 = doc.new_page(width=612, height=792)
    _draw_row(p1, 100, [(270, "S.B.AGENCY", False)])
    _draw_row(p1, 115, [(236, "CALTEX CHAWK,KISHANGANJ", False)])
    _draw_row(
        p1,
        140,
        [
            (48, "Page No.1", False),
            (180, "Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)", False),
        ],
    )
    _draw_row(p1, 168, [(48, "HIMALAYA ZEAL", False)])
    draw_table_hdr(p1, 198)
    _draw_row(
        p1,
        220,
        [
            (48, "CONFIDO TAB", False),
            (132, "60 T", False),
            (col_rx["op"], "95", True),
            (col_rx["rec"], "0", True),
            (col_rx["date"], "31/08/26", True),
            (col_rx["tot"], "95", True),
            (col_rx["iss"], "25", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "70", True),
            (col_rx["near"], "0", True),
        ],
    )
    _draw_row(
        p1,
        232,
        [
            (48, "DIABECON DS", False),
            (132, "60 TAB", False),
            (col_rx["op"], "1", True),
            (col_rx["rec"], "50", True),
            (col_rx["date"], "28/10/26", True),
            (col_rx["tot"], "51", True),
            (col_rx["iss"], "0", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "51", True),
            (col_rx["near"], "1", True),
        ],
    )
    _draw_row(
        p1,
        244,
        [
            (48, "GALACTOSURE GRAN200GM", False),
            (col_rx["op"], "5", True),
            (col_rx["rec"], "0", True),
            (col_rx["date"], "09/05/26", True),
            (col_rx["tot"], "5", True),
            (col_rx["iss"], "2", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "3", True),
            (col_rx["near"], "0", True),
        ],
    )
    _draw_row(
        p1,
        260,
        [
            (48, "TOTAL", False),
            (col_rx["op"], "12000", True),
            (col_rx["rec"], "5000", True),
            (col_rx["tot"], "17000", True),
            (col_rx["iss"], "4500", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "13500", True),
            (col_rx["near"], "120", True),
        ],
    )

    # Page 2: Division 2 + glued pack + blank date (/ /) + zero-movement row + TOTAL + GRAND TOTAL
    p2 = doc.new_page(width=612, height=792)
    _draw_row(
        p2,
        100,
        [
            (48, "Page No.2", False),
            (180, "Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)", False),
        ],
    )
    _draw_row(p2, 125, [(48, "HIMALAYA", False)])
    draw_table_hdr(p2, 145)
    _draw_row(
        p2,
        170,
        [
            (48, "RUMALAYA LINIMENT60", False),
            (142, "ML", False),
            (col_rx["op"], "1", True),
            (col_rx["rec"], "0", True),
            (col_rx["date"], "05/10/24", True),
            (col_rx["tot"], "1", True),
            (col_rx["iss"], "0", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "1", True),
            (col_rx["near"], "0", True),
        ],
    )
    _draw_row(
        p2,
        182,
        [
            (48, "SEPTILIN DROPS", False),
            (132, "60 ML", False),
            (col_rx["op"], "0", True),
            (col_rx["rec"], "0", True),
            (col_rx["date"], "/  /", True),
            (col_rx["tot"], "0", True),
            (col_rx["iss"], "0", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "0", True),
            (col_rx["near"], "0", True),
        ],
    )
    _draw_row(
        p2,
        200,
        [
            (48, "TOTAL", False),
            (col_rx["op"], "89", True),
            (col_rx["rec"], "0", True),
            (col_rx["tot"], "89", True),
            (col_rx["iss"], "0", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "89", True),
            (col_rx["near"], "0", True),
        ],
    )
    _draw_row(
        p2,
        220,
        [
            (48, "GRAND TOTAL", False),
            (col_rx["op"], "12089", True),
            (col_rx["rec"], "5000", True),
            (col_rx["tot"], "17089", True),
            (col_rx["iss"], "4500", True),
            (col_rx["shrt"], "0", True),
            (col_rx["exp"], "0", True),
            (col_rx["cl"], "13589", True),
            (col_rx["near"], "120", True),
        ],
    )
    _draw_row(
        p2,
        238,
        [(48, "Powered By SwilERP for Retail, Distribution & Chain Stores", False)],
    )
    raw = doc.tobytes()
    doc.close()
    return raw


class TestSwilOpbalLastpurcPdf(unittest.TestCase):
    def test_gate_accepts_lastpurc_and_rejects_other_swil_layouts(self):
        lastpurc_hdr = (
            "S.B.AGENCY\n"
            "Page No.1 Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)\n"
            "PRODUCT NAME PACKING Op.Bal. Receipt LastPurc Total Issue Shortage Expiry Closing Near\n"
            "Qty. Qty. Date Qty. Qty. Qty. Breakage Balance Expiry\n"
        )
        self.assertTrue(_is_swil_opbal_lastpurc_pdf_text(lastpurc_hdr))
        self.assertFalse(
            _is_swil_opbal_lastpurc_pdf_text(
                lastpurc_hdr.replace("Shortage", "Rcpt Oth")
            )
        )
        self.assertFalse(
            _is_swil_opbal_lastpurc_pdf_text(
                lastpurc_hdr.replace("Shortage", "Retrn")
            )
        )
        self.assertFalse(
            _is_swil_opbal_lastpurc_pdf_text(
                lastpurc_hdr.replace("PACKING", "Tax Rate PACKING")
            )
        )
        self.assertFalse(
            _is_swil_opbal_lastpurc_pdf_text(
                lastpurc_hdr.replace("LastPurc", "Dump Stock")
            )
        )

    def test_total_row_shortage_expiry_closing_promotes_money_footer(self):
        text = (
            "S.B.AGENCY\n"
            "Sales & Stock Statement(From 01/10/2026 Upto 31/10/2026)\n"
            "PRODUCT NAME PACKING Op.Bal. Receipt LastPurc Total Issue Shortage Expiry Closing Near\n"
            "Qty. Qty. Date Qty. Qty. Qty. Breakage Balance Expiry\n"
            "GRAND TOTAL 446914 213233 660147 235873 0 0 445824 11493\n"
        )
        self.assertEqual(_opbal_layout(text), "issue_shortage_expiry_closing")
        parsed = _parse_statement_total_row(text)
        self.assertIsNotNone(parsed)
        self.assertEqual(
            parsed["total_row_format"],
            "opbal_receipt_total_issue_shortage_expiry_closing",
        )
        self.assertEqual(parsed["opening_qty"], 446914.0)
        self.assertEqual(parsed["receipts_qty"], 213233.0)
        self.assertEqual(parsed["sales_qty"], 235873.0)
        self.assertEqual(parsed["shortage_qty"], 0.0)
        self.assertEqual(parsed["expiry_breakage_qty"], 0.0)
        self.assertEqual(parsed["closing_qty"], 445824.0)
        self.assertEqual(parsed["near_expiry_qty"], 11493.0)

        result = empty_result("octo.pdf", "pdf")
        it = empty_line_item()
        it["product_name"] = "CONFIDO TAB"
        it["opening_qty"] = 3126.0
        it["receipts_qty"] = 1540.0
        it["sales_qty"] = 1367.0
        it["closing_qty"] = 3299.0
        result["line_items"] = [it]

        out = _apply_total_row_to_result(result, text)
        totals = out["totals"]
        extra = totals["extra"]
        self.assertEqual(totals["sales_qty"], 1367.0)
        self.assertEqual(totals["closing_qty"], 3299.0)
        self.assertEqual(totals["sales_value"], 235873.0)
        self.assertEqual(totals["closing_value"], 445824.0)
        self.assertEqual(extra["opening_value"], 446914.0)
        self.assertEqual(extra["receipts_value"], 213233.0)
        self.assertEqual(extra["line_sales_value_sum"], 235873.0)
        self.assertEqual(extra["line_closing_value_sum"], 445824.0)
        self.assertEqual(extra["total_value_row_source"], "footer_total_as_value")

    def test_synthetic_pdf_extracts_all_rows_glued_packs_and_money_footer(self):
        raw = _make_synthetic_lastpurc_pdf()
        result = _run_http_pipeline(raw, "octo_synthetic.pdf")

        self.assertEqual(result["stockist_name"], "S.B.AGENCY")
        self.assertEqual(result["stockist_address"], "CALTEX CHAWK,KISHANGANJ")
        self.assertEqual(result["period_from"], "2026-10-01")
        self.assertEqual(result["period_to"], "2026-10-31")

        items = result.get("line_items") or []
        self.assertEqual(len(items), 5)
        by_name = {i["product_name"]: i for i in items}
        self.assertNotIn("TOTAL", by_name)
        self.assertNotIn("GRAND TOTAL", by_name)
        self.assertEqual(by_name["CONFIDO TAB"]["packing"], "60 T")
        self.assertEqual(by_name["GALACTOSURE GRAN"]["packing"], "200GM")
        self.assertEqual(by_name["RUMALAYA LINIMENT"]["packing"], "60 ML")
        self.assertEqual(by_name["SEPTILIN DROPS"]["opening_qty"], 0.0)
        self.assertEqual(by_name["SEPTILIN DROPS"]["closing_qty"], 0.0)
        self.assertEqual(by_name["DIABECON DS"]["extra"]["near_expiry_qty"], 1.0)

        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(extra["extraction_method"], "swil_opbal_lastpurc_pdf")
        self.assertEqual(totals["opening_qty"], 102.0)
        self.assertEqual(totals["receipts_qty"], 50.0)
        self.assertEqual(totals["sales_qty"], 27.0)
        self.assertEqual(totals["closing_qty"], 125.0)
        self.assertEqual(totals["sales_value"], 4500.0)
        self.assertEqual(totals["closing_value"], 13589.0)
        self.assertEqual(extra["opening_value"], 12089.0)
        self.assertEqual(extra["receipts_value"], 5000.0)
        self.assertEqual(extra["line_sales_value_sum"], 4500.0)
        self.assertEqual(extra["line_closing_value_sum"], 13589.0)
        self.assertEqual(extra["stock_identity_fail_count"], 0)
        self.assertTrue((extra.get("stock_validation") or {}).get("is_valid"))
        self.assertTrue((extra.get("financial_validation") or {}).get("is_valid"))
        self.assertEqual(extra.get("gemini_fallback"), "not_called")

    def test_live_octo_himalaya_pdf(self):
        if not LIVE_PDF.exists():
            self.skipTest("live OCTO HIMALAYA PDF missing")
        result = _run_http_pipeline(LIVE_PDF.read_bytes(), LIVE_PDF.name)

        self.assertEqual(result["stockist_name"], "S.B.AGENCY")
        self.assertEqual(result["stockist_address"], "CALTEX CHAWK,KISHANGANJ")
        self.assertEqual(result["period_from"], "2026-10-01")
        self.assertEqual(result["period_to"], "2026-10-31")

        items = result.get("line_items") or []
        self.assertEqual(len(items), 80)
        by_name = {i["product_name"]: i for i in items}
        self.assertIn("CONFIDO TAB", by_name)
        self.assertEqual(by_name["CONFIDO TAB"]["opening_qty"], 95.0)
        self.assertEqual(by_name["CONFIDO TAB"]["sales_qty"], 25.0)
        self.assertEqual(by_name["CONFIDO TAB"]["closing_qty"], 70.0)
        self.assertEqual(by_name["RUMALAYA LINIMENT"]["packing"], "60 ML")
        self.assertEqual(by_name["GALACTOSURE GRAN"]["packing"], "200GM")
        self.assertEqual(by_name["HIORA-D TOOTHPASTE"]["packing"], "100GM")
        self.assertEqual(by_name["LIV 52 DS SUGAR FREE"]["packing"], "100ML")
        self.assertEqual(by_name["HIMCOCID SF BANANA"]["packing"], "200 ML")
        self.assertEqual(by_name["OPHTHACARE EYE D"]["packing"], "10ML")
        self.assertEqual(by_name["TENTEX FORTE TAB"]["packing"], "1X10")

        totals = result["totals"]
        extra = totals["extra"]
        self.assertEqual(extra["extraction_method"], "swil_opbal_lastpurc_pdf")
        self.assertEqual(totals["opening_qty"], 3126.0)
        self.assertEqual(totals["receipts_qty"], 1540.0)
        self.assertEqual(totals["sales_qty"], 1367.0)
        self.assertEqual(totals["closing_qty"], 3299.0)
        self.assertEqual(totals["sales_value"], 235873.0)
        self.assertEqual(totals["closing_value"], 445824.0)
        self.assertEqual(extra["opening_value"], 446914.0)
        self.assertEqual(extra["receipts_value"], 213233.0)
        self.assertEqual(extra["purchase_value"], 213233.0)
        self.assertEqual(extra["line_sales_value_sum"], 235873.0)
        self.assertEqual(extra["line_closing_value_sum"], 445824.0)
        self.assertEqual(extra["near_expiry_value"], 11493.0)
        self.assertEqual(extra["stock_identity_fail_count"], 0)
        self.assertTrue((extra.get("stock_validation") or {}).get("is_valid"))
        self.assertTrue((extra.get("financial_validation") or {}).get("is_valid"))
        self.assertEqual(extra.get("gemini_fallback"), "not_called")


if __name__ == "__main__":
    unittest.main()
