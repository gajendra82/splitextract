"""Client 11 fallbacks: ZEAL opening/primary/sale/closing quantity sheet and the
shifted row on the LMS / NEAREXP sheet. Synthetic PDFs, no client data."""
import pytest

fitz = pytest.importorskip("fitz")

from services.stock_format_fallbacks import pdf_final_value_fallback, pdf_format_fallback


def _pdf(lines):
    doc = fitz.open()
    page = doc.new_page(width=900, height=800)
    for at, line in enumerate(lines):
        page.insert_text((40, 40 + at * 14), line, fontname="cour", fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


ZEAL_HEADER = "ITEM DESCRIPTION <==OPENING==<>==PRIMARY==<>===SALE===><==CLOSING==>"


def test_opening_primary_sale_closing_reads_every_row():
    data = _pdf([ZEAL_HEADER, "AACTARIL SOAP 75G 0 0 0 0", "LIV.52 SYRUP 200ml 90 7 80 17",
                 "OPHTHACARE DROPS 10ml -36 0 0 -36", "TOTAL 54 7 80 -19"])
    out = pdf_format_fallback({"line_items": []}, data, "a.pdf")
    assert [r["sales_qty"] for r in out["line_items"]] == [0.0, 80.0, 0.0]
    assert out["line_items"][1]["product_name"] == "LIV.52 SYRUP 200ml"
    assert out["totals"]["sales_value"] is None


@pytest.mark.parametrize("rows", [
    ["ABANA 1 0 0 1", "TOTAL 1 0 5 1"],   # printed total does not match
    ["ABANA 1 0 0 3", "TOTAL 1 0 0 3"],   # row does not balance
    ["ABANA 1 0 0 1"],                    # no total row
])
def test_opening_primary_sale_closing_leaves_result_alone(rows):
    result = {"line_items": []}
    assert pdf_format_fallback(result, _pdf([ZEAL_HEADER] + rows), "a.pdf") is result


LMS_HEADER = "PRODUCT OPENING PURCHASE LMS SALES CLOSING NEAREXP"


def _lms_result(first):
    jar = {"product_name": "Jar", "packing": "5", "opening_qty": 0.0, "receipts_qty": 0.0,
           "sales_qty": 5.0, "closing_qty": 4.0}
    return {"line_items": [first, jar],
            "totals": {"sales_value": 10.0, "sales_qty": 7.0,
                       "extra": {"extraction_method": "pdf_words_lms_qty", "sales_qty": 7.0}}}


def _abana(sales=2.0):
    return {"product_name": "Abana Tab.", "packing": "60'S", "opening_qty": 31.0,
            "receipts_qty": 0.0, "sales_qty": sales, "closing_qty": 29.0}


LMS_LINES = [LMS_HEADER, "Abana Tab. 60'S 31 - 2 2 29 -", "Baby Care Gift Jar Jar 5 - - - 5 4"]


def test_lms_nearexp_shifted_row_is_repaired():
    out = pdf_format_fallback(_lms_result(_abana()), _pdf(LMS_LINES), "b.pdf")
    jar = out["line_items"][1]
    assert (jar["opening_qty"], jar["sales_qty"], jar["closing_qty"]) == (5.0, 0.0, 5.0)
    assert jar["product_name"] == "Baby Care Gift Jar"
    assert out["totals"]["sales_qty"] == 2.0 and out["totals"]["sales_value"] == 10.0


def test_lms_nearexp_other_disagreement_leaves_file_alone():
    result = _lms_result(_abana(sales=9.0))
    out = pdf_format_fallback(result, _pdf(LMS_LINES), "b.pdf")
    assert out["line_items"] == result["line_items"]


ORIC_HEADER = "ITEM DESCRIPTION OPENING RECEIPT ISSUE CLOSING M.EXP"


def _oric_result():
    row = {"product_name": "BONNISAN LIQUID", "packing": "200ML", "opening_qty": 27.0,
           "receipts_qty": 0.0, "sales_qty": 3.0, "closing_qty": 24.0}
    return {"line_items": [row],
            "totals": {"extra": {"extraction_method": "pdf_words_free_columns", "sales_qty": 3.0}}}


def test_oric_adds_only_the_dropped_rows():
    result = _oric_result()
    data = _pdf([ORIC_HEADER, "BONNISAN LIQUID 200ML 27 0 3 24 12/27",
                 "LIV-52 DS TABLETS 60'S 8 0 14 -6", "TOTAL 35 0 17 18"])
    out = pdf_format_fallback(result, data, "c.pdf")
    assert out["line_items"][0] is result["line_items"][0]
    added = out["line_items"][1]
    assert (added["product_name"], added["packing"], added["sales_qty"], added["closing_qty"]) == (
        "LIV-52 DS TABLETS", "60'S", 14.0, -6.0)
    assert out["totals"]["extra"]["sales_qty"] == 17.0


@pytest.mark.parametrize("lines", [
    ["BONNISAN LIQUID 200ML 27 0 3 24", "ABANA 8 0 1 9"],     # a row does not balance
    ["BONNISAN LIQUID 200ML 27 0 5 22", "ABANA 8 0 1 7"],     # read row not printed
])
def test_oric_leaves_result_alone(lines):
    result = _oric_result()
    out = pdf_format_fallback(result, _pdf([ORIC_HEADER] + lines), "c.pdf")
    assert out["line_items"] == result["line_items"]


def _grid(rows):
    """PDF with each cell right-aligned at its own x (like the printed exports)."""
    doc = fitz.open()
    page = doc.new_page(width=900, height=600)
    for at, cells in enumerate(rows):
        for x, text, align in cells:
            left = x if align == "l" else x - fitz.get_text_length(text, "cour", 8)
            page.insert_text((left, 40 + at * 14), text, fontname="cour", fontsize=8)
    data = doc.tobytes()
    doc.close()
    return data


def test_pur_sale_stock_puts_each_amount_under_its_heading():
    head = [(20, "Product", "l"), (120, "Pack", "l"), (170, "Op", "r"), (200, "Pur", "r"),
            (232, "Gd.In", "r"), (265, "Tot In", "r"), (293, "Sale", "r"), (359, "Closing", "r"),
            (407, "Purchase", "r"), (453, "Sale", "r"), (516, "Stock", "r")]

    def row(name, closing, *money):
        cells = [(20, name, "l")] + [(x, "0", "r") for x in (179, 208, 237, 265, 295, 325)]
        return cells + [(354, closing, "r")] + list(money)

    data = _grid([head, row("ABANA", "3", (464, "100.00", "r"), (520, "5.00", "r")),
                  row("MINT", "28", (409, "40.00", "r"), (520, "40.00", "r")),
                  [(20, "Total", "l"), (409, "40.00", "r"), (464, "100.00", "r"), (520, "45.00", "r")]])
    old = [{"product_name": "ABANA", "closing_qty": 3.0, "sales_value": 100.0},
           {"product_name": "MINT", "closing_qty": 28.0, "sales_value": 40.0}]
    out = pdf_format_fallback({"line_items": old, "totals": {}}, data, "d.pdf")
    assert [r["sales_value"] for r in out["line_items"]] == [100.0, None]
    assert out["line_items"][1]["extra"]["purchase_value"] == 40.0
    assert out["totals"]["sales_value"] == 100.0


@pytest.mark.parametrize("total", ["150.00", "999.00"])
def test_medivision_sa_cl_values_needs_the_printed_totals(total):
    head = [(20, "Product Name", "l"), (150, "Unit", "l"), (300, "Op", "r"), (340, "Purc", "r"),
            (380, "Sale", "r"), (420, "Sa", "r"), (440, "val", "r"), (480, "Cl", "r"),
            (500, "qty", "r"), (540, "Cl", "r"), (560, "val", "r")]

    def row(name, *cells):
        return [(20, name, "l"), (150, "60TAB", "l")] + [(x, v, "r") for x, v in cells]

    data = _grid([head, row("ARJUNA", (300, "40"), (380, "1"), (440, "150"), (500, "39"), (560, "700")),
                  row("BAEL"),
                  [(20, "Totals", "l"), (440, total, "r"), (560, "700.00", "r")]])
    result = {"line_items": [{"product_name": "ARJUNA", "sales_value": 0.0}], "totals": {}}
    out = pdf_final_value_fallback(result, data, "e.pdf")
    if total == "150.00":
        assert [(r["product_name"], r["sales_qty"], r["closing_qty"]) for r in out["line_items"]] == [
            ("ARJUNA", 1.0, 39.0), ("BAEL", 0.0, 0.0)]
    else:
        assert out is result


def test_keep_read_rows_leaves_balanced_quantities_and_refuses_to_drop_rows():
    from services.stock_format_fallbacks import _keep_read_rows

    def row(name, opening, receipts, sales, closing, **extra):
        return {"product_code": None, "product_name": name, "packing": "60TAB", "opening_qty": opening,
                "receipts_qty": receipts, "sales_qty": sales, "closing_qty": closing, "extra": extra}

    # sales already holds the wholesale issue; the re-read has it in its own column
    items = [row("ARJUNA TAB HIM", 50.0, 0.0, 0.0, 44.0, wholesale_qty=6.0)]
    assert _keep_read_rows([row("ARJUNA TAB HIM", 50.0, 0.0, 6.0, 44.0)], items)
    assert items[0]["sales_qty"] == 6.0 and "wholesale_qty" not in items[0]["extra"]
    assert not _keep_read_rows([row("BAEL TAB", 1.0, 0.0, 0.0, 1.0)], items)
