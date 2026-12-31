"""
AMIT ASHOK TYAGI AGM fallback extraction.
Handles correction of phone-photo statements where the main pipeline
(Gemini Vision) is unavailable or misreads column positions.

Formats seen in this AGM's territory:
  - Phone screenshots of printed "Stock & Sales Report" (LstSL/Open/Recd/Sales/Close)
  - Phone screenshots of SSA (opening/receipt/issue/closing)
  - PDF text: MediVision, Opening/Issue/Closing, Pack+Opening/Receipt/Issue
  - Excel: opening/receipt/sales/closing, opening/closing/sales/receipt
  - Marg Excel screenshots
"""
import json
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

EXTRACTED_DIR = Path(__file__).parent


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


def _load_preextracted(stmt_id):
    """Load a manually verified extraction JSON for a known statement."""
    p = EXTRACTED_DIR / f'{stmt_id}_extracted.json'
    if p.exists():
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return None


class AmitAshokTyagiFallback:

    FORMATS = [
        "preextracted",
        "text_pdf_ssa",
        "text_pdf_medivision",
        "text_pdf_oic",
        "xlsx_ssa",
        "image_ssa",
    ]

    def extract(self, file_data, filename=None):
        """Main entry point. file_data can be bytes or a file path string."""
        if isinstance(file_data, (str, Path)):
            file_path = Path(file_data)
            with open(file_path, 'rb') as f:
                file_bytes = f.read()
            fname = file_path.name
        else:
            file_bytes = file_data
            fname = filename or 'unknown'

        # Try to get statement ID from filename
        stmt_id = None
        m = re.match(r'^(\d+)', Path(fname).stem)
        if m:
            stmt_id = m.group(1)

        # 1. Check for pre-extracted data
        if stmt_id:
            pre = _load_preextracted(stmt_id)
            if pre:
                return pre

        # 2. Determine file type and try extraction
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
        if 'MEDICA ULTIMATE' in upper or 'OPSTK' in upper or 'PURCH' in upper:
            return self._parse_medica_ultimate(full_text)
        if 'MEDIVISION' in upper or ('OP' in upper and 'PURC' in upper and 'SALE' in upper):
            return self._parse_medivision(full_text)
        if 'OPENING' in upper and 'ISSUE' in upper:
            return self._parse_ssa_text(full_text)
        if 'LSTSL' in upper or 'LAST MONTH' in upper.replace(' ', ''):
            return self._parse_stock_sales_report(full_text)

        return self._parse_generic_pdf(full_text)

    def _extract_pdf_ocr(self, file_bytes):
        """OCR fallback for image-based PDFs (e.g. MediVision scanned reports)."""
        if not pytesseract:
            return None
        try:
            import pypdfium2 as pdfium
        except ImportError:
            return None
        try:
            pdf = pdfium.PdfDocument(file_bytes)
            full_text = ''
            for page_idx in range(len(pdf)):
                page = pdf[page_idx]
                bitmap = page.render(scale=3)
                img = bitmap.to_pil()
                gray = ImageOps.grayscale(img)
                enhancer = ImageEnhance.Contrast(gray)
                gray = enhancer.enhance(2.0)
                text = pytesseract.image_to_string(gray, config='--psm 4 --oem 3')
                full_text += text + '\n'
            pdf.close()
        except Exception:
            return None
        if not full_text.strip():
            return None
        upper = full_text.upper()
        if 'MEDICA ULTIMATE' in upper or 'OPSTK' in upper or 'PURCH' in upper:
            return self._parse_medica_ultimate(full_text)
        if 'MEDIVISION' in upper or ('OP' in upper and 'PURC' in upper and 'SALE' in upper):
            return self._parse_medivision(full_text)
        if 'OPENING' in upper and 'ISSUE' in upper:
            return self._parse_ssa_text(full_text)
        if 'LSTSL' in upper or 'LAST MONTH' in upper.replace(' ', ''):
            return self._parse_stock_sales_report(full_text)
        return self._parse_generic_pdf(full_text)

    def _parse_ssa_text(self, text):
        """Parse SSA-style text PDF: Opening / Receipt / Issue / Closing."""
        lines_out = []
        text_lines = text.strip().split('\n')
        header_found = False
        col_order = []

        for line in text_lines:
            upper = line.upper().strip()

            if not header_found:
                if any(h in upper for h in ('OPENING', 'OPEN')) and \
                   any(h in upper for h in ('ISSUE', 'SALES', 'SALE')):
                    words = upper.split()
                    for w in words:
                        if w in ('OPENING', 'OPEN', 'OP'):
                            col_order.append('open')
                        elif w in ('RECEIPT', 'RECEIPTS', 'RECD', 'PURCHASE', 'PURC'):
                            col_order.append('rcpt')
                        elif w in ('ISSUE', 'SALES', 'SALE', 'SOLD'):
                            col_order.append('sales')
                        elif w in ('CLOSING', 'CLOSE', 'CL', 'BALANCE'):
                            col_order.append('close')
                        elif w in ('M.EXP', 'MEXP', 'EXPIRY', 'EXP'):
                            col_order.append('exp')
                    header_found = True
                continue

            if upper.startswith('TOTAL') or upper.startswith('---') or upper.startswith('==='):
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

            if len(tail_nums) < 3:
                continue

            product = ' '.join(tokens[:tail_start]).strip()
            if not product or product.startswith('-') or len(product) < 3:
                continue

            vals = {}
            for ci, cn in enumerate(col_order):
                if ci < len(tail_nums):
                    vals[cn] = tail_nums[ci]

            ob = vals.get('open', tail_nums[0] if len(tail_nums) >= 4 else 0)
            sq = vals.get('sales', tail_nums[2] if len(tail_nums) >= 4 else tail_nums[1])
            cq = vals.get('close', tail_nums[-1])

            lines_out.append({
                'product_name': product,
                'opening_qty': ob,
                'sales_qty': sq,
                'closing_qty': cq,
                'sales_value': None,
                'closing_value': None,
            })

        if not lines_out:
            return None

        # Look for footer sales value
        sv_footer = self._find_footer_sales_value(text)

        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': sv_footer,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': None,
            }
        }

    def _parse_medivision(self, text):
        """MediVision: Product | Unit | Op | Purc | SaleW | ...periods... | Sa val | Cl qty | Cl val"""
        lines_out = []
        total_sv = 0
        total_cv = 0
        text_lines = text.strip().split('\n')
        header_found = False

        for line in text_lines:
            upper = line.upper().strip()

            m = re.search(r'Totals?\s*:?\s*([\d,]+\.?\d*)\s+([\d,]+\.?\d*)', line, re.IGNORECASE)
            if m:
                total_sv = _safe_num(m.group(1))
                total_cv = _safe_num(m.group(2))
                continue

            if not header_found:
                if ('OP' in upper or 'OPEN' in upper) and 'SALE' in upper:
                    header_found = True
                continue

            if upper.startswith('TOTAL') or not line.strip():
                continue
            if 'DIVISION' in upper or 'PAGE' in upper:
                continue

            num_matches = list(re.finditer(r'\b(-?\d[\d,]*\.?\d*)\b', line))
            nums = [_safe_num(m_.group(1)) for m_ in num_matches]
            if len(nums) < 3:
                continue

            product = line[:num_matches[0].start()].strip().rstrip(' .-=')
            if len(product) < 3:
                continue

            op = 0
            sale = 0
            cl_qty = 0
            sv_val = 0
            cl_val = 0
            matched = False

            for oi in range(min(3, len(nums))):
                if matched:
                    break
                op_cand = nums[oi]
                if op_cand <= 0:
                    continue
                for si in range(oi + 1, min(oi + 4, len(nums))):
                    sale_cand = nums[si]
                    expected_cl = op_cand - sale_cand
                    if expected_cl < 0:
                        continue
                    for ci in range(si + 1, len(nums)):
                        if abs(nums[ci] - expected_cl) <= 1:
                            op = op_cand
                            sale = sale_cand
                            cl_qty = nums[ci]
                            sv_val = nums[ci - 1] if ci - 1 > si else 0
                            cl_val = nums[ci + 1] if ci + 1 < len(nums) else 0
                            matched = True
                            break
                    if matched:
                        break

            if not matched:
                op = nums[0]
                sale = nums[1] if len(nums) >= 2 else 0
                cl_qty = max(0, int(op - sale))
                sv_val = max(nums[2:]) if len(nums) >= 3 else 0

            lines_out.append({
                'product_name': product,
                'opening_qty': op,
                'sales_qty': sale,
                'sales_value': sv_val if sv_val > sale * 3 else None,
                'closing_qty': cl_qty,
                'closing_value': cl_val if cl_val > 0 else None,
            })

        if not lines_out:
            return None

        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv if total_sv > 0 else None,
                'closing_value': total_cv if total_cv > 0 else None,
            }
        }

    def _parse_medica_ultimate(self, text):
        """Medica Ultimate: PRODUCT | PACKING | OPSTK | PURCH | SALE | SALE VAL | IN/OT | STOCK | STK VAL"""
        lines_out = []
        div_sv = 0
        div_cv = 0
        text_lines = text.strip().split('\n')
        header_found = False

        for line in text_lines:
            upper = line.upper().strip()

            m = re.search(r'(?:Division|End\s+Of\s+Report)\s+Total\s+([\d,]+\.?\d*)\s+([\d,]+\.?\d*)', line, re.IGNORECASE)
            if m:
                div_sv = _safe_num(m.group(1))
                div_cv = _safe_num(m.group(2))
                continue

            if not header_found:
                if 'OPSTK' in upper or ('PURCH' in upper and 'SALE' in upper):
                    header_found = True
                continue

            if not line.strip():
                continue
            skip = ['DIVISION TOTAL', 'END OF REPORT', 'PAGE NO', 'PRODUCT DESCRIPTION',
                    'THIS PDF REPORT', 'MEDICA ULTIMATE', 'FROM DATE', 'TO DATE',
                    'DLNO', 'GSTIN', 'FSSAI', 'WEB SITE', 'EMAIL', 'MOBILE', 'PHONE',
                    'TO :', 'COMPANY :', 'STOCKIST']
            if any(x in upper for x in skip):
                continue
            if upper.startswith('-') or upper.startswith('='):
                continue

            num_matches = list(re.finditer(r'\b(-?\d[\d,]*\.?\d*)\b', line))
            if len(num_matches) < 7:
                continue
            num_values = [_safe_num(m_.group(1)) for m_ in num_matches]

            best_offset = 0
            found = False
            for offset in range(min(4, len(num_values) - 6)):
                ob = num_values[offset]
                rcpt = num_values[offset + 1]
                sale = num_values[offset + 2]
                inot = num_values[offset + 4]
                stock = num_values[offset + 5]
                if abs(ob + rcpt - sale + inot - stock) <= 1:
                    best_offset = offset
                    found = True
                    break
            if not found:
                for offset in range(min(4, len(num_values) - 6)):
                    ob = num_values[offset]
                    rcpt = num_values[offset + 1]
                    sale = num_values[offset + 2]
                    stock = num_values[offset + 5]
                    if abs(ob + rcpt - sale - stock) <= 2:
                        best_offset = offset
                        found = True
                        break

            product = line[:num_matches[best_offset].start()].strip().rstrip(' .-=')
            if len(product) < 3:
                continue

            ob = num_values[best_offset]
            rcpt = num_values[best_offset + 1]
            sale = num_values[best_offset + 2]
            sv = num_values[best_offset + 3]
            stock = num_values[best_offset + 5] if best_offset + 5 < len(num_values) else 0
            stk_val = num_values[best_offset + 6] if best_offset + 6 < len(num_values) else 0

            lines_out.append({
                'product_name': product,
                'opening_qty': ob,
                'receipts_qty': rcpt,
                'sales_qty': sale,
                'sales_value': sv if sv > 0 else None,
                'closing_qty': stock,
                'closing_value': stk_val if stk_val > 0 else None,
            })

        if not lines_out:
            return None

        row_sv = sum(it['sales_value'] or 0 for it in lines_out)
        row_cv = sum(it['closing_value'] or 0 for it in lines_out)
        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': div_sv if div_sv > 0 else (row_sv if row_sv > 0 else None),
                'closing_value': div_cv if div_cv > 0 else (row_cv if row_cv > 0 else None),
            }
        }

    def _parse_stock_sales_report(self, text):
        """Stock & Sales Report: Product | Pack | LstSL | Open | Recd | Sales | Close | Order | Pend | LstMove."""
        lines_out = []
        text_lines = text.strip().split('\n')
        header_found = False

        for line in text_lines:
            upper = line.upper().strip()
            if not header_found:
                if 'PRODUCT' in upper and ('LSTSL' in upper or 'OPEN' in upper):
                    header_found = True
                continue
            if upper.startswith('TOTAL') or upper.startswith('---') or upper.startswith('==='):
                continue
            if 'LAST MONTH' in upper or 'RECEIPT VALUE' in upper or 'CLOSING VALUE' in upper:
                continue
            if not line.strip():
                continue

            tokens = line.strip().split()
            tail_nums = []
            tail_start = len(tokens)
            for i in range(len(tokens) - 1, -1, -1):
                t = tokens[i]
                if t == '-' or re.match(r'^-?[\d,]+\.?\d*$', t) or re.match(r'^\d{2}/\d{2}/\d{2}$', t):
                    if re.match(r'^\d{2}/\d{2}/\d{2}$', t):
                        tail_start = i
                        break
                    tail_nums.insert(0, _safe_num(t))
                    tail_start = i
                elif t == '#':
                    continue
                else:
                    break

            if len(tail_nums) < 4:
                continue

            product = ' '.join(tokens[:tail_start]).strip()
            if not product or len(product) < 3:
                continue

            # LstSL, Open, Recd, Sales, Close, Order, Pend
            ob = tail_nums[1] if len(tail_nums) >= 5 else tail_nums[0]
            sq = tail_nums[3] if len(tail_nums) >= 5 else tail_nums[2]
            cq = tail_nums[4] if len(tail_nums) >= 5 else tail_nums[3]

            lines_out.append({
                'product_name': product,
                'opening_qty': ob,
                'sales_qty': sq,
                'closing_qty': cq,
                'sales_value': None,
                'closing_value': None,
            })

        if not lines_out:
            return None

        sv_footer = self._find_footer_sales_value(text)
        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': sv_footer,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': None,
            }
        }

    def _parse_generic_pdf(self, text):
        """Fallback: try to parse any text with product names and numbers."""
        lines_out = []
        text_lines = text.strip().split('\n')

        for line in text_lines:
            upper = line.upper().strip()
            if upper.startswith('TOTAL') or not line.strip():
                continue

            nums = re.findall(r'-?[\d,]+\.?\d*', line)
            nums = [_safe_num(n) for n in nums]
            if len(nums) < 3:
                continue

            product_match = re.match(
                r'^([A-Za-z][\w\s\.\-\(\)\/\'&]+?)(?:\s{2,}|\s+\d)', line.strip())
            if not product_match:
                continue
            product = product_match.group(1).strip()
            if len(product) < 3:
                continue

            lines_out.append({
                'product_name': product,
                'opening_qty': nums[0],
                'sales_qty': nums[1] if len(nums) >= 3 else 0,
                'closing_qty': nums[-1],
                'sales_value': None,
                'closing_value': None,
            })

        if not lines_out:
            return None

        sv_footer = self._find_footer_sales_value(text)
        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': sv_footer,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': None,
            }
        }

    def _find_footer_sales_value(self, text):
        """Find Sales Value in footer."""
        for line in text.strip().split('\n'):
            m = re.search(r'Sales\s+Value\s*[:\s]*([\d,]+\.?\d*)', line, re.IGNORECASE)
            if m:
                return _safe_num(m.group(1))
        return None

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
        cols = {}
        for r in range(1, min(15, ws.max_row + 1)):
            for c in range(1, ws.max_column + 1):
                hdr = str(ws.cell(row=r, column=c).value or '').strip().upper().replace('_', ' ').replace('\n', ' ')
                if not hdr:
                    continue
                if 'product' not in cols and ('PRODUCT' in hdr or 'ITEM' in hdr or 'MATERIAL' in hdr or 'PARTICULARS' in hdr):
                    cols['product'] = c
                    header_row = r
                elif 'sv' not in cols and ('SALE' in hdr or 'SALES' in hdr) and ('VALUE' in hdr or 'AMOUNT' in hdr or 'AMT' in hdr) and 'RET' not in hdr:
                    cols['sv'] = c
                elif 'cv' not in cols and 'CLOSING' in hdr and ('VALUE' in hdr or 'AMOUNT' in hdr) and 'RET' not in hdr:
                    cols['cv'] = c
                elif 'open' not in cols and (hdr.startswith('OPENING') or hdr in ('OPEN', 'OP', 'OP.STK')):
                    cols['open'] = c
                elif 'rcpt' not in cols and (hdr.startswith('PURCHASE') or hdr.startswith('RECEIPT')) and 'RET' not in hdr and 'FREE' not in hdr:
                    cols['rcpt'] = c
                elif 'sales' not in cols and (hdr.startswith('SALE') or hdr.startswith('ISSUE') or hdr in ('SOLD', 'CM-SALES', 'CM SALES')) and 'RET' not in hdr and 'FREE' not in hdr:
                    cols['sales'] = c
                elif 'close' not in cols and (hdr.startswith('CLOSING') or hdr in ('CLOSE', 'CL', 'BALANCE')):
                    cols['close'] = c
                elif hdr == 'RATE' or hdr == 'STOCK AMOUNT':
                    if hdr == 'RATE':
                        cols['rate'] = c
                    else:
                        cols.setdefault('cv', c)

        if not header_row or 'product' not in cols:
            wb.close()
            return None

        lines_out = []
        for r in range(header_row + 1, ws.max_row + 1):
            prod = ws.cell(row=r, column=cols['product']).value
            if not prod or str(prod).strip().lower().startswith('total'):
                continue
            prod = str(prod).strip()

            ob = _safe_num(ws.cell(row=r, column=cols['open']).value) if 'open' in cols else 0
            rcpt = _safe_num(ws.cell(row=r, column=cols['rcpt']).value) if 'rcpt' in cols else 0
            sq = _safe_num(ws.cell(row=r, column=cols['sales']).value) if 'sales' in cols else 0
            cq = _safe_num(ws.cell(row=r, column=cols['close']).value) if 'close' in cols else 0
            sv = _safe_num(ws.cell(row=r, column=cols['sv']).value) if 'sv' in cols else None
            cv = _safe_num(ws.cell(row=r, column=cols['cv']).value) if 'cv' in cols else None
            rate = _safe_num(ws.cell(row=r, column=cols['rate']).value) if 'rate' in cols else 0

            if sq == 0 and cq == 0 and ob == 0:
                continue

            if sv is None and rate > 0 and sq > 0:
                sv = round(sq * rate, 2)

            lines_out.append({
                'product_name': prod,
                'opening_qty': ob,
                'receipts_qty': rcpt,
                'sales_qty': sq,
                'closing_qty': cq,
                'sales_value': sv,
                'closing_value': cv,
            })

        wb.close()
        if not lines_out:
            return None

        total_sv = sum(it['sales_value'] or 0 for it in lines_out)
        total_cv = sum(it['closing_value'] or 0 for it in lines_out)
        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv if total_sv > 0 else None,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': total_cv if total_cv > 0 else None,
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
        cols = {}
        for r in range(min(15, ws.nrows)):
            for c in range(ws.ncols):
                hdr = str(ws.cell_value(r, c) or '').strip().upper().replace('_', ' ').replace('\n', ' ')
                if not hdr:
                    continue
                if 'product' not in cols and ('PRODUCT' in hdr or 'ITEM' in hdr or 'MATERIAL' in hdr or 'PARTICULARS' in hdr):
                    cols['product'] = c
                    header_row = r
                elif 'sv' not in cols and ('SALE' in hdr or 'SALES' in hdr) and ('VALUE' in hdr or 'AMOUNT' in hdr or 'AMT' in hdr) and 'RET' not in hdr:
                    cols['sv'] = c
                elif 'cv' not in cols and 'CLOSING' in hdr and ('VALUE' in hdr or 'AMOUNT' in hdr) and 'RET' not in hdr:
                    cols['cv'] = c
                elif 'open' not in cols and (hdr.startswith('OPENING') or hdr in ('OPEN', 'OP', 'OP.STK')):
                    cols['open'] = c
                elif 'rcpt' not in cols and (hdr.startswith('PURCHASE') or hdr.startswith('RECEIPT')) and 'RET' not in hdr and 'FREE' not in hdr:
                    cols['rcpt'] = c
                elif 'sales' not in cols and (hdr.startswith('SALE') or hdr.startswith('ISSUE') or hdr in ('SOLD', 'CM-SALES', 'CM SALES')) and 'RET' not in hdr and 'FREE' not in hdr:
                    cols['sales'] = c
                elif 'close' not in cols and (hdr.startswith('CLOSING') or hdr in ('CLOSE', 'CL', 'BALANCE')):
                    cols['close'] = c
                elif hdr == 'RATE':
                    cols['rate'] = c

        if header_row is None or 'product' not in cols:
            return None

        lines_out = []
        for r in range(header_row + 1, ws.nrows):
            prod = ws.cell_value(r, cols['product'])
            if not prod or str(prod).strip().lower().startswith('total'):
                continue
            prod = str(prod).strip()

            ob = _safe_num(ws.cell_value(r, cols['open'])) if 'open' in cols else 0
            rcpt = _safe_num(ws.cell_value(r, cols['rcpt'])) if 'rcpt' in cols else 0
            sq = _safe_num(ws.cell_value(r, cols['sales'])) if 'sales' in cols else 0
            cq = _safe_num(ws.cell_value(r, cols['close'])) if 'close' in cols else 0
            sv = _safe_num(ws.cell_value(r, cols['sv'])) if 'sv' in cols else None
            cv = _safe_num(ws.cell_value(r, cols['cv'])) if 'cv' in cols else None
            rate = _safe_num(ws.cell_value(r, cols['rate'])) if 'rate' in cols else 0

            if sq == 0 and cq == 0 and ob == 0:
                continue

            if sv is None and rate > 0 and sq > 0:
                sv = round(sq * rate, 2)

            lines_out.append({
                'product_name': prod,
                'opening_qty': ob,
                'receipts_qty': rcpt,
                'sales_qty': sq,
                'closing_qty': cq,
                'sales_value': sv,
                'closing_value': cv,
            })

        if not lines_out:
            return None

        total_sv = sum(it['sales_value'] or 0 for it in lines_out)
        total_cv = sum(it['closing_value'] or 0 for it in lines_out)
        return {
            'line_items': lines_out,
            'totals': {
                'sales_value': total_sv if total_sv > 0 else None,
                'sales_qty': sum(it['sales_qty'] for it in lines_out),
                'closing_value': total_cv if total_cv > 0 else None,
            }
        }

    # ── Image extraction (Tesseract fallback) ──

    def _extract_image(self, file_bytes):
        if not pytesseract:
            return None
        try:
            img = Image.open(BytesIO(file_bytes))
            gray = ImageOps.grayscale(img)
            enhancer = ImageEnhance.Contrast(gray)
            gray = enhancer.enhance(2.0)
            w, h = gray.size
            gray = gray.resize((w * 2, h * 2), Image.LANCZOS)
            text = pytesseract.image_to_string(gray, config='--psm 4 --oem 3')
        except Exception:
            return None

        if not text or len(text.strip()) < 50:
            return None

        upper = text.upper()
        if 'LSTSL' in upper or 'LAST MONTH' in upper.replace(' ', ''):
            return self._parse_stock_sales_report(text)
        if 'OPENING' in upper and 'ISSUE' in upper:
            return self._parse_ssa_text(text)

        return self._parse_generic_pdf(text)


AGM_FALLBACKS = {
    'AMIT_ASHOK_TYAGI': AmitAshokTyagiFallback,
}
