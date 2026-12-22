"""Registry of header-gated stock-statement format readers.

Runs after every existing specific fallback. A class whose gate does not match
is skipped; the first class that matches parses the file, and its result is
used only if the self-check ties to the printed total.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

from services.stock_formats.base import FormatDoc, StockFormatReader

logger = logging.getLogger(__name__)

REGISTRY: List[StockFormatReader] = []


def register(reader: StockFormatReader) -> StockFormatReader:
    REGISTRY.append(reader)
    return reader


def stock_format_registry_fallback(
    result: Dict[str, Any], file_bytes: bytes, filename: str, ext: str
) -> Dict[str, Any]:
    if result.get("statements") or not REGISTRY:
        return result
    doc = FormatDoc(file_bytes, filename, (ext or Path(filename).suffix).lower())
    try:
        for reader in REGISTRY:
            if doc.ext not in reader.file_types or not reader.matches(doc):
                continue
            parsed = reader.parse(doc)
            check = reader.self_check(parsed)
            if not parsed.rows or not check["total_ok"]:
                logger.info("STOCK_FORMAT_CLASS %s file=%s skipped %s", reader.method, filename, check)
                return result
            from services.sales_statement_extractor import empty_line_item
            items = []
            for r in parsed.rows:
                it = empty_line_item()
                it.update({"product_name": r["product"], "packing": r.get("pack"),
                           "opening_qty": r.get("ob") or 0.0, "receipts_qty": r.get("receipts") or 0.0,
                           "sales_qty": r.get("sales_qty") or 0.0, "closing_qty": r.get("cb") or 0.0,
                           "sales_value": r.get("value") or 0.0})
                it["extra"] = {k: r[k] for k in ("free", "returns", "rate") if r.get(k) is not None}
                items.append(it)
            out = dict(result)
            out["line_items"] = items
            totals = dict(out.get("totals") or {})
            totals["sales_value"] = parsed.printed.get("sales_value")
            totals["extra"] = {"extraction_method": reader.method, "format_class": reader.method}
            out["totals"] = totals
            logger.info("STOCK_FORMAT_CLASS %s file=%s rows=%d", reader.method, filename, len(items))
            return out
    except Exception:
        logger.exception("STOCK_FORMAT_CLASS failed file=%s", filename)
    finally:
        doc.close()
    return result
