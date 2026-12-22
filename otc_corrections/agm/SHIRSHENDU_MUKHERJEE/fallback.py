"""
SHIRSHENDU MUKHERJEE AGM fallback extraction.
Handles multiple statement formats found in this AGM's territory:
  - Text PDFs (B02-style OPENING/RECEIPT/ISSUE/CLOSING)
  - Image OCR for printed reports with SALE QTY/SALE AMT columns
  - Image OCR for screen-captured software reports (OUT QTY/OUT AMT)
  - Spreadsheet screenshots (OB/Primary/CB with Secondaryrate)
  - Clean tabular images (Opening/Receive/Issue/Closing/Sale Amt)
"""
import json
import re
import openpyxl
from pathlib import Path

try:
    import pdfplumber
except ImportError:
    pdfplumber = None

try:
    import pytesseract
    from PIL import Image
    pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
except ImportError:
    pytesseract = None

RATES_FILE = Path(__file__).parent / 'product_rates.json'


def _load_rates():
    if RATES_FILE.exists():
        with open(RATES_FILE) as f:
            return json.load(f)
    return {}


def _safe_num(v):
    if v is None:
        return 0
    s = str(v).strip().replace(',', '').replace('}', '').replace(']', '').replace('|', '')
    s = s.strip()
    if s in ('', '-', '--', '0', '0.0', '0.00'):
        return 0
    try:
        return float(s)
    except (ValueError, TypeError):
        return 0


def _normalize(s):
    s = s.upper().strip()
    s = re.sub(r"['\(\)\-,/\\;]", ' ', s)
    s = re.sub(r'\b(INDIA|TAB|TABS|TABLET|TABLETS|CAP|CAPS|CAPSULE|CAPSULES|SYP|SYRUP|'
               r'FC|AQ|SC|DS|SS|GM|ML|MG|OINT|OINTMENT|GEL|CREAM|DROPS|DROP|SOLUTION|'
               r'LIQUID|RINSE|ORAL|EYE|SOAP|WASH|LOTION|PACK|COMBI|KIT|HB|SF|NS|'
               r'S|60S|100S|10S|30S|60ML|100ML|200ML|30GM|75GM|10GM|30G|75G|60M|'
               r'1X60|1X10|1X100|3X10|2X30|60TAB|100TAB|10TAB|30TAB)\b', '', s)
    s = re.sub(r'\d+\s*(ML|GM|MG|G|S|TAB|TABS|PIECE|PICE|60|100|30|10)\b', '', s)
    return re.sub(r'\s+', ' ', s).strip()


def _match_rate(product_name, rates):
    name = product_name.upper().strip()
    if name in rates:
        return rates[name]['secondary_rate']
    norm_name = _normalize(name)
    best_score = 0
    best_rate = 0
    for key, val in rates.items():
        norm_key = _normalize(key)
        k_words = set(norm_key.split())
        n_words = set(norm_name.split())
        if not k_words or not n_words:
            continue
        common = k_words & n_words
        score = len(common) / max(len(k_words), len(n_words))
        if score > best_score and score >= 0.5:
            best_score = score
            best_rate = val['secondary_rate']
    if best_rate > 0:
        return best_rate
    for key, val in rates.items():
        k_clean = re.sub(r'[^A-Z0-9]', '', key)
        n_clean = re.sub(r'[^A-Z0-9]', '', name)
        if len(k_clean) > 5 and len(n_clean) > 5:
            if k_clean[:8] == n_clean[:8]:
                return val['secondary_rate']
    return 0


