"""Gates for the header-driven PDF table reader in services/stock_format_fallbacks.py."""

import fitz

from services.stock_format_fallbacks import pdf_format_fallback

HEADER = ("PRODUCT NAME PACK OPSTK RCPT OCT2026 SALES ADJ CLSSTK "
          "STOCKVAL SALEVALUE ORDER EXPSTK EXP").split()
# product, pack, op, rcpt, lms, sales, adj, cls, stockval, saleval, order, exp
ROWS = [
    ("ALPHA", "10TAB", 10, 5, 2, 4, 0, 11, 1100, 400, 0, 0),
    ("BETA", "15ML", 8, 0, 1, 3, 0, 5, 500, 300, 0, 0),
    ("GAMMA", "30CAP", 6, 6, 0, 2, 0, 10, 2000, 400, 0, 0),
    ("DELTA", "1VL", 0, 9, 0, 5, 0, 4, 400, 500, 0, 0),
    ("OMEGA", "5GM", 3, 0, 0, 1, 0, 2, 20, 10, 0, 0),
]


def _pdf(rows, footer=True):
    doc = fitz.open()
    page = doc.new_page()
    xs = [10 + 38 * i for i in range(14)]
    for x, text in zip(xs, HEADER):
        page.insert_text((x, 60), text, fontsize=6)
    y = 75
    for r in rows:
        for x, text in zip(xs, [r[0], r[1], *[str(v) for v in r[2:]]]):
            page.insert_text((x, y), text, fontsize=6)
        y += 12
    if footer:
        tot = [sum(r[i] for r in rows) for i in (8, 9)]
        page.insert_text((30, y + 6), "TOTAL", fontsize=6)
        page.insert_text((xs[8], y + 6), str(tot[0]), fontsize=6)
        page.insert_text((xs[9], y + 6), str(tot[1]), fontsize=6)
    return doc.tobytes()


def test_header_gated_table_is_read_when_rows_tie():
    out = pdf_format_fallback({"line_items": []}, _pdf(ROWS), "a.pdf")
    items = out.get("line_items") or []
    assert [i["sales_qty"] for i in items] == [4, 3, 2, 5, 1]
    assert out["totals"]["sales_value"] == 1610


def test_unknown_header_leaves_result_untouched():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((30, 60), "SOMETHING ELSE ENTIRELY 1 2 3", fontsize=6)
    result = {"line_items": [{"product_name": "kept"}]}
    assert pdf_format_fallback(result, doc.tobytes(), "a.pdf") is result


def test_rows_that_break_identity_are_rejected():
    bad = [r[:7] + (99,) + r[8:] for r in ROWS]
    result = {"line_items": []}
    out = pdf_format_fallback(result, _pdf(bad), "a.pdf")
    assert not out.get("line_items")


# Real statements from the GPT fallback pack. Skipped when the pack is absent.
import glob
import json
import os
import subprocess
import sys

import pytest

_PACK = os.environ.get("GPT_FALLBACK_PACK_DIR", "/root/extraction_issues/gpt_astra_fallback_pack")
_REAL = {  # statement id: (sales qty, sales value) read and balanced against GPT / printed totals
    "34598": (1018, 129530),
    "34822": (470, 58586),
    "34964": (99, 15812),
    "35069": (306, 28222),
    "35084": (5161, 724253),
    "42317": (989, 139984),   # closing columns on the next page
    "34696": (2055, 317935),
    "41879": (15399, 2577055),
    "35106": (215, 34661),
    "34989": (3807, 542597),  # blank cells stay blank
    "41968": (11752, None),   # quantity-only statements
    "41744": (1632, None),
    "43213": (332, None),
}


@pytest.mark.parametrize("sid", sorted(_REAL))
def test_real_statement(sid):
    paths = glob.glob(os.path.join(_PACK, "F*", sid, "original_*.pdf"))
    if not paths:
        pytest.skip("pack not available")
    data = open(paths[0], "rb").read()
    out = pdf_format_fallback({"line_items": []}, data, os.path.basename(paths[0]))
    qty, value = _REAL[sid]
    assert round(sum(i["sales_qty"] or 0 for i in out["line_items"])) == qty
    if value is not None:
        assert round(out["totals"]["sales_value"]) == value


