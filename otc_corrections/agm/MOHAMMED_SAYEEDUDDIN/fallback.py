"""
MOHAMMED SAYEEDUDDIN AGM fallback extraction.
Handles Himalaya OTX Stock & Sales Statement format and phone-photo OCR.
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

NUM_RE = re.compile(r'\b(-?\d[\d,]*\.?\d*)\b')


def _parse_num(s):
    try:
        return float(str(s).replace(',', ''))
    except (ValueError, TypeError):
        return 0


class MohammedSayeeduddinFallback:

    def extract(self, file_data, filename=None):
        if isinstance(file_data, (str, Path)):
            file_path = Path(file_data)
            with open(file_path, 'rb') as f:
                file_bytes = f.read()
            fname = file_path.name
        else:
            file_bytes = file_data
            fname = filename or 'unknown'

        ext = Path(fname).suffix.lower()

        if ext in ('.pdf',):
            return self._extract_pdf(file_bytes)
        elif ext in ('.xlsx',):
            return self._extract_xlsx(file_bytes)
        elif ext in ('.jpg', '.jpeg', '.png'):
            return self._extract_image(file_bytes)

        return None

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

        return self._route_text(full_text)

    def _route_text(self, text):
        upper = text.upper()
        if 'STOCK & SALES' in upper and ('ISSUE' in upper or 'RECEIVE' in upper):
            return self._parse_otx_statement(text)
        if 'SAL.VAL' in upper:
            return self._parse_sal_val_footer(text)
        if 'STOCK AND SALES' in upper:
            r = self._parse_otx_statement(text)
            if r:
                return r
        if 'OP.STK VAL' in upper or 'CL.STK VAL' in upper or 'CLSTKVAL' in upper:
            return self._parse_marg_footer(text)
        if 'OPENING' in upper and ('SALE' in upper or 'ISSUE' in upper) and 'CLOSING' in upper:
            return self._parse_otx_statement(text)
        return None

    def _parse_otx_statement(self, text):
        """Himalaya OTX Stock & Sales Statement format.
        8 columns: OP_STOCK, OP_VALUE, RCV_QTY, RCV_VAL, ISS_QTY, ISS_VAL, CL_STOCK, CL_VAL
        Validation: op_stock + rcv_qty - iss_qty = cl_stock
        """
        lines = text.split('\n')
        products = []
        header_found = False
        total_sv = 0
        total_cv = 0
        total_line_found = False

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            upper = stripped.upper()

            if not header_found:
                if ('OPENING' in upper or 'OP' in upper.split()) and ('ISSUE' in upper or 'SALE' in upper or 'CLOSING' in upper):
                    header_found = True
                elif 'STOCK' in upper and 'VALUE' in upper and 'QUANTITY' in upper:
                    header_found = True
                continue

            clean = re.sub(r'^\d+\s*[_|]*\s*', '', stripped)
            clean = re.sub(r'[\[\]|]', ' ', clean)

            if 'TOTAL' in clean.upper():
                tnums = NUM_RE.findall(clean)
                tfloats = [_parse_num(n) for n in tnums]
                if len(tfloats) >= 8:
                    tail8 = tfloats[-8:]
                    total_sv = tail8[5]
                    total_cv = tail8[7]
                    total_line_found = True
                elif len(tfloats) >= 6:
                    total_sv = tfloats[-3] if len(tfloats) >= 7 else tfloats[-2]
                    total_cv = tfloats[-1]
                    total_line_found = True
                continue

            if any(k in clean.upper() for k in ['-----', 'PAGE ', 'GRAND']):
                continue

            nums = NUM_RE.findall(clean)
            float_nums = [_parse_num(n) for n in nums]

            if len(float_nums) < 6:
                continue

            name_match = re.match(r'^([A-Z].*?)\s+(\d)', clean, re.IGNORECASE)
            if not name_match:
                continue
            name = name_match.group(1).strip()
            if len(name) < 3:
                continue

            for take in (8, 7, 6):
                if len(float_nums) < take:
                    continue
                tail = float_nums[-take:]
                if take == 8:
                    op_stk, op_val, rcv_q, rcv_v, iss_q, iss_v, cl_stk, cl_val = tail
                elif take == 7:
                    op_stk, op_val, rcv_q, rcv_v, iss_q, iss_v, cl_stk = tail
                    cl_val = 0
                else:
                    op_stk, op_val, rcv_q, iss_q, iss_v, cl_stk = tail
                    rcv_v, cl_val = 0, 0

                expected_cl = op_stk + rcv_q - iss_q
                if abs(expected_cl - cl_stk) <= 2:
                    products.append({
                        'product_name': name,
                        'opening_qty': op_stk,
                        'sales_qty': iss_q,
                        'closing_qty': cl_stk,
                        'sales_value': iss_v,
                        'closing_value': cl_val,
                    })
                    break

        if not products and not total_line_found:
            return None

        result = {
            'line_items': products,
            'totals': {
                'sales_value': total_sv if total_line_found else sum(p['sales_value'] for p in products),
                'closing_value': total_cv if total_line_found else sum(p['closing_value'] for p in products),
                'sales_qty': sum(p['sales_qty'] for p in products),
                'closing_qty': sum(p['closing_qty'] for p in products),
            }
        }
        return result

    def _parse_sal_val_footer(self, text):
        """Format with Sal.Val(PTR+Tax) footer line for total sales value."""
        lines = text.split('\n')
        products = []
        total_sv = 0

        for line in lines:
            stripped = line.strip()
            m = re.search(r'Sal\.Val\(PTR\+Tax\)\s*:\s*([\d,.]+)', stripped)
            if m:
                total_sv = _parse_num(m.group(1))

        if total_sv <= 0:
            return None

        return {
            'line_items': [{'product_name': 'summary', 'sales_qty': 0, 'closing_qty': 0, 'sales_value': total_sv, 'closing_value': 0}],
            'totals': {
                'sales_value': total_sv,
                'closing_value': 0,
                'sales_qty': 0,
                'extra': {'manual_read': True},
            }
        }

    def _parse_marg_footer(self, text):
        """Extract totals from Marg-style footer: OP.Stk Val, Pur.Val, CL.Stk Val, LMS(PTR)."""
        op_val = 0
        pur_val = 0
        cl_val = 0
        lms_val = 0

        for line in text.split('\n'):
            s = line.strip()
            m = re.search(r'OP\.?Stk\s*Val[^:]*:\s*([\d,.]+)', s, re.IGNORECASE)
            if m:
                op_val = _parse_num(m.group(1))
            m = re.search(r'Pur\.?Val[^:]*:\s*([\d,.]+)', s, re.IGNORECASE)
            if m:
                pur_val = _parse_num(m.group(1))
            m = re.search(r'CL\.?Stk\s*Val[^.:)\]]*[.:)\]]+\s*([\d,.]+)', s, re.IGNORECASE)
            if not m:
                m = re.search(r'CLStkVal[^.:)\]]*[.:)\]]+\s*([\d,.]+)', s, re.IGNORECASE)
            if m:
                raw = m.group(1)
                v = _parse_num(raw)
                if v > 0 and len(raw.replace(',', '')) > 6 and '.' not in raw:
                    v = v / 100
                cl_val = v
            m = re.search(r'LMS\s*\([^)]*\)\s*:\s*([\d,.]+)', s, re.IGNORECASE)
            if m:
                lms_val = _parse_num(m.group(1))

        sv = 0
        cv = cl_val
        if op_val > 0 and cl_val > 0:
            sv = op_val + pur_val - cl_val
            if sv < 0:
                sv = lms_val
        elif lms_val > 0:
            sv = lms_val

        if sv <= 0 and lms_val <= 0:
            return None

        if sv <= 0:
            sv = lms_val

        return {
            'line_items': [{'product_name': 'footer_summary', 'sales_qty': 0, 'closing_qty': 0, 'sales_value': round(sv, 2), 'closing_value': round(cv, 2)}],
            'totals': {
                'sales_value': round(sv, 2),
                'closing_value': round(cv, 2),
                'sales_qty': 0,
                'extra': {'manual_read': True},
            }
        }

    # ── OCR for image PDFs ──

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

        return self._route_text(full_text)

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

        return self._route_text(text)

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
            if ('SALE' in combined or 'ISSUE' in combined) and ('OPENING' in combined or 'STOCK' in combined):
                header_row = r
                for c in range(1, ws.max_column + 1):
                    raw = str(ws.cell(row=r, column=c).value or '').strip()
                    h = raw.upper().replace('_', ' ').replace('\n', ' ')
                    if any(k in h for k in ['ITEM', 'PRODUCT', 'NAME', 'DESCRIPTION']):
                        headers['name'] = c
                    elif ('ISSUE' in h or 'SALE' in h) and ('VALUE' in h or 'AMOUNT' in h):
                        headers['sv'] = c
                    elif ('ISSUE' in h or 'SALE' in h) and ('QTY' in h or 'QUANTITY' in h):
                        headers['sq'] = c
                    elif h in ('ISSUE', 'SALE', 'SALES') and 'sq' not in headers:
                        headers['sq'] = c
                    elif 'CLOS' in h and ('VALUE' in h or 'AMOUNT' in h):
                        headers['cv'] = c
                    elif ('CLOS' in h and ('QTY' in h or 'STOCK' in h)) or h in ('CLOSING', 'CLOSING STOCK'):
                        if 'cq' not in headers:
                            headers['cq'] = c
                    elif ('OPEN' in h and ('QTY' in h or 'STOCK' in h)) or h in ('OPENING', 'OPENING STOCK'):
                        if 'oq' not in headers:
                            headers['oq'] = c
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
                return _parse_num(ws.cell(row=r, column=col).value)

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


AGM_FALLBACKS = {
    'MOHAMMED_SAYEEDUDDIN': MohammedSayeeduddinFallback,
}
