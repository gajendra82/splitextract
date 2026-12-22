"""
RAJU ANTONY AGM fallback extraction.
Handles xlsx formats with Rate columns (A20) and value-column formats (B02-style SSA).
"""
import openpyxl
from pathlib import Path


class RajuAntonyFallback:
    FORMATS = ["a20_rate_qty", "a02_qty_footer", "ssa_value_columns"]

    @staticmethod
    def detect_format(file_path: str) -> str | None:
        p = Path(file_path)
        ext = p.suffix.lower()
        if ext not in ('.xlsx', '.xls'):
            return None
        if ext == '.xls':
            return None  # openpyxl can't read .xls
        try:
            wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
            ws = wb.active
            for row in ws.iter_rows(min_row=1, max_row=min(10, ws.max_row), values_only=True):
                headers = [str(c or '').strip().upper() for c in row]
                if 'RATE' in headers and any(h in headers for h in ('CM-SALES', 'SALE', 'SALES', 'CM SALES')):
                    wb.close()
                    return 'a20_rate_qty'
                if any('ISSUE' in h and 'VALUE' in h for h in headers):
                    wb.close()
                    return 'ssa_value_columns'
                if any('SALE' in h and 'VALUE' in h for h in headers):
                    wb.close()
                    return 'ssa_value_columns'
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
    def extract_a20_rate_qty(file_path: str) -> dict:
        """A20: has Rate column + sales qty. SV = Rate × Sales Qty."""
        wb = openpyxl.load_workbook(file_path, data_only=True)
        ws = wb.active

        header_row = None
        rate_col = None
        sale_col = None
        prod_col = None
        close_col = None
        open_col = None

        for r in range(1, min(15, ws.max_row + 1)):
            for c in range(1, ws.max_column + 1):
                hdr = str(ws.cell(row=r, column=c).value or '').strip().upper()
                if hdr == 'RATE':
                    rate_col = c
                    header_row = r
                elif hdr in ('CM-SALES', 'CM SALES', 'SALE', 'SALES'):
                    sale_col = c
                elif hdr in ('PRODUCT', 'PRODUCT DESCRIPTION', 'ITEM', 'ITEM DESCRIPTION'):
                    prod_col = c
                elif hdr in ('CLO.', 'CLOSING', 'CLOSING STOCK', 'CL'):
                    close_col = c
                elif hdr in ('OPEN', 'OPENING', 'OPENING STOCK', 'OP'):
                    open_col = c

        if not header_row or not rate_col or not sale_col:
            wb.close()
            return {'line_items': [], 'totals': {}}

        if not prod_col:
            prod_col = 2

        def safe_num(v):
            if v is None:
                return 0
            s = str(v).strip().replace(',', '')
            if s in ('', '-', '0'):
                return 0
            try:
                return float(s)
            except (ValueError, TypeError):
                return 0

        line_items = []
        total_sv = 0
        for r in range(header_row + 1, ws.max_row + 1):
            prod = ws.cell(row=r, column=prod_col).value
            if not prod or str(prod).strip().lower().startswith('total'):
                break
            rate = safe_num(ws.cell(row=r, column=rate_col).value)
            sq = safe_num(ws.cell(row=r, column=sale_col).value)
            sv = round(rate * sq, 2)
            cq = safe_num(ws.cell(row=r, column=close_col).value) if close_col else 0
            oq = safe_num(ws.cell(row=r, column=open_col).value) if open_col else 0

            total_sv += sv
            line_items.append({
                'product_name': str(prod).strip(),
                'sales_qty': sq,
                'sales_value': sv,
                'closing_qty': cq,
                'closing_value': round(rate * cq, 2),
                'opening_qty': oq,
            })

        wb.close()
        return {
            'line_items': line_items,
            'totals': {
                'sales_value': total_sv,
                'closing_value': sum(it['closing_value'] for it in line_items),
                'sales_qty': sum(it['sales_qty'] for it in line_items),
            }
        }

    @staticmethod
    def extract_a02_qty_footer(file_path: str) -> dict:
        """A02: qty-only body rows + value totals in footer."""
        from otc_corrections.agm.MINAL_POPLI.fallback import MinalPopliFallback
        return MinalPopliFallback.extract_a02_qty_footer(file_path)

    def extract(self, file_path: str) -> dict | None:
        fmt = self.detect_format(file_path)
        if fmt == 'a20_rate_qty':
            return self.extract_a20_rate_qty(file_path)
        if fmt == 'a02_qty_footer':
            return self.extract_a02_qty_footer(file_path)
        return None


AGM_FALLBACKS = {
    'RAJU_ANTONY': RajuAntonyFallback,
}
