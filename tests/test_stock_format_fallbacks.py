"""Gates for services/stock_format_fallbacks.py."""

import io

import openpyxl

from services.stock_format_fallbacks import spreadsheet_format_fallback

HEADER = [
    "NameToDisplay", "Strength", "OpStock", "In Stock", "In Stock Value",
    "Out Stock", "Out Stock Value", "Cl.Stock As On", "Cl.Value",
]


def _book(header):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["SOME STOCKIST"])
    ws.append(["(From 1/11/2026 Upto 30/11/2026)"])
    ws.append(header)
    ws.append(["PRODUCT A", "100 ML", 10, 5, 50, 4, 400, 11, 1100])
    ws.append(["PRODUCT B", "60 TAB", None, 8, 80, 3, 300, 5, 500])
    ws.append(["Grand Total", None, 10, 13, 130, 7, 700, 16, 1600])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _run(header, result):
    return spreadsheet_format_fallback(result, _book(header), "a.xlsx", ".xlsx")


def test_exact_header_reads_rows_including_blank_opening():
    out = _run(HEADER, {"line_items": []})
    assert [i["sales_qty"] for i in out["line_items"]] == [4, 3]
    assert out["totals"]["sales_value"] == 700
    assert out["period_from"] == "2026-11-01"


def test_result_with_lines_is_returned_untouched():
    result = {"line_items": [{"product_name": "kept"}]}
    assert _run(HEADER, result) is result


def test_extra_column_does_not_match():
    result = {"line_items": []}
    assert _run(HEADER + ["Remarks"], result) is result
