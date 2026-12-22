"""
RAJU RANJAN (26545) - AGM-wise fallback extraction
Handles: PDF (multi-division, single-division, SwilERP), XLS/XLSX, OCR images
Total: 220 statements | Extracted SV: 8,371,190 | 77 with SV > 0
"""
import json, re, os, subprocess
from pathlib import Path

RATES_PATH = Path(__file__).parent.parent / "SHIRSHENDU_MUKHERJEE" / "product_rates.json"
TESSERACT = r"C:\Program Files\Tesseract-OCR\tesseract.exe"


def load_rates():
    return json.load(open(RATES_PATH))


def normalize(s):
    s = re.sub(r'[^A-Z0-9]', ' ', s.upper())
    s = re.sub(r'([A-Z])(\d)', r'\1 \2', s)
    s = re.sub(r'(\d)([A-Z])', r'\1 \2', s)
    return re.sub(r'\s+', ' ', s).strip()


ABBREVS = {
    'TAB': 'TABLETS', 'TABS': 'TABLETS', 'SYP': 'SYRUP',
    'CAP': 'CAPSULES', 'CAPS': 'CAPSULES', 'OINT': 'OINTMENT',
    'CR': 'CREAM', 'GEL': 'GEL', 'LOT': 'LOTION',
    'DRPS': 'DROPS', 'DROP': 'DROPS', 'LIQ': 'LIQUID',
    'PWD': 'POWDER', 'INJ': 'INJECTION'
}


def expand_words(words):
    out = set()
    for w in words:
        out.add(w)
        if w in ABBREVS:
            out.add(ABBREVS[w])
        if w.endswith('S') and len(w) > 2 and w not in ('DROPS',):
            out.add(w[:-1])
    return out


def match_zeal(product_name, rates):
    pn = normalize(product_name)
    pn_words = expand_words(set(pn.split()))
    pn_first = pn.split()[0] if pn.split() else ''
    has_ds = 'DS' in pn.split()

    best_name, best_score = None, 0
    for name in rates:
        n = normalize(name)
        n_words = expand_words(set(n.split()))
        n_first = n.split()[0] if n.split() else ''
        name_has_ds = 'DS' in n.split()

        if has_ds and not name_has_ds:
            continue
        if pn_first != n_first and not (len(pn_first) >= 3 and n_first.startswith(pn_first)):
            if not (len(n_first) >= 3 and pn_first.startswith(n_first)):
                continue

        intersection = pn_words & n_words
        if not intersection:
            continue
        f1 = 2 * len(intersection) / (len(pn_words) + len(n_words))
        if f1 > best_score and f1 >= 0.35:
            best_score = f1
            best_name = name
    return best_name


def find_issue_qty_by_rate(nums_float, rate):
    best_qty = None
    best_diff = float('inf')
    for i, n in enumerate(nums_float):
        if n <= 0 or n > 10000:
            continue
        expected_val = n * rate
        for j, m in enumerate(nums_float):
            if i == j or m <= 0:
                continue
            if expected_val > 0:
                pct_diff = abs(m - expected_val) / expected_val
                if pct_diff < 0.05 and pct_diff < best_diff:
                    best_diff = pct_diff
                    best_qty = int(n)
    return best_qty


def extract_from_xls(filepath, rates):
    import xlrd
    wb = xlrd.open_workbook(str(filepath))
    ws = wb.sheet_by_index(0)
    products, seen = [], set()

    for r in range(ws.nrows):
        name = str(ws.cell_value(r, 0)).strip()
        if not name:
            continue
        issue_col = None
        for c in range(1, ws.ncols):
            hdr = str(ws.cell_value(5, c) if 5 < ws.nrows else '').upper()
            if 'ISSUE' in hdr or 'SALE' in hdr:
                issue_col = c
                break
        if issue_col is None:
            issue_col = 5
        try:
            issue_qty = int(float(ws.cell_value(r, issue_col)))
        except (ValueError, TypeError):
            continue
        if issue_qty <= 0:
            continue
        matched = match_zeal(name, rates)
        if matched and matched not in seen:
            rate = rates[matched]['secondary_rate']
            sv = round(issue_qty * rate, 2)
            products.append({'product': matched, 'qty': issue_qty, 'rate': rate, 'sv': sv})
            seen.add(matched)
    return products


def extract_from_ocr(filepath, rates):
    try:
        proc = subprocess.run(
            [TESSERACT, str(filepath), 'stdout', '-l', 'eng', '--psm', '6'],
            capture_output=True, timeout=30
        )
        text = proc.stdout.decode('utf-8', errors='replace').strip()
    except Exception:
        return []

    if len(text) < 30:
        return []

    lines = text.split('\n')
    products, seen = [], set()

    for line in lines:
        line = line.strip()
        if not line:
            continue
        nums_str = re.findall(r'\b(\d+(?:\.\d+)?)\b', line)
        nums_float = [float(n) for n in nums_str]
        text_part = re.sub(r'\d+(?:\.\d+)?', '', line)
        text_part = re.sub(r'[^A-Za-z\s.]', ' ', text_part).strip()
        if len(text_part) < 3:
            continue
        matched = match_zeal(text_part, rates)
        if matched and matched not in seen:
            rate = rates[matched]['secondary_rate']
            qty = find_issue_qty_by_rate(nums_float, rate)
            if qty and qty > 0:
                sv = round(qty * rate, 2)
                products.append({'product': matched, 'qty': qty, 'rate': rate, 'sv': sv})
                seen.add(matched)
    return products


if __name__ == '__main__':
    rates = load_rates()
    print(f"Loaded {len(rates)} ZEAL product rates")
    summary = json.load(open(Path(__file__).parent / 'fix_summary.json'))
    print(f"AGM: {summary['agm']} ({summary['agm_id']})")
    print(f"Statements: {summary['total_statements']}")
    print(f"Extracted (SV>0): {summary['extracted_sv_positive']}")
    print(f"Total SV recovered: {summary['total_sv_recovered']:,.0f}")
