"""
MINAL POPLI AGM fallback extraction.
Handles formats that the main extraction server misses.
"""
import openpyxl
import re
from pathlib import Path


class MinalPopliFallback:
    FORMATS = ["a02_qty_footer", "b01_pdf_tabular"]

    @staticmethod
    def detect_format(file_path: str) -> str | None:
        p = Path(file_path)
        ext = p.suffix.lower()
        if ext in ('.xlsx', '.xls'):
            try:
                wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
                ws = wb.active
                for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=1, values_only=True):
                    val = str(row[0] or '').strip().lower()
                    if val in ('total value', 'total', 'grand total'):
                        wb.close()
                        return 'a02_qty_footer'
                wb.close()
            except Exception:
                pass
        return None

    @staticmethod
    def extract_a02_qty_footer(file_path: str) -> dict:
        """A02 format: qty-only body rows + value totals in footer row.
        Columns: ITEM, PACK, OPENING, PURCHASE, FREE, P.RETURN, FREE, SALE, FREE, S.RETURN, FREE, OTHERS, CLOSING
        Footer row: 'Total Value' with values in same columns.
        """
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb.active

        header_row = None
        footer_row = None
        sale_col = None
        closing_col = None
        opening_col = None
        item_col = None
        pack_col = None

        for r in range(1, ws.max_row + 1):
            cell_1 = ws.cell(row=r, column=1).value
            if cell_1 and str(cell_1).strip().upper() == 'ITEM':
                header_row = r
                for c in range(1, ws.max_column + 1):
                    hdr = str(ws.cell(row=r, column=c).value or '').strip().upper()
                    if hdr == 'ITEM':
                        item_col = c
                    elif hdr == 'PACK':
                        pack_col = c
                    elif hdr in ('SALE', 'SALES'):
                        sale_col = c
                    elif hdr == 'CLOSING':
                        closing_col = c
                    elif hdr == 'OPENING':
                        opening_col = c
            if cell_1 and 'total' in str(cell_1).strip().lower():
                footer_row = r

        if not header_row or not sale_col:
            wb.close()
            return {'line_items': [], 'totals': {}}

        total_sv = 0
        total_cv = 0
        if footer_row:
            sv_val = ws.cell(row=footer_row, column=sale_col).value
            total_sv = float(sv_val) if sv_val and str(sv_val).replace('.', '').replace('-', '').isdigit() else 0
            if closing_col:
                cv_val = ws.cell(row=footer_row, column=closing_col).value
                total_cv = float(cv_val) if cv_val and str(cv_val).replace('.', '').replace('-', '').isdigit() else 0

        line_items = []
        for r in range(header_row + 1, (footer_row or ws.max_row + 1)):
            item_val = ws.cell(row=r, column=item_col).value if item_col else None
            if not item_val or str(item_val).strip() == '':
                continue
            if 'total' in str(item_val).strip().lower():
                break

            def safe_num(v):
                if v is None:
                    return 0
                s = str(v).strip().replace(',', '')
                if s == '' or s == '-' or s.strip() == '':
                    return 0
                try:
                    return float(s)
                except (ValueError, TypeError):
                    return 0

            sq = safe_num(ws.cell(row=r, column=sale_col).value)
            cq = safe_num(ws.cell(row=r, column=closing_col).value) if closing_col else 0
            oq = safe_num(ws.cell(row=r, column=opening_col).value) if opening_col else 0
            pack = str(ws.cell(row=r, column=pack_col).value or '') if pack_col else ''

            line_items.append({
                'product_name': str(item_val).strip(),
                'pack': pack.strip(),
                'sales_qty': sq,
                'closing_qty': cq,
                'opening_qty': oq,
                'sales_value': 0,
                'closing_value': 0,
            })

        wb.close()

        total_sq = sum(it['sales_qty'] for it in line_items)
        if total_sq > 0 and total_sv > 0:
            for it in line_items:
                ratio = it['sales_qty'] / total_sq if total_sq else 0
                it['sales_value'] = round(total_sv * ratio, 2)
        if total_sq > 0 and total_cv > 0:
            total_cq = sum(it['closing_qty'] for it in line_items) or 1
            for it in line_items:
                ratio = it['closing_qty'] / total_cq if total_cq else 0
                it['closing_value'] = round(total_cv * ratio, 2)

        return {
            'line_items': line_items,
            'totals': {
                'sales_value': total_sv,
                'closing_value': total_cv,
                'sales_qty': total_sq,
            }
        }

    def extract(self, file_path: str) -> dict | None:
        fmt = self.detect_format(file_path)
        if fmt == 'a02_qty_footer':
            return self.extract_a02_qty_footer(file_path)
        return None


AGM_FALLBACKS = {
    'MINAL_POPLI': MinalPopliFallback,
}
