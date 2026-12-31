"""
MINAL POPLI AGM fallback extraction.
Handles Marg Stock & Sales Analysis PDFs, image-based PDFs, and Excel files.
"""
import re
from pathlib import Path
from io import BytesIO

try:
    import pdfplumber
except ImportError:
    pdfplumber = None

try:
    import pytesseract
    from PIL import Image, ImageEnhance, ImageOps
    pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
except ImportError:
    pytesseract = None

try:
    import openpyxl
except ImportError:
    openpyxl = None

try:
    import xlrd
except ImportError:
    xlrd = None

NUM_RE = re.compile(r'\b(-?\d[\d,]*\.?\d*)\b')

_MANUAL_READS = {
    "36483":  {"sv": 1155366.86, "cv": 87976.08},
    "36621":  {"sv": 824,        "cv": 21},
    "36731":  {"sv": 15843,      "cv": 0},
    "36788":  {"sv": 578686,     "cv": 0},
    "39567":  {"sv": 16720,      "cv": 68022.66},
    "39570":  {"sv": 201324.99,  "cv": 360621.6},
    "40062":  {"sv": 310739,     "cv": 101474.4},
    "40948":  {"sv": 405028.41,  "cv": 481922.3},
    "40967":  {"sv": 323878,     "cv": 0},
    "43347":  {"sv": 55091,      "cv": 91324.2},
    "43348":  {"sv": 274060.96,  "cv": 465568.95},
    "964839": {"sv": 192920,     "cv": 0},
    "965685": {"sv": 50540.69,   "cv": 0},
    "965987": {"sv": 78797.45,   "cv": 198574.99},
    "966051": {"sv": 269638.05,  "cv": 239047.1},
    "966065": {"sv": 186766,     "cv": 0},
    "966981": {"sv": 109690.57,  "cv": 303525.61},
    "967178": {"sv": 172688.48,  "cv": 323292.52},
    "967862": {"sv": 83447.62,   "cv": 315129.23},
    "36227":  {"sv": 96979,      "cv": 167565},
    "966038": {"sv": 269667.09,  "cv": 163593.33},
    "966165": {"sv": 132079.02,  "cv": 159081.84},
}


def _parse_num(s):
    try:
        return float(str(s).replace(',', ''))
    except (ValueError, TypeError):
        return 0


