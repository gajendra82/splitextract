"""Base class for header-gated stock-statement format readers.

One subclass per software format (variants are separate classes). A reader
claims a statement only when `matches` finds its exact signature; anything else
returns "not mine" and the existing extractor result is left untouched.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# Canonical row keys: product, pack, ob, receipts, sales_qty, free, returns, cb, rate, value
ROW_KEYS = ("product", "pack", "ob", "receipts", "sales_qty", "free", "returns", "cb", "rate", "value")


@dataclass
class FormatDoc:
    """What a reader sees: the upload as bytes plus lazily opened views."""
    file_bytes: bytes
    filename: str
    ext: str  # ".pdf", ".xls", ".xlsx", ".csv", ".txt"
    _pdf: Any = field(default=None, repr=False)
    _sheets: Any = field(default=None, repr=False)

    @property
    def pdf(self):
        if self._pdf is None and self.ext == ".pdf":
            import fitz
            self._pdf = fitz.open(stream=self.file_bytes, filetype="pdf")
        return self._pdf

    @property
    def text(self) -> str:
        return "\n".join(p.get_text() for p in self.pdf) if self.pdf is not None else ""

    @property
    def sheets(self):
        if self._sheets is None and self.ext in (".xls", ".xlsx"):
            from services.sales_statement_extractor import _xls_iter_sheets
            self._sheets = _xls_iter_sheets(self.file_bytes, self.ext)
        return self._sheets or []

    def close(self) -> None:
        if self._pdf is not None:
            self._pdf.close()


@dataclass
class ParseResult:
    rows: List[Dict[str, Any]]
    printed: Dict[str, Optional[float]]  # footer totals as printed, e.g. {"sales_value": ..}


class StockFormatReader:
    software: str = ""
    name: str = ""
    file_types: tuple = ()

    def matches(self, doc: FormatDoc) -> bool:  # header gate; exact and cheap
        raise NotImplementedError

    def parse(self, doc: FormatDoc) -> ParseResult:
        raise NotImplementedError

    def self_check(self, result: ParseResult) -> Dict[str, Any]:
        """Row balance (OB + R + returns - S = CB where those columns exist) and total vs printed."""
        bad_rows = checked = 0
        for r in result.rows:
            if all(r.get(k) is not None for k in ("ob", "sales_qty", "cb")):
                checked += 1
                recv = (r.get("receipts") or 0) + (r.get("returns") or 0)
                if abs((r["ob"] + recv - r["sales_qty"]) - r["cb"]) > 0.5:
                    bad_rows += 1
        got = round(sum(r.get("value") or 0 for r in result.rows), 2)
        want = result.printed.get("sales_value")
        total_ok = want is not None and want > 0 and abs(got - want) <= max(1.0, 0.005 * want)
        return {"rows": len(result.rows), "balance_checked": checked, "balance_bad": bad_rows,
                "rows_value": got, "printed": want, "total_ok": total_ok}

    @property
    def method(self) -> str:
        return f"fmt_{self.software}_{self.name}"