def _code_item_pdf(rows=None):
    """Code/Item layout with right-aligned, blank-able columns including Stock-Out / Stock-In."""
    heads = ["Opening", "Purchase", "Stock-Out", "Sep", "Oct", "Sales", "Stock-In",
             "Closing", "Stock-Value", "Sales-Value"]
    right = [215, 260, 305, 335, 370, 408, 448, 490, 540, 590]
    doc = fitz.open()
    page = doc.new_page()

    def put(x, y, text, align_right=False):
        x = x - fitz.get_text_length(text, fontsize=7) if align_right else x
        page.insert_text((x, y), text, fontsize=7)

    for x, text in ((5, "Code"), (28, "Item"), (47, "Description"), (150, "Packing")):
        put(x, 60, text)
    for x, text in zip(right, heads):
        put(x, 60, text, True)
    # opening, purchase, stock_out, sales, stock_in, closing
    rows = rows or [(26, 0, 27, 0, 1, 0)] + [(10 + i, 5, 0, 4, 0, 11 + i) for i in range(14)]
    y = 75
    for n, (op, pur, out, sale, sin, cl) in enumerate(rows):
        put(5, y, str(1000 + n))
        put(28, y, "PRODUCT" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[n % 26] * (1 + n // 26))
        put(150, y, "10ML")
        cells = {0: op, 1: pur, 2: out, 5: sale, 6: sin, 7: cl}
        for col, value in cells.items():
            if value:
                put(right[col], y, str(value), True)
        put(right[8], y, f"{cl * 10:.2f}", True)
        put(right[9], y, f"{sale * 10:.2f}", True)
        y += 12
    put(28, y + 6, "TOTALS")
    put(right[8], y + 6, f"{sum(r[5] * 10 for r in rows):.2f}", True)
    put(right[9], y + 6, f"{sum(r[3] * 10 for r in rows):.2f}", True)
    return doc.tobytes()


def test_identity_repairs_do_not_rewrite_printed_opening(tmp_path):
    """Full extractor in its own process (offline Gemini), so no state leaks into other tests."""
    pdf = tmp_path / "code_item.pdf"
    pdf.write_bytes(_code_item_pdf())
    script = (
        "import json, sys\n"
        "from tests import gemini_offline as g\n"
        "g.install_gemini_offline_guard(force=True)\n"
        "from services.sales_statement_extractor import extract_sales_statement\n"
        "r = extract_sales_statement(open(sys.argv[1], 'rb').read(), 'code_item.pdf')\n"
        "print(json.dumps([r['totals']['extra'].get('format_fallback'), r['line_items'][0]], default=str))\n"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, ENABLE_EXTRACTION_CACHE="false")
    done = subprocess.run(
        [sys.executable, "-c", script, str(pdf)],
        cwd=root, env=env, capture_output=True, text=True, timeout=600,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    method, first = json.loads(done.stdout.strip().splitlines()[-1])
    assert method.startswith("pdf_table_code_item")
    assert (first["opening_qty"], first["receipts_qty"], first["closing_qty"]) == (26, 0, 0)


def _extract_in_process(tmp_path, pdf_bytes):
    pdf = tmp_path / "code_item.pdf"
    pdf.write_bytes(pdf_bytes)
    script = (
        "import json, sys\n"
        "from tests import gemini_offline as g\n"
        "g.install_gemini_offline_guard(force=True)\n"
        "from services.sales_statement_extractor import extract_sales_statement\n"
        "r = extract_sales_statement(open(sys.argv[1], 'rb').read(), 'code_item.pdf')\n"
        "print(json.dumps([r['totals']['extra'].get('format_fallback'), r['line_items']], default=str))\n"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    done = subprocess.run(
        [sys.executable, "-c", script, str(pdf)], cwd=root,
        env=dict(os.environ, ENABLE_EXTRACTION_CACHE="false"),
        capture_output=True, text=True, timeout=600,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_identity_repair_fills_blank_cells_only(tmp_path):
    """Row 0 prints its opening (180) although 175 would balance: kept. Row 1 leaves
    Purchase blank: the identity may fill it. Printed cells are never rewritten."""
    good = [(10 + i, 5, 0, 4, 0, 11 + i) for i in range(40)]
    rows = [(180, 0, 0, 48, 0, 127), (10, 0, 0, 4, 0, 11)] + good
    method, items = _extract_in_process(tmp_path, _code_item_pdf(rows))
    assert method.startswith("pdf_table_code_item")
    first, second = items[0], items[1]
    assert first["opening_qty"] == 180 and first["sales_qty"] == 48 and first["closing_qty"] == 127
    assert second["opening_qty"] == 10 and second["sales_qty"] == 4 and second["closing_qty"] == 11
    assert first["receipts_qty"] == 0 and second["receipts_qty"] == 5
    assert all("blank_qty_fields" not in (i.get("extra") or {}) for i in items)