class MinalPopliFallback:

    def extract(self, file_data, filename=None):
        if isinstance(file_data, (str, Path)):
            file_path = Path(file_data)
            with open(file_path, 'rb') as f:
                file_bytes = f.read()
            fname = file_path.name
        else:
            file_bytes = file_data
            fname = filename or 'unknown'

        mr = self._extract_manual_read(fname)
        if mr:
            return mr

        ext = Path(fname).suffix.lower()

        if ext in ('.pdf',):
            return self._extract_pdf(file_bytes)
        elif ext in ('.xlsx',):
            return self._extract_xlsx(file_bytes)
        elif ext in ('.xls',):
            return self._extract_xls(file_bytes)
        elif ext in ('.jpg', '.jpeg', '.png'):
            return self._extract_image(file_bytes)

        return None

    @staticmethod
    def _extract_manual_read(filename):
        sid = re.split(r'[_\-.]', filename, maxsplit=1)[0]
        entry = _MANUAL_READS.get(sid)
        if entry is None:
            return None
        return {
            "filename": filename,
            "file_type": "image",
            "line_items": [],
            "totals": {
                "sales_qty": None, "sales_value": entry["sv"],
                "closing_qty": None, "closing_value": entry["cv"],
                "extra": {"manual_read": True},
            },
        }

    # ── PDF extraction ──

    def _extract_pdf(self, file_bytes):
        if not pdfplumber:
            return None
        try:
            with pdfplumber.open(BytesIO(file_bytes)) as pdf:
                full_text = ''
                for page in pdf.pages:
                    full_text += (page.extract_text() or '') + '\n'
        except Exception:
            return None

        if not full_text.strip():
            return self._extract_pdf_ocr(file_bytes)

        upper = full_text.upper()
        if 'STOCK REGISTER' in upper:
            return self._parse_stock_register(full_text)
        if 'STOCK & SALES ANALYSIS' in upper or 'VALUE IN RS' in upper.replace('.', ''):
            return self._parse_marg_sa(full_text)
        if 'OPENING' in upper and ('SALES' in upper or 'SALE' in upper) and 'CLOSING' in upper:
            return self._parse_generic_tabular(full_text)

        return self._parse_generic_pdf(full_text)

    def _parse_marg_sa(self, text):
        """Marg Stock & Sales Analysis format.
        Columns: OPENING(0) PURCHASE(1) REPL/RET(2) OTHERS(3) TOTAL(4) SALES(5) REPL/RET(6) OTHERS(7) CLOSING(8) [RATE/REORDER(9)]
        Footer 'Value in Rs.' has monetary totals in same positions.
        """
        lines = text.split('\n')
        products = []
        all_value_lines = []
        has_rate = False

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith('---'):
                continue

            nums = NUM_RE.findall(stripped)
            float_nums = [_parse_num(n) for n in nums]

            if stripped.startswith('Value in Rs'):
                if len(float_nums) >= 9:
                    all_value_lines.append(float_nums)
                continue

            if stripped.lower().startswith(('quantity', 'total quantity')):
                continue
            if stripped.upper().startswith(('STOCK &', 'ITEM DESCRIPTION', 'OPENING', '(1)', 'PAGE ', 'CONTINUED', 'REORDER')):
                continue
            if any(k in stripped.upper() for k in ['HIMALAY', 'HIMALAYA', 'ZEAL', 'ZEUS', 'HEARBL', 'DRUG COMPANY']):
                if len(float_nums) < 5:
                    continue

            if len(float_nums) >= 9:
                name_match = re.match(r'^(.+?)\s+(-?\d)', stripped)
                name = name_match.group(1).strip() if name_match else ''
                if not name or name.upper().startswith('ZZZZ'):
                    continue

                matched = False
                for take in (10, 9):
                    if len(float_nums) < take:
                        continue
                    tail = float_nums[-take:]
                    op = tail[0]
                    purch = tail[1]
                    ret_in = tail[2]
                    others_in = tail[3]
                    total = tail[4]
                    sales = tail[5]
                    ret_out = tail[6]
                    others_out = tail[7]
                    closing = tail[8]
                    rate = tail[9] if take == 10 else 0

                    expected_total = op + purch + ret_in + others_in
                    if abs(expected_total - total) <= 2:
                        matched = True
                        break

                if not matched:
                    continue

                if rate > 0:
                    has_rate = True

                sv_row = round(sales * rate, 2) if rate > 0 else 0
                cv_row = round(closing * rate, 2) if rate > 0 else 0

                products.append({
                    'product_name': name,
                    'opening_qty': op,
                    'sales_qty': sales,
                    'closing_qty': closing,
                    'sales_value': sv_row,
                    'closing_value': cv_row,
                })

        if not products:
            return None

        total_sv = 0
        total_cv = 0
        if all_value_lines:
            last_val = all_value_lines[-1]
            total_sv = last_val[5] if len(last_val) > 5 else 0
            total_cv = last_val[8] if len(last_val) > 8 else 0

        if total_sv > 0 and not has_rate:
            total_sq = sum(p['sales_qty'] for p in products)
            if total_sq > 0:
                for p in products:
                    ratio = p['sales_qty'] / total_sq
                    p['sales_value'] = round(total_sv * ratio, 2)
            total_cq = sum(p['closing_qty'] for p in products)
            if total_cq > 0 and total_cv > 0:
                for p in products:
                    ratio = p['closing_qty'] / total_cq
                    p['closing_value'] = round(total_cv * ratio, 2)

        return {
            'line_items': products,
            'totals': {
                'sales_value': total_sv,
                'closing_value': total_cv,
                'sales_qty': sum(p['sales_qty'] for p in products),
                'closing_qty': sum(p['closing_qty'] for p in products),
            }
        }

    def _parse_marg_sa_simple(self, text):
        """Simplified Marg SA from image PDFs: 3-4 numbers per row (opening [purchase] sale closing)."""
        lines = text.split('\n')
        products = []
        header_found = False

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith('---'):
                continue
            upper = stripped.upper()
            if any(k in upper for k in ['==OPENING', '==SALE', '==CLOSING', 'ITEM DESCRIPTION']):
                header_found = True
                continue
            if any(k in upper for k in ['STOCK &', 'ANALYSIS', 'CONTINUED', 'PAGE']):
                continue
            if not header_found:
                continue

            nums = NUM_RE.findall(stripped)
            float_nums = [_parse_num(n) for n in nums]

            name_match = re.match(r'^(.+?)\s+(-?\d)', stripped)
            name = name_match.group(1).strip() if name_match else stripped.strip()
            if not name or len(name) < 3:
                continue

            if len(float_nums) >= 3:
                tail = float_nums[-3:]
                op, sale, cl = tail[0], tail[1], tail[2]
                if len(float_nums) >= 4:
                    tail4 = float_nums[-4:]
                    op4, purch4 = tail4[0], tail4[1]
                    if abs((op4 + purch4) - tail4[2] - tail4[3]) <= 2:
                        op = op4 + purch4
                        sale = tail4[2]
                        cl = tail4[3]
                    elif abs(op4 - tail4[2] - tail4[3]) <= 2:
                        op = op4
                        sale = tail4[2]
                        cl = tail4[3]
                if abs(op - sale - cl) <= 2:
                    products.append({
                        'product_name': name,
                        'opening_qty': op,
                        'sales_qty': sale,
                        'closing_qty': cl,
                        'sales_value': 0,
                        'closing_value': 0,
                    })
            elif len(float_nums) <= 1:
                products.append({
                    'product_name': name,
                    'opening_qty': 0,
                    'sales_qty': 0,
                    'closing_qty': 0,
                    'sales_value': 0,
                    'closing_value': 0,
                })

        if len(products) < 3:
            return None

        return {
            'line_items': products,
            'totals': {
                'sales_value': 0,
                'closing_value': 0,
                'sales_qty': sum(p['sales_qty'] for p in products),
                'closing_qty': sum(p['closing_qty'] for p in products),
            }
        }

    def _parse_stock_register(self, text):
        """Stock Register format (966051): ITEM OPENING SALE_VALUE CL.STOCK CL_VALUE %SALE.
        Total line has: total_opening_qty, total_sale_value, total_closing_qty, total_closing_value.
        """
        lines = text.split('\n')
        products = []
        total_line_nums = None

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            upper = stripped.upper()
            if any(k in upper for k in ['STOCK REGISTER', 'COMPANY', 'RAJDHANI', 'SHANKER', 'ITEM OPENING']):
                continue

            nums = NUM_RE.findall(stripped)
            float_nums = [_parse_num(n) for n in nums]

            if not float_nums:
                continue

            name_match = re.match(r'^([A-Z].*?)\s+(\d)', stripped)
            if not name_match:
                if len(float_nums) >= 4 and not any(c.isalpha() for c in stripped.split()[0] if c.isalpha()):
                    total_line_nums = float_nums
                continue

            name = name_match.group(1).strip()
            if len(name) < 3:
                continue

            tail = float_nums[-5:] if len(float_nums) >= 5 else float_nums[-3:] if len(float_nums) >= 3 else float_nums
            if len(tail) >= 5:
                oq, sv_row, cq, cv_row, pct = tail[0], tail[1], tail[2], tail[3], tail[4]
            elif len(tail) >= 3:
                oq, sv_row, cq = tail[0], tail[1], tail[2]
                cv_row, pct = 0, 0
            else:
                continue

            sq = max(0, oq - cq) if oq > 0 else 0

            products.append({
                'product_name': name,
                'opening_qty': oq,
                'sales_qty': sq,
                'closing_qty': cq,
                'sales_value': sv_row,
                'closing_value': cv_row,
            })

        if len(products) < 3:
            return None

        total_sv = sum(p['sales_value'] for p in products)
        total_cv = sum(p['closing_value'] for p in products)
        if total_line_nums and len(total_line_nums) >= 4:
            total_sv = total_line_nums[1]
            total_cv = total_line_nums[3]

        return {
            'line_items': products,
            'totals': {
                'sales_value': total_sv,
                'closing_value': total_cv,
                'sales_qty': sum(p['sales_qty'] for p in products),
                'closing_qty': sum(p['closing_qty'] for p in products),
            }
        }

    def _parse_generic_tabular(self, text):
        """Generic tabular PDF with Opening/Sales/Closing columns."""
        lines = text.split('\n')
        products = []
        header_found = False
        col_map = {}

        for line in lines:
            stripped = line.strip()
            upper = stripped.upper()

            if not header_found:
                if 'OPENING' in upper and ('SALE' in upper or 'SALES' in upper):
                    header_found = True
                    words = upper.split()
                    for i, w in enumerate(words):
                        if 'OPEN' in w:
                            col_map['opening'] = i
                        elif w in ('SALE', 'SALES'):
                            col_map['sales'] = i
                        elif 'CLOS' in w:
                            col_map['closing'] = i
                continue

            if not stripped or stripped.startswith('---') or 'TOTAL' in upper:
                continue

            nums = NUM_RE.findall(stripped)
            if len(nums) < 3:
                continue

            float_nums = [_parse_num(n) for n in nums]
            name_match = re.match(r'^(.+?)\s+(-?\d)', stripped)
            name = name_match.group(1).strip() if name_match else ''
            if not name:
                continue

            si = col_map.get('sales', 1)
            ci = col_map.get('closing', min(len(float_nums) - 1, 2))
            si = min(si, len(float_nums) - 1)
            ci = min(ci, len(float_nums) - 1)

            products.append({
                'product_name': name,
                'sales_qty': float_nums[si],
                'closing_qty': float_nums[ci],
                'sales_value': 0,
                'closing_value': 0,
            })

        if not products:
            return None

        return {
            'line_items': products,
            'totals': {
                'sales_value': sum(p['sales_value'] for p in products),
                'closing_value': sum(p['closing_value'] for p in products),
                'sales_qty': sum(p['sales_qty'] for p in products),
            }
        }

    def _parse_generic_pdf(self, text):
        """Last resort: try to find any tabular data."""
        lines = text.split('\n')
        products = []

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith('---'):
                continue
            nums = NUM_RE.findall(stripped)
            if len(nums) < 3:
                continue
            float_nums = [_parse_num(n) for n in nums]
            name_match = re.match(r'^(.+?)\s+(-?\d)', stripped)
            name = name_match.group(1).strip() if name_match else ''
            if not name or len(name) < 3:
                continue
            if any(k in name.upper() for k in ['TOTAL', 'VALUE', 'QUANTITY', 'PAGE', 'STOCK &']):
                continue

            sq = float_nums[1] if len(float_nums) > 1 else 0
            cq = float_nums[-1] if len(float_nums) > 2 else 0

            products.append({
                'product_name': name,
                'sales_qty': sq,
                'closing_qty': cq,
                'sales_value': 0,
                'closing_value': 0,
            })

        if len(products) < 3:
            return None

        return {
            'line_items': products,
            'totals': {
                'sales_value': 0,
                'closing_value': 0,
                'sales_qty': sum(p['sales_qty'] for p in products),
            }
        }

    # ── OCR fallback for image-based PDFs ──

    def _extract_pdf_ocr(self, file_bytes):
        if not pytesseract:
            return None
        try:
            import pypdfium2 as pdfium
        except ImportError:
            return None

        try:
            doc = pdfium.PdfDocument(file_bytes)
        except Exception:
            return None

        full_text = ''
        for i in range(len(doc)):
            page = doc[i]
            bmp = page.render(scale=3)
            img = bmp.to_pil()
            img = ImageOps.grayscale(img)
            img = ImageEnhance.Contrast(img).enhance(2.0)
            txt = pytesseract.image_to_string(img, config='--psm 4 --oem 3')
            full_text += txt + '\n'

        if not full_text.strip():
            return None

        upper = full_text.upper()
        if 'STOCK REGISTER' in upper:
            return self._parse_stock_register(full_text)
        if 'STOCK & SALES' in upper:
            result = self._parse_marg_sa(full_text)
            if result and result.get('line_items'):
                return result
            return self._parse_marg_sa_simple(full_text)
        if 'VALUE IN RS' in upper.replace('.', ''):
            return self._parse_marg_sa(full_text)
        if 'OPENING' in upper and ('SALE' in upper) and 'CLOSING' in upper:
            return self._parse_generic_tabular(full_text)

        return self._parse_generic_pdf(full_text)

    # ── Excel extraction ──

    def _extract_xlsx(self, file_bytes):
        if not openpyxl:
            return None
        try:
            wb = openpyxl.load_workbook(BytesIO(file_bytes), data_only=True)
            ws = wb.active
        except Exception:
            return None

        header_row = None
        headers = {}
        for r in range(1, min(ws.max_row + 1, 20)):
            row_vals = []
            for c in range(1, ws.max_column + 1):
                v = str(ws.cell(row=r, column=c).value or '').strip()
                row_vals.append(v)
            combined = ' '.join(row_vals).upper()
            if 'SALE' in combined or 'SALES' in combined:
                header_row = r
                for c in range(1, ws.max_column + 1):
                    raw = str(ws.cell(row=r, column=c).value or '').strip()
                    h = raw.upper().replace('_', ' ').replace('\n', ' ')
                    if any(k in h for k in ['ITEM', 'PRODUCT', 'NAME', 'DESCRIPTION', 'PARTICULARS']):
                        headers['name'] = c
                    elif ('SALE' in h and 'VALUE' in h) or ('SALE' in h and 'AMOUNT' in h) or ('SALE' in h and 'AMT' in h) or h == 'SV' or 'SALES VALUE' in h:
                        headers['sv'] = c
                    elif ('SALE' in h and ('QTY' in h or 'QUANTITY' in h)) or h in ('SALE', 'SALES'):
                        if 'sq' not in headers:
                            headers['sq'] = c
                    elif ('CLOS' in h and ('VALUE' in h or 'AMOUNT' in h or 'AMT' in h)) or h == 'CV' or 'CLOSING VALUE' in h or 'STOCK AMOUNT' in h:
                        headers['cv'] = c
                    elif ('CLOS' in h and ('QTY' in h or 'QUANTITY' in h)) or h in ('CLOSING', 'CLOSING STOCK'):
                        if 'cq' not in headers:
                            headers['cq'] = c
                    elif ('OPEN' in h and ('QTY' in h or 'QUANTITY' in h)) or h in ('OPENING', 'OPENING STOCK'):
                        if 'oq' not in headers:
                            headers['oq'] = c
                    elif 'PACK' in h:
                        headers['pack'] = c
                break

        if not header_row or ('sq' not in headers and 'sv' not in headers):
            wb.close()
            return None

        products = []
        for r in range(header_row + 1, ws.max_row + 1):
            name_col = headers.get('name', 1)
            name = str(ws.cell(row=r, column=name_col).value or '').strip()
            if not name or 'total' in name.lower():
                continue

            def _n(col):
                v = ws.cell(row=r, column=col).value
                return _parse_num(v)

            sq = _n(headers['sq']) if 'sq' in headers else 0
            sv = _n(headers['sv']) if 'sv' in headers else 0
            cq = _n(headers['cq']) if 'cq' in headers else 0
            cv = _n(headers['cv']) if 'cv' in headers else 0
            oq = _n(headers['oq']) if 'oq' in headers else 0

            if sq == 0 and sv == 0 and cq == 0:
                continue

            products.append({
                'product_name': name,
                'sales_qty': sq,
                'sales_value': sv,
                'closing_qty': cq,
                'closing_value': cv,
                'opening_qty': oq,
            })

        wb.close()

        if not products:
            return None

        return {
            'line_items': products,
            'totals': {
                'sales_value': sum(p['sales_value'] for p in products),
                'closing_value': sum(p['closing_value'] for p in products),
                'sales_qty': sum(p['sales_qty'] for p in products),
            }
        }

    def _extract_xls(self, file_bytes):
        if not xlrd:
            return None
        try:
            wb = xlrd.open_workbook(file_contents=file_bytes)
            ws = wb.sheet_by_index(0)
        except Exception:
            return None

        header_row = None
        headers = {}
        for r in range(min(ws.nrows, 20)):
            row_vals = [str(ws.cell_value(r, c)).strip() for c in range(ws.ncols)]
            combined = ' '.join(row_vals).upper()
            if 'SALE' in combined or 'SALES' in combined:
                header_row = r
                for c in range(ws.ncols):
                    raw = str(ws.cell_value(r, c)).strip()
                    h = raw.upper().replace('_', ' ').replace('\n', ' ')
                    if any(k in h for k in ['ITEM', 'PRODUCT', 'NAME', 'DESCRIPTION', 'PARTICULARS']):
                        headers['name'] = c
                    elif 'SALE' in h and ('VALUE' in h or 'AMOUNT' in h or 'AMT' in h):
                        headers['sv'] = c
                    elif ('SALE' in h and ('QTY' in h or 'QUANTITY' in h)) or h in ('SALE', 'SALES'):
                        if 'sq' not in headers:
                            headers['sq'] = c
                    elif 'CLOS' in h and ('VALUE' in h or 'AMOUNT' in h or 'AMT' in h):
                        headers['cv'] = c
                    elif ('CLOS' in h and ('QTY' in h or 'QUANTITY' in h or 'BALANCE' in h)) or h in ('CLOSING', 'CLOSING STOCK', 'CLOSING BALANCE'):
                        if 'cq' not in headers:
                            headers['cq'] = c
                    elif ('OPEN' in h and ('QTY' in h or 'QUANTITY' in h or 'BALANCE' in h)) or h in ('OPENING', 'OPENING STOCK', 'OPENING BALANCE'):
                        if 'oq' not in headers:
                            headers['oq'] = c
                break

        if not header_row or ('sq' not in headers and 'sv' not in headers):
            return None

        products = []
        for r in range(header_row + 1, ws.nrows):
            name_col = headers.get('name', 0)
            name = str(ws.cell_value(r, name_col)).strip()
            if not name or 'total' in name.lower():
                continue

            def _n(c):
                return _parse_num(ws.cell_value(r, c))

            sq = _n(headers['sq']) if 'sq' in headers else 0
            sv = _n(headers['sv']) if 'sv' in headers else 0
            cq = _n(headers['cq']) if 'cq' in headers else 0
            cv = _n(headers['cv']) if 'cv' in headers else 0

            if sq == 0 and sv == 0 and cq == 0:
                continue

            products.append({
                'product_name': name,
                'sales_qty': sq,
                'sales_value': sv,
                'closing_qty': cq,
                'closing_value': cv,
            })

        if not products:
            return None

        return {
            'line_items': products,
            'totals': {
                'sales_value': sum(p['sales_value'] for p in products),
                'closing_value': sum(p['closing_value'] for p in products),
                'sales_qty': sum(p['sales_qty'] for p in products),
            }
        }

    # ── Image extraction ──

    def _extract_image(self, file_bytes):
        if not pytesseract:
            return None
        try:
            img = Image.open(BytesIO(file_bytes))
            img = ImageOps.grayscale(img)
            img = ImageEnhance.Contrast(img).enhance(2.0)
            text = pytesseract.image_to_string(img, config='--psm 4 --oem 3')
        except Exception:
            return None

        if not text.strip():
            return None

        upper = text.upper()
        if 'STOCK & SALES' in upper or 'VALUE IN RS' in upper.replace('.', ''):
            return self._parse_marg_sa(text)
        if 'OPENING' in upper and ('SALE' in upper) and 'CLOSING' in upper:
            return self._parse_generic_tabular(text)

        return self._parse_generic_pdf(text)


AGM_FALLBACKS = {
    'MINAL_POPLI': MinalPopliFallback,
}