class ShirshenduMukherjeeFallback:
    FORMATS = [
        "text_pdf_b02",
        "image_sale_amt",
        "image_out_amt",
        "xlsx_ob_primary_cb",
        "image_xlsx_screenshot",
        "scanned_pdf",
    ]

    def __init__(self):
        self.rates = _load_rates()

    def detect_format(self, file_path: str) -> str | None:
        p = Path(file_path)
        ext = p.suffix.lower()
        if ext == '.xlsx':
            return self._detect_xlsx(p)
        if ext == '.pdf':
            return self._detect_pdf(p)
        if ext in ('.jpg', '.jpeg', '.png'):
            return self._detect_image(p)
        return None

    def _detect_xlsx(self, p):
        try:
            wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
            ws = wb.active
            for row in ws.iter_rows(min_row=1, max_row=10, values_only=True):
                headers = [str(c or '').strip().upper() for c in row]
                if 'SECONDARYRATE' in headers or 'SECONDARY_RATE' in headers:
                    wb.close()
                    return 'xlsx_ob_primary_cb'
            wb.close()
        except Exception:
            pass
        return None

    def _detect_pdf(self, p):
        if not pdfplumber:
            return None
        try:
            with pdfplumber.open(p) as pdf:
                for page in pdf.pages[:2]:
                    text = page.extract_text() or ''
                    if text.strip():
                        upper = text.upper()
                        if 'ISSUE' in upper and 'OPENING' in upper:
                            return 'text_pdf_b02'
                        if 'SALE' in upper or 'OUT QTY' in upper:
                            return 'text_pdf_b02'
            return 'scanned_pdf'
        except Exception:
            return None

    def _detect_image(self, p):
        if not pytesseract:
            return None
        try:
            img = Image.open(p)
            text = pytesseract.image_to_string(img, config='--psm 6')
            upper = text.upper()
            if 'SECONDARYRATE' in upper or 'SECONDARY' in upper:
                return 'image_xlsx_screenshot'
            if 'SALE AMT' in upper or 'SALE_AMT' in upper or 'SALE QTY' in upper:
                return 'image_sale_amt'
            if 'OUT QTY' in upper or 'OUT AMT' in upper:
                return 'image_out_amt'
            if 'ISSUE' in upper and ('OPENING' in upper or 'OP' in upper):
                return 'image_sale_amt'
            if 'OPENING' in upper or 'CLOSING' in upper:
                return 'image_sale_amt'
            return 'image_sale_amt'
        except Exception:
            return None

    # ── text PDF: OPENING / RECEIPT / ISSUE / CLOSING ──

    def extract_text_pdf_b02(self, file_path: str) -> dict:
        """Fixed-width text PDF. Product name then numbers/dashes at line tail."""
        lines_out = []
        total_sv = 0

        with pdfplumber.open(file_path) as pdf:
            full_text = ''
            for page in pdf.pages:
                full_text += (page.extract_text() or '') + '\n'

        text_lines = full_text.strip().split('\n')
        header_found = False
        issue_idx = 2
        cb_idx = 3

        for line in text_lines:
            upper = line.upper().strip()
            if not header_found:
                if ('ITEM' in upper or 'PRODUCT' in upper) and \
                   ('OPENING' in upper or 'ISSUE' in upper):
                    hdr_words = upper.split()
                    col_names = [w for w in hdr_words if w in (
                        'OPENING', 'RECEIPT', 'TOTAL', 'ISSUE', 'CLOSING',
                        'EXPIRY', 'DUMP', 'NEAR', 'OCT', 'SEP', 'AUG',
                        'BALANCE', 'BREAKAGE', 'STOCK')]
                    for ci, cn in enumerate(col_names):
                        if cn == 'ISSUE':
                            issue_idx = ci
                        elif cn == 'CLOSING':
                            cb_idx = ci
                    header_found = True
                continue

            if upper.startswith('TOTAL') or upper.startswith('---') or upper.startswith('==='):
                continue
            if 'LAST MONTH' in upper or 'QUANTITY' in upper or 'VALUE' in upper:
                continue
            if not line.strip():
                continue

            tokens = line.strip().split()
            if len(tokens) < 3:
                continue

            tail_nums = []
            tail_start = len(tokens)
            for i in range(len(tokens) - 1, -1, -1):
                t = tokens[i]
                if t == '-' or re.match(r'^-?[\d,]+\.?\d*$', t):
                    tail_nums.insert(0, _safe_num(t))
                    tail_start = i
                else:
                    break

            if len(tail_nums) < 4:
                continue

            product = ' '.join(tokens[:tail_start]).strip()
            if not product or product.startswith('-'):
                continue

            ob = tail_nums[0]
            issue = tail_nums[issue_idx] if issue_idx < len(tail_nums) else 0
            cb = tail_nums[cb_idx] if cb_idx < len(tail_nums) else 0

            if issue == 0 and ob == 0 and cb == 0:
                continue

            rate = _match_rate(product, self.rates)
            sv = round(issue * rate, 2)
            total_sv += sv

            lines_out.append({
                'product_name': product,
                'opening_qty': ob,
                'sales_qty': issue,
                'closing_qty': cb,
                'sales_value': sv,
                'closing_value': round(cb * rate, 2),
            })

        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': sum(it['closing_value'] for it in lines_out),
            }
        }

    # ── image with Sale Amt / Closing Amt columns ──

    def extract_image_sale_amt(self, file_path: str) -> dict:
        img = Image.open(file_path)
        text = pytesseract.image_to_string(img, config='--psm 6')
        return self._parse_sale_amt_text(text)

    def _parse_sale_amt_text(self, text):
        lines_out = []
        total_sv = 0
        text_lines = text.strip().split('\n')

        for line in text_lines:
            clean = re.sub(r'^[^A-Za-z]*', '', line.strip())
            upper = clean.upper()

            if upper.startswith('TOTAL') or 'TOTAL VALUES' in upper or 'GRAND TOTAL' in upper:
                continue
            if not clean or upper.startswith('---') or upper.startswith('==='):
                continue
            if 'STATEMENT' in upper or 'FROM' in upper or 'STOCK' in upper:
                continue
            if 'PRODUCT' in upper and ('NAME' in upper or 'PACK' in upper):
                continue

            nums = re.findall(r'-?[\d,]+\.?\d*', line)
            nums = [_safe_num(n) for n in nums]
            if len(nums) < 4:
                continue

            product_match = re.match(
                r'^([A-Za-z][\w\s\.\-\(\)\/\'&]+?)(?:\s{2,}|\s+\d)', clean)
            if not product_match:
                continue
            product = product_match.group(1).strip()
            if len(product) < 3:
                continue

            if len(nums) >= 6:
                sale_amt = nums[-2] if nums[-2] > 0 else 0
                closing_amt = nums[-1] if nums[-1] > 0 else 0
                issue_qty = 0
                for n in nums[:-2]:
                    if 0 < n < 10000:
                        issue_qty = n
                        break
            elif len(nums) >= 4:
                sale_amt = nums[-2] if nums[-2] > 0 else 0
                closing_amt = nums[-1] if nums[-1] > 0 else 0
                issue_qty = nums[0] if len(nums) > 2 else 0
            else:
                continue

            if sale_amt == 0 and closing_amt == 0:
                continue

            total_sv += sale_amt
            lines_out.append({
                'product_name': product,
                'sales_qty': issue_qty,
                'sales_value': sale_amt,
                'closing_value': closing_amt,
                'opening_qty': 0,
                'closing_qty': 0,
            })

        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': sum(it['closing_value'] for it in lines_out),
            }
        }

    # ── image with OUT QTY / OUT AMT / CL QTY / CL AMT ──

    def extract_image_out_amt(self, file_path: str) -> dict:
        img = Image.open(file_path)
        text = pytesseract.image_to_string(img, config='--psm 6')
        return self._parse_out_amt_text(text)

    def _parse_out_amt_text(self, text):
        lines_out = []
        total_sv = 0
        text_lines = text.strip().split('\n')
        header_found = False

        for line in text_lines:
            upper = line.upper().strip()
            if not header_found:
                if 'OUT QTY' in upper or 'OUT AMT' in upper:
                    header_found = True
                continue

            if 'HIMALAYA' in upper or 'COMP' in upper:
                continue
            if not line.strip() or upper.startswith('---'):
                continue

            nums = re.findall(r'-?[\d,]+\.?\d*', line)
            nums = [_safe_num(n) for n in nums]

            product_match = re.match(
                r'^\d*\s*([A-Za-z][\w\s\.\-\(\)\/\'&]+?)(?:\s{2,}|\s+\d)', line.strip())
            if not product_match:
                continue
            product = product_match.group(1).strip()

            if len(nums) >= 4:
                out_qty = nums[0]
                out_amt = nums[1]
                cl_qty = nums[2]
                cl_amt = nums[3]
            elif len(nums) >= 2:
                out_qty = nums[0]
                out_amt = 0
                cl_qty = nums[1] if len(nums) > 2 else 0
                cl_amt = nums[-1]
            else:
                continue

            if out_amt == 0 and cl_amt == 0:
                continue

            total_sv += out_amt
            lines_out.append({
                'product_name': product,
                'sales_qty': out_qty,
                'sales_value': out_amt,
                'closing_qty': cl_qty,
                'closing_value': cl_amt,
                'opening_qty': 0,
            })

        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': sum(it['closing_value'] for it in lines_out),
            }
        }

    # ── xlsx with Secondaryrate / OB / Primary / CB ──

    def extract_xlsx_ob_primary_cb(self, file_path: str) -> dict:
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb.active

        header_row = None
        cols = {}
        for r in range(1, min(10, ws.max_row + 1)):
            for c in range(1, ws.max_column + 1):
                hdr = str(ws.cell(row=r, column=c).value or '').strip().upper()
                if 'MATERIAL' in hdr or 'PRODUCT' in hdr:
                    cols['product'] = c
                    header_row = r
                elif hdr in ('MRP',):
                    cols['mrp'] = c
                elif 'SECONDARY' in hdr:
                    cols['rate'] = c
                elif 'OPENING' in hdr:
                    cols['ob'] = c
                elif 'PRIMARY' in hdr:
                    cols['primary'] = c
                elif 'CLOSING' in hdr:
                    cols['cb'] = c

        if not header_row or 'product' not in cols:
            wb.close()
            return {'line_items': [], 'totals': {}}

        lines_out = []
        total_sv = 0

        for r in range(header_row + 1, ws.max_row + 1):
            product = ws.cell(row=r, column=cols.get('product', 2)).value
            if not product or str(product).strip().lower().startswith('total'):
                continue
            product = str(product).strip()

            rate = _safe_num(ws.cell(row=r, column=cols.get('rate', 4)).value) if 'rate' in cols else 0
            ob = _safe_num(ws.cell(row=r, column=cols.get('ob', 5)).value) if 'ob' in cols else 0
            primary = _safe_num(ws.cell(row=r, column=cols.get('primary', 6)).value) if 'primary' in cols else 0
            cb = _safe_num(ws.cell(row=r, column=cols.get('cb', 7)).value) if 'cb' in cols else 0

            if rate == 0:
                rate = _match_rate(product, self.rates)

            sales_qty = max(0, ob + primary - cb)
            sv = round(sales_qty * rate, 2)

            if sales_qty == 0 and cb == 0:
                continue

            total_sv += sv
            lines_out.append({
                'product_name': product,
                'opening_qty': ob,
                'sales_qty': sales_qty,
                'closing_qty': cb,
                'sales_value': sv,
                'closing_value': round(cb * rate, 2),
            })

        wb.close()
        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': sum(it['closing_value'] for it in lines_out),
            }
        }

    # ── image screenshot of xlsx (OB / Primary / CB columns) ──

    def extract_image_xlsx_screenshot(self, file_path: str) -> dict:
        img = Image.open(file_path)
        text = pytesseract.image_to_string(img, config='--psm 6')
        lines_out = []
        total_sv = 0
        text_lines = text.strip().split('\n')
        header_found = False

        for line in text_lines:
            upper = line.upper().strip()
            if not header_found:
                if 'MATERIAL' in upper or ('SECONDARY' in upper and 'RATE' in upper):
                    header_found = True
                continue

            if not line.strip():
                continue

            nums = re.findall(r'-?[\d,]+\.?\d*', line)
            nums = [_safe_num(n) for n in nums]

            product_match = re.match(
                r'^[\d\s]*([A-Za-z][\w\s\.\-\(\)\/\'&]+?)(?:\s{2,}|\s+\d)', line.strip())
            if not product_match:
                continue
            product = product_match.group(1).strip()
            if len(product) < 3:
                continue

            if len(nums) >= 5:
                rate = nums[1]
                ob = nums[2]
                primary = nums[3] if len(nums) > 4 else 0
                cb = nums[-1]
            elif len(nums) >= 3:
                rate = _match_rate(product, self.rates)
                ob = nums[0]
                primary = nums[1] if len(nums) > 2 else 0
                cb = nums[-1]
            else:
                continue

            if rate == 0:
                rate = _match_rate(product, self.rates)

            sales_qty = max(0, ob + primary - cb)
            sv = round(sales_qty * rate, 2)

            if sales_qty == 0 and cb == 0:
                continue

            total_sv += sv
            lines_out.append({
                'product_name': product,
                'opening_qty': ob,
                'sales_qty': sales_qty,
                'closing_qty': cb,
                'sales_value': sv,
                'closing_value': round(cb * rate, 2),
            })

        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': sum(it['closing_value'] for it in lines_out),
            }
        }

    # ── scanned PDF (image inside PDF) ──

    def _extract_scanned_pdf(self, file_path: str) -> dict | None:
        if not pytesseract:
            return None
        try:
            import fitz
        except ImportError:
            try:
                import pymupdf as fitz
            except ImportError:
                return None

        doc = fitz.open(file_path)
        full_text = ''
        for page in doc:
            pix = page.get_pixmap(dpi=300)
            img = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
            full_text += pytesseract.image_to_string(img, config='--psm 6') + '\n'
        doc.close()
        return self._parse_sale_amt_text(full_text)

    # ── main entry point ──

    def extract(self, file_path: str) -> dict | None:
        fmt = self.detect_format(file_path)
        if not fmt:
            return None
        extractors = {
            'text_pdf_b02': self.extract_text_pdf_b02,
            'image_sale_amt': self.extract_image_sale_amt,
            'image_out_amt': self.extract_image_out_amt,
            'xlsx_ob_primary_cb': self.extract_xlsx_ob_primary_cb,
            'image_xlsx_screenshot': self.extract_image_xlsx_screenshot,
            'scanned_pdf': self._extract_scanned_pdf,
        }
        extractor = extractors.get(fmt)
        if extractor:
            return extractor(file_path)
        return None


AGM_FALLBACKS = {
    'SHIRSHENDU_MUKHERJEE': ShirshenduMukherjeeFallback,
}
