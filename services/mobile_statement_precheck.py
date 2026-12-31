"""Cheap pre-upload checks for mobile /validate-document.

Uses only text already present in the file (PDF text layer, spreadsheet cells).
Does not run OCR or Gemini. Uncertain documents pass and are checked again
after the existing extraction workflow.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from typing import Dict, Optional, Tuple

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_STOCK_HINTS = (
    "opening", "receipt", "closing stock", "closing", "stock and sales",
    "stock & sales", "sales statement", "secondary sales",
)
_ORDER_HINTS = ("order form", "purchase order", "order no", "order number")
_INVOICE_HINTS = ("tax invoice", "invoice no", "invoice number", "bill of supply")


def inspect_mobile_statement(file_path: str, extension: str, statement_month: str) -> Optional[Dict]:
    """Return a rejection dict, or None when the file should continue."""
    text = _extract_text(file_path, extension)
    if not text or len(text.strip()) < 20:
        return None

    kind = _classify(text)
    if kind in {"order_form", "invoice"}:
        return {
            "error_code": "not_statement",
            "document_type": kind,
            "message": (
                "This is an order form / invoice. Please upload the stockist's "
                "stock & sales statement (opening, receipts, sales, closing)."
            ),
        }

    period = _printed_period(text)
    if period and statement_month and not _overlaps(period, statement_month):
        start, end = period
        return {
            "error_code": "period_mismatch",
            "document_type": kind or "unknown",
            "printed_period": {
                "from": start.strftime("%Y-%m-%d"),
                "to": end.strftime("%Y-%m-%d"),
            },
            "printed_month": start.strftime("%B %Y") if start.month == end.month and start.year == end.year else (
                start.strftime("%d %b %Y") + " – " + end.strftime("%d %b %Y")
            ),
            "message": (
                "This statement is for "
                + (start.strftime("%B %Y") if start.month == end.month else start.strftime("%d %b %Y"))
                + ". Please upload the "
                + _month_label(statement_month)
                + " statement."
            ),
        }

    return None


def _extract_text(file_path: str, extension: str) -> str:
    ext = (extension or "").lower()
    if ext == ".pdf":
        return _pdf_text(file_path)
    if ext == ".csv":
        return _csv_text(file_path)
    if ext in {".xlsx", ".xls"}:
        return _excel_text(file_path)
    return ""


def _pdf_text(file_path: str) -> str:
    try:
        import fitz
    except Exception:
        return ""
    try:
        doc = fitz.open(file_path)
    except Exception:
        return ""
    try:
        parts = []
        # Text layer only. Scanned PDFs have little text and stay uncertain.
        for index, page in enumerate(doc):
            if index >= 20:
                break
            parts.append(page.get_text("text") or "")
        return "\n".join(parts)
    finally:
        doc.close()


def _csv_text(file_path: str) -> str:
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as handle:
            rows = []
            for index, row in enumerate(csv.reader(handle)):
                if index >= 80:
                    break
                rows.append(" ".join(row))
            return "\n".join(rows)
    except Exception:
        return ""


def _excel_text(file_path: str) -> str:
    try:
        import openpyxl
    except Exception:
        return ""
    if not file_path.lower().endswith(".xlsx"):
        return ""
    try:
        book = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    except Exception:
        return ""
    try:
        parts = []
        for sheet in book.worksheets[:2]:
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= 80:
                    break
                parts.append(" ".join("" if cell is None else str(cell) for cell in row))
        return "\n".join(parts)
    finally:
        book.close()


def _classify(text: str) -> str:
    lowered = text.lower()
    stock_hits = sum(1 for hint in _STOCK_HINTS if hint in lowered)
    if stock_hits >= 2:
        return "stock_statement"
    if any(hint in lowered for hint in _ORDER_HINTS) and stock_hits == 0:
        return "order_form"
    if any(hint in lowered for hint in _INVOICE_HINTS) and stock_hits == 0:
        return "invoice"
    return "unknown"


def _printed_period(text: str) -> Optional[Tuple[datetime, datetime]]:
    patterns = [
        r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\s*(?:to|-|–)\s*:?\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})",
        r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\s*(?:to|-|–)\s*:?\s*(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})",
    ]
    match = re.search(patterns[0], text, re.IGNORECASE)
    if match:
        start = _date(match.group(1), match.group(2), match.group(3))
        end = _date(match.group(4), match.group(5), match.group(6))
        if start and end:
            return (start, end) if start <= end else (end, start)
    match = re.search(patterns[1], text, re.IGNORECASE)
    if match:
        start = _named_date(match.group(1), match.group(2), match.group(3))
        end = _named_date(match.group(4), match.group(5), match.group(6))
        if start and end:
            return (start, end) if start <= end else (end, start)
    return None


def _date(day: str, month: str, year: str) -> Optional[datetime]:
    try:
        year_i = int(year)
        if year_i < 100:
            year_i += 2000
        return datetime(year_i, int(month), int(day))
    except ValueError:
        return None


def _named_date(day: str, month: str, year: str) -> Optional[datetime]:
    month_i = _MONTHS.get(month.lower())
    if not month_i:
        return None
    try:
        return datetime(int(year), month_i, int(day))
    except ValueError:
        return None


def _overlaps(period: Tuple[datetime, datetime], statement_month: str) -> bool:
    if not re.match(r"^\d{4}-\d{2}$", statement_month or ""):
        return True
    year, month = [int(part) for part in statement_month.split("-")]
    start = datetime(year, month, 1)
    if month == 12:
        end = datetime(year + 1, 1, 1)
    else:
        end = datetime(year, month + 1, 1)
    period_start, period_end = period
    return period_start < end and period_end >= start


def _month_label(statement_month: str) -> str:
    try:
        return datetime.strptime(statement_month + "-01", "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        return statement_month


def csv_bytes_to_xlsx(file_bytes: bytes) -> bytes:
    """Convert a CSV statement into an in-memory workbook for the Excel reader."""
    import openpyxl

    text = file_bytes.decode("utf-8", errors="ignore")
    book = openpyxl.Workbook()
    sheet = book.active
    for row in csv.reader(io.StringIO(text)):
        sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()
