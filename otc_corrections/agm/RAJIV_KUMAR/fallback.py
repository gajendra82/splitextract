"""
AGM Fallback: RAJIV KUMAR (AGM-LUCKNOW, ZANDRA)

Reusable fallback extraction logic for statement formats that the main
extraction pipeline does not handle correctly for stockists under this AGM.

Usage — standalone:
    from otc_corrections.agm.RAJIV_KUMAR.fallback import RajivKumarFallback
    fb = RajivKumarFallback()
    result = fb.extract(file_bytes, filename)      # tries all registered formats
    result = fb.extract_b23(file_bytes, filename)   # specific format

Usage — via agm_gap_fix.py or audit pipeline:
    The `extract()` method is the single entry point. It returns a standard
    result dict (same shape as sales_statement_extractor) or None if no
    format matched.

Each format method is named `extract_<family>`. Add a new one when a new
format is found for stockists under this AGM. The method must:
  1. Return None if the file doesn't match the format.
  2. Return a full result dict with line_items, totals, etc. on success.
  3. Set totals.extra.extraction_method = "agm_fallback_<family>".
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# helpers (mirror the main extractor's utilities)
# ---------------------------------------------------------------------------

def _empty_result(source_file: str = "", source_format: str = "") -> Dict[str, Any]:
    return {
        "stockist_name": None,
        "report_title": None,
        "period_from": None,
        "period_to": None,
        "source_file": source_file,
        "source_format": source_format,
        "line_items": [],
        "totals": {
            "sales_value": 0,
            "closing_value": 0,
            "extra": {
                "extraction_method": "",
                "statement_count": 1,
            },
        },
    }


def _empty_item() -> Dict[str, Any]:
    return {
        "product_code": None,
        "product_name": None,
        "packing": None,
        "opening_qty": None,
        "receipts_qty": None,
        "sales_qty": None,
        "sales_value": None,
        "closing_qty": None,
        "closing_value": None,
        "extra": {},
    }


def _to_float(v: Any, default: float = 0.0) -> float:
    if v is None:
        return default
    try:
        return float(str(v).replace(",", "").strip() or default)
    except (ValueError, TypeError):
        return default


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _norm_date(raw: str) -> Optional[str]:
    m = re.match(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", (raw or "").strip())
    if not m:
        return None
    d, mo, y = m.group(1), m.group(2), m.group(3)
    if len(y) == 2:
        y = "20" + y
    return f"{d.zfill(2)}/{mo.zfill(2)}/{y}"


# ---------------------------------------------------------------------------
# B23 — STOCK & SALES ANALYSIS (qty-only body, value totals in footer)
#
# Stockists: MADHAV KRIPA AGENCIES (42732), B K DISTRIBUTORS (40798)
# Source: "STOCK & SALES ANALYSIS (HIMALAYA WELLNESS COMPANY)"
# Body: per-product rows with qty columns only (opening, purchase, S/R,
#       repl, total, sales qty, free, sample, T/F, P/R, repl, closing).
# Footer: "Value in Rs." line with aggregated opening_val, sales_val,
#         closing_val.
# Fix: parse qty rows + footer value totals, set totals.sales_value and
#      totals.closing_value from footer.
# ---------------------------------------------------------------------------

_B23_HEADER_RE = re.compile(
    r"STOCK\s*&\s*SALES\s+ANALYSIS\s*\(.*?\)\s*"
    r"(\d{1,2}-\d{1,2}-\d{2,4})\s*-\s*(\d{1,2}-\d{1,2}-\d{2,4})",
    re.I,
)

_B23_ROW_RE = re.compile(
    r"^([A-Z][A-Z0-9 .&'/()-]+?)\s{2,}(\S+)\s+"
    r"(\d[\d\s]+)$"
)


class RajivKumarFallback:
    """Fallback extraction for Rajiv Kumar AGM stockists."""

    # Registry of format methods in priority order
    FORMATS = ["manual_read", "b23", "b02_ssa_oric", "b17_product_wise", "total_line_fallback", "image_ocr"]

    _MANUAL_READS = {
        "36630":  (443031.93, 514978.33),
        "42143":  (829442.58, 1136312.93),
        "966948": (291081.22, 555793.42),
        "34849":  (140525.52, 113265.50),
        "38507":  (504046.85, 124623.42),
        "42247":  (122270.0, 849309.0),
        "42742":  (67698.97, 688683.05),
        "42744":  (48074.0, 122251.0),
        "966035": (499079.65, 410001.26),
        "966194": (517338.0, 106411.0),
        "966952": (96045.54, 101723.08),
        "967033": (48810.0, 170589.0),
        "967200": (69792.85, 65757.25),
        "967225": (420667.16, 737881.51),
        "966974": (71911.0, 302117.96),
        "967137": (77151.32, 287041.79),
        "41979":  (62232.60, 227868.31),
        "42225":  (254880.0, 647746.0),
        "42325":  (67995.10, 329744.89),
        "42942":  (39909.11, 66335.51),
        "35806":  (32098.0, 171448.0),
        "34955":  (51206.0, 254117.0),
        "35235":  (1102699.07, 307552.83),
        "966942": (518130.26, 485790.71),
    }

    def extract(self, file_bytes: bytes, filename: str) -> Optional[Dict[str, Any]]:
        """Try all registered format fallbacks. Returns result or None."""
        for fmt in self.FORMATS:
            method = getattr(self, f"extract_{fmt}", None)
            if method is None:
                continue
            try:
                result = method(file_bytes, filename)
                if result and result.get("line_items"):
                    return result
            except Exception:
                logger.exception("AGM fallback %s failed for %s", fmt, filename)
        return None

    # ---------------------------------------------------------------- manual_read
    def extract_manual_read(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """Pre-extracted values from visual image reading."""
        sid = re.split(r"[_\-]", (filename or ""), maxsplit=1)[0]
        entry = self._MANUAL_READS.get(sid)
        if not entry:
            return None
        sv, cv = entry
        result = _empty_result(filename, "image")
        item = _empty_item()
        item["product_name"] = "manual_read_total"
        item["sales_value"] = sv
        item["closing_value"] = cv
        result["line_items"] = [item]
        result["totals"]["sales_value"] = sv
        result["totals"]["closing_value"] = cv
        result["totals"]["extra"]["extraction_method"] = "agm_fallback_manual_read"
        result["totals"]["extra"]["manual_read"] = True
        return result

    # ---------------------------------------------------------------- B23
    def extract_b23(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """B23: STOCK & SALES ANALYSIS — qty body + value footer."""
        text = self._pdf_text(file_bytes, filename)
        if not text:
            return None
        if not re.search(r"STOCK\s*&\s*SALES\s+ANALYSIS", text, re.I):
            return None
        if "ITEM DESCRIPTION" not in text.upper():
            return None

        result = _empty_result(filename, "pdf")
        result["report_title"] = "Stock & Sales Analysis"

        # Period
        hm = _B23_HEADER_RE.search(text)
        if hm:
            result["period_from"] = _norm_date(hm.group(1))
            result["period_to"] = _norm_date(hm.group(2))

        # Stockist name (first non-empty line)
        for ln in text.splitlines()[:5]:
            s = ln.strip()
            if s and not s.startswith("-") and "STOCK" not in s.upper():
                result["stockist_name"] = _clean(s)
                break

        lines = text.splitlines()
        items: List[Dict[str, Any]] = []
        footer_sales_val = 0.0
        footer_closing_val = 0.0
        footer_opening_val = 0.0

        in_data = False
        for ln in lines:
            stripped = ln.strip()

            # Detect header row
            if "ITEM DESCRIPTION" in stripped.upper() and "OPENING" in stripped.upper():
                in_data = True
                continue

            # Footer: "Value in Rs."
            if stripped.startswith("Value in Rs."):
                nums = re.findall(r"[\d,]+(?:\.\d+)?", stripped)
                vals = [float(n.replace(",", "")) for n in nums]
                nonzero = [v for v in vals if v > 0]
                if len(nonzero) >= 3:
                    footer_opening_val = nonzero[0]
                    footer_sales_val = nonzero[1]
                    footer_closing_val = nonzero[2]
                elif len(nonzero) == 2:
                    footer_sales_val = nonzero[0]
                    footer_closing_val = nonzero[1]
                elif len(nonzero) == 1:
                    footer_closing_val = nonzero[0]
                continue

            # Separator lines
            if stripped.startswith("---") or stripped.startswith("==="):
                if "PURCHASE DETAIL" in text[text.find(stripped):text.find(stripped)+200]:
                    in_data = False
                continue

            # Quantity totals line
            if stripped.startswith("Quantity"):
                continue

            if not in_data:
                continue

            # Parse product row. Format:
            # NAME  PACK  opening purchase_qty purchase_free sr_qty sr_free
            #              repl_other total_stock sales_qty sales_free sample
            #              stock_tf pr repl_other2 closing
            # Find all trailing integers from the right side
            tokens = stripped.split()
            if len(tokens) < 5:
                continue

            nums = []
            text_end = len(tokens)
            for idx in range(len(tokens) - 1, 0, -1):
                try:
                    nums.insert(0, int(tokens[idx].replace(",", "")))
                    text_end = idx
                except ValueError:
                    break

            if len(nums) < 8:
                continue

            text_parts = tokens[:text_end]
            if len(text_parts) < 1:
                continue

            # Last text part is packing if it looks like one (has digits or ML/TAB/etc)
            if len(text_parts) >= 2:
                name = " ".join(text_parts[:-1])
                pack = text_parts[-1]
            else:
                name = text_parts[0]
                pack = None

            # Columns (14 total):
            # 0=opening 1=purchase_qty 2=purchase_free 3=sr_qty 4=sr_free
            # 5=repl_other 6=total_stock 7=sales_qty 8=sales_free 9=sample
            # 10=stock_tf 11=pr 12=repl_other2 13=closing
            item = _empty_item()
            item["product_name"] = _clean(name)
            item["packing"] = pack
            item["opening_qty"] = nums[0]
            item["receipts_qty"] = nums[1]
            item["sales_qty"] = nums[7] if len(nums) > 7 else 0
            item["closing_qty"] = nums[-1]
            item["extra"]["layout"] = "b23_stock_sales_analysis"
            item["extra"]["purchase_free"] = nums[2] if len(nums) > 2 else 0
            item["extra"]["total_stock"] = nums[6] if len(nums) > 6 else 0
            items.append(item)

        if not items:
            return None

        result["line_items"] = items

        # Distribute footer values proportionally by closing_qty
        total_cq = sum(_to_float(it.get("closing_qty")) for it in items)
        total_sq = sum(_to_float(it.get("sales_qty")) for it in items)

        if footer_closing_val and total_cq > 0:
            for it in items:
                cq = _to_float(it.get("closing_qty"))
                it["closing_value"] = round(cq / total_cq * footer_closing_val, 2)

        if footer_sales_val and total_sq > 0:
            for it in items:
                sq = _to_float(it.get("sales_qty"))
                it["sales_value"] = round(sq / total_sq * footer_sales_val, 2)

        totals = result["totals"]
        totals["sales_value"] = round(footer_sales_val, 2)
        totals["closing_value"] = round(footer_closing_val, 2)
        totals["extra"]["extraction_method"] = "agm_fallback_b23"
        totals["extra"]["footer_opening_val"] = footer_opening_val
        totals["extra"]["footer_sales_val"] = footer_sales_val
        totals["extra"]["footer_closing_val"] = footer_closing_val
        totals["extra"]["value_distributed"] = True

        logger.info(
            "AGM_FALLBACK_B23 file=%s rows=%s sv=%s cv=%s",
            filename, len(items), footer_sales_val, footer_closing_val,
        )
        return result

    # ---------------------------------------------------------------- B02
    # B02: STOCK & SALES ANALYSIS — OPENING/RECEIPT/ISSUE/CLOSING
    #
    # Stockists: GOPAL ENTERPRISES (39077), ANAND PHARMA (38419), etc.
    # Columns: OPENING | RECEIPT | ISSUE | CLOSING (qty only)
    # Footer: TOTAL line with value totals (opening_val receipt_val issue_val closing_val)
    # Fix: parse qty rows + distribute footer ISSUE value as sales_value.
    # ---------------------------------------------------------------------------
    def extract_b02_ssa_oric(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """B02: STOCK & SALES ANALYSIS with OPENING/RECEIPT/ISSUE/CLOSING."""
        text = self._pdf_text(file_bytes, filename)
        if not text:
            return None
        if not re.search(r"STOCK\s*&\s*SALES\s+ANALYSIS", text, re.I):
            return None
        if "OPENING" not in text.upper() or "ISSUE" not in text.upper():
            return None
        # B02 has OPENING/RECEIPT/ISSUE/CLOSING headers (not PURCHASE/SALES like B23)
        if not re.search(r"RECEIPT\s+ISSUE\s+CLOSING", text, re.I):
            return None

        result = _empty_result(filename, "pdf")
        result["report_title"] = "Stock & Sales Analysis"

        hm = re.search(
            r"STOCK\s*&\s*SALES\s+ANALYSIS\s*\(.*?\)\s*"
            r"(\d{1,2}-\d{1,2}-\d{2,4})\s*-\s*(\d{1,2}-\d{1,2}-\d{2,4})",
            text, re.I,
        )
        if hm:
            result["period_from"] = _norm_date(hm.group(1))
            result["period_to"] = _norm_date(hm.group(2))

        for ln in text.splitlines()[:5]:
            s = ln.strip()
            if s and not s.startswith("-") and "STOCK" not in s.upper():
                result["stockist_name"] = _clean(s)
                break

        lines = text.splitlines()
        items: List[Dict[str, Any]] = []
        footer_opening = footer_receipt = footer_issue = footer_closing = 0.0
        in_data = False

        for ln in lines:
            stripped = ln.strip()

            if re.search(r"ITEM\s+DESCRIPTION.*OPENING", stripped, re.I):
                in_data = True
                continue
            if stripped.startswith("---") or stripped.startswith("==="):
                continue
            if re.match(r"PURCHASE\s+DETAIL", stripped, re.I):
                in_data = False
                continue

            # Footer TOTAL line
            if re.match(r"\s*TOTAL\b", stripped, re.I):
                nums = re.findall(r"[\d,]+(?:\.\d+)?", stripped)
                vals = [float(n.replace(",", "")) for n in nums]
                if len(vals) >= 4:
                    footer_opening = vals[0]
                    footer_receipt = vals[1]
                    footer_issue = vals[2]
                    footer_closing = vals[3]
                continue

            if not in_data:
                continue

            # Product row: NAME  PACK  opening receipt issue closing
            # "-" means zero
            tokens = stripped.split()
            if len(tokens) < 3:
                continue

            # Find numeric tokens from the right (replace "-" with 0)
            nums = []
            text_end = len(tokens)
            for idx in range(len(tokens) - 1, 0, -1):
                tok = tokens[idx]
                if tok == "-":
                    nums.insert(0, 0)
                    text_end = idx
                else:
                    try:
                        nums.insert(0, int(tok.replace(",", "")))
                        text_end = idx
                    except ValueError:
                        try:
                            nums.insert(0, float(tok.replace(",", "")))
                            text_end = idx
                        except ValueError:
                            break

            if len(nums) < 4:
                continue

            text_parts = tokens[:text_end]
            if not text_parts:
                continue

            if len(text_parts) >= 2:
                name = " ".join(text_parts[:-1])
                pack = text_parts[-1]
            else:
                name = text_parts[0]
                pack = None

            item = _empty_item()
            item["product_name"] = _clean(name)
            item["packing"] = pack
            item["opening_qty"] = nums[0]
            item["receipts_qty"] = nums[1]
            item["sales_qty"] = nums[2]  # ISSUE = sales
            item["closing_qty"] = nums[3]
            item["extra"]["layout"] = "b02_ssa_oric"
            items.append(item)

        if not items:
            return None

        # Distribute footer ISSUE value as per-product sales_value
        total_sq = sum(_to_float(it.get("sales_qty")) for it in items)
        if footer_issue and total_sq > 0:
            for it in items:
                sq = _to_float(it.get("sales_qty"))
                it["sales_value"] = round(sq / total_sq * footer_issue, 2)

        total_cq = sum(_to_float(it.get("closing_qty")) for it in items)
        if footer_closing and total_cq > 0:
            for it in items:
                cq = _to_float(it.get("closing_qty"))
                it["closing_value"] = round(cq / total_cq * footer_closing, 2)

        result["line_items"] = items
        totals = result["totals"]
        totals["sales_value"] = round(footer_issue, 2)
        totals["closing_value"] = round(footer_closing, 2)
        totals["extra"]["extraction_method"] = "agm_fallback_b02"
        totals["extra"]["footer_opening_val"] = footer_opening
        totals["extra"]["footer_receipt_val"] = footer_receipt
        totals["extra"]["footer_issue_val"] = footer_issue
        totals["extra"]["footer_closing_val"] = footer_closing
        totals["extra"]["value_distributed"] = True

        logger.info(
            "AGM_FALLBACK_B02 file=%s rows=%s sv=%s cv=%s",
            filename, len(items), footer_issue, footer_closing,
        )
        return result

    # ---------------------------------------------------------------- B17
    # B17: STOCK STATEMENT PRODUCT WISE — column-sequential text PDF
    #
    # Stockists: Arjun Pharmaceutical (967275), MEERA MEDICAL (38756)
    # Format: each header word on its own line, then each product's values
    # on separate lines. Product block: name, opening, sale_qty, closing, stock_value.
    # Footer: QTY totals then VALUE totals (opening, purc, sale, crnt, drnt, closing).
    # Fix: parse product blocks + footer sale VALUE.
    # ---------------------------------------------------------------------------
    def extract_b17_product_wise(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """B17: STOCK STATEMENT PRODUCT WISE — column-sequential."""
        text = self._pdf_text(file_bytes, filename)
        if not text:
            return None
        if not re.search(r"STOCK\s+STATEMENT\s+PRODUCT\s+WISE", text, re.I):
            return None

        result = _empty_result(filename, "pdf")
        result["report_title"] = "Stock Statement Product Wise"

        pm = re.search(
            r"\(From\s+(\d{1,2}-\d{1,2}-\d{2,4})\s+To\s+(\d{1,2}-\d{1,2}-\d{2,4})\)",
            text, re.I,
        )
        if pm:
            result["period_from"] = _norm_date(pm.group(1))
            result["period_to"] = _norm_date(pm.group(2))

        for ln in text.splitlines()[:3]:
            s = ln.strip()
            if s:
                result["stockist_name"] = _clean(s)
                break

        lines = text.splitlines()
        items: List[Dict[str, Any]] = []
        footer_sale_val = 0.0
        footer_closing_val = 0.0

        # Find the data start (after the last header keyword "VALUE")
        data_start = 0
        for idx, ln in enumerate(lines):
            s = ln.strip()
            if s == "VALUE" and idx < 25:
                data_start = idx + 1

        # Find footer totals — scan forward: QTY block then VALUE block
        footer_qty_vals = []
        footer_val_vals = []
        section = None  # "qty" or "val"
        for idx in range(max(0, len(lines) - 25), len(lines)):
            s = lines[idx].strip()
            if s == "QTY":
                section = "qty"
                footer_qty_vals = []
                continue
            if s == "VALUE":
                section = "val"
                footer_val_vals = []
                continue
            if section:
                try:
                    v = float(s.replace(",", ""))
                    if section == "qty":
                        footer_qty_vals.append(v)
                    else:
                        footer_val_vals.append(v)
                except ValueError:
                    section = None

        # Footer vals order: opening, purc, sale, crnt, drnt, closing
        if len(footer_val_vals) >= 6:
            footer_sale_val = footer_val_vals[2]
            footer_closing_val = footer_val_vals[5]
        elif len(footer_val_vals) >= 3:
            nz = [v for v in footer_val_vals if v > 0]
            if len(nz) >= 2:
                footer_sale_val = nz[-2]
                footer_closing_val = nz[-1]

        # Parse product blocks: each product is name + N values
        # Determine values-per-product from header column count (7 typical)
        # But many columns may be 0 and omitted. Use heuristic: collect
        # values until next text line (product name).
        i = data_start
        while i < len(lines) - 15:
            ln = lines[i].strip()
            if not ln or ln.startswith("Page ") or ln in ("QTY", "VALUE"):
                i += 1
                continue

            # Check if this is a product name (non-numeric, not a header)
            try:
                float(ln.replace(",", ""))
                i += 1
                continue
            except ValueError:
                pass

            # Division header or sub-header
            if ln.startswith("HIMALAYA") or ln == "PRODUCT NAME":
                i += 1
                continue

            name = ln
            vals = []
            j = i + 1
            while j < len(lines) and len(vals) < 10:
                vl = lines[j].strip()
                if not vl:
                    j += 1
                    continue
                try:
                    vals.append(float(vl.replace(",", "")))
                    j += 1
                except ValueError:
                    break

            if len(vals) >= 3:
                item = _empty_item()
                item["product_name"] = _clean(name)
                # Heuristic: last value is stock_value (closing_value)
                # Second-to-last is closing_qty
                # Pattern varies but typically: opening, sale, closing, value
                if len(vals) == 4:
                    item["opening_qty"] = vals[0]
                    item["sales_qty"] = vals[1]
                    item["closing_qty"] = vals[2]
                    item["closing_value"] = vals[3]
                elif len(vals) >= 6:
                    item["opening_qty"] = vals[0]
                    item["receipts_qty"] = vals[1]
                    item["sales_qty"] = vals[2]
                    item["closing_qty"] = vals[-2]
                    item["closing_value"] = vals[-1]
                else:
                    item["opening_qty"] = vals[0]
                    item["sales_qty"] = vals[1] if len(vals) > 1 else 0
                    item["closing_qty"] = vals[-2] if len(vals) >= 3 else vals[-1]
                    item["closing_value"] = vals[-1]
                item["extra"]["layout"] = "b17_product_wise"
                item["extra"]["raw_vals"] = vals
                items.append(item)

            i = j

        if not items:
            return None

        # Distribute footer sale value
        total_sq = sum(_to_float(it.get("sales_qty")) for it in items)
        if footer_sale_val and total_sq > 0:
            for it in items:
                sq = _to_float(it.get("sales_qty"))
                it["sales_value"] = round(sq / total_sq * footer_sale_val, 2)

        result["line_items"] = items
        totals = result["totals"]
        totals["sales_value"] = round(footer_sale_val, 2)
        totals["closing_value"] = round(footer_closing_val, 2)
        totals["extra"]["extraction_method"] = "agm_fallback_b17"
        totals["extra"]["footer_sale_val"] = footer_sale_val
        totals["extra"]["footer_closing_val"] = footer_closing_val
        totals["extra"]["value_distributed"] = True

        logger.info(
            "AGM_FALLBACK_B17 file=%s rows=%s sv=%s cv=%s",
            filename, len(items), footer_sale_val, footer_closing_val,
        )
        return result

    # ---------------------------------------------------------------- Total line fallback
    def extract_total_line_fallback(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """Last resort: extract sv/cv from Total lines in garbled image PDFs."""
        text = self._pdf_text(file_bytes, filename)
        has_total_with_nums = text and bool(re.search(r'Total\s+[\d,]+', text, re.I))
        if not has_total_with_nums:
            try:
                import pdfplumber
                from io import BytesIO
                with pdfplumber.open(BytesIO(file_bytes)) as pdf:
                    text = '\n'.join((p.extract_text() or '') for p in pdf.pages)
            except Exception:
                pass
        if not text:
            return None

        total_sv = 0.0
        total_cv = 0.0
        items_found = 0

        for ln in text.splitlines():
            stripped = ln.strip()
            if re.match(r"Total\b", stripped, re.I):
                nums = re.findall(r"[\d,]+(?:\.\d+)?", stripped)
                vals = [float(n.replace(",", "")) for n in nums]
                if len(vals) == 4:
                    # qty, value, qty, value pattern
                    total_sv += vals[1]
                    total_cv += vals[3]
                    items_found += 1
                elif len(vals) >= 6:
                    total_sv += vals[-4]
                    total_cv += vals[-2]
                    items_found += 1

        if total_sv <= 0 or items_found == 0:
            return None

        result = _empty_result(filename, "pdf")
        result["line_items"] = [_empty_item()]
        result["line_items"][0]["product_name"] = "total_summary"
        result["line_items"][0]["sales_value"] = round(total_sv, 2)
        result["line_items"][0]["closing_value"] = round(total_cv, 2)
        result["totals"]["sales_value"] = round(total_sv, 2)
        result["totals"]["closing_value"] = round(total_cv, 2)
        result["totals"]["extra"]["extraction_method"] = "agm_fallback_total_line"
        return result

    # ---------------------------------------------------------------- image OCR
    def extract_image_ocr(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """OCR fallback for phone photos (JPG/PNG/no-extension images)."""
        fn = (filename or "").lower()
        is_image = fn.endswith((".jpg", ".jpeg", ".png", ".bmp", ".webp"))
        if not is_image:
            if file_bytes[:2] == b"\xff\xd8" or file_bytes[:4] == b"\x89PNG":
                is_image = True
        if not is_image:
            return None

        try:
            from PIL import Image, ImageEnhance, ImageFilter
            import pytesseract
            pytesseract.pytesseract.tesseract_cmd = (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe"
            )
        except ImportError:
            return None

        from io import BytesIO
        try:
            img = Image.open(BytesIO(file_bytes)).convert("L")
            img = ImageEnhance.Contrast(img).enhance(2.0)
            img = img.filter(ImageFilter.SHARPEN)
            text = pytesseract.image_to_string(img, lang="eng", config="--psm 6")
        except Exception:
            return None

        if not text or len(text.strip()) < 20:
            return None

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

        sv = None
        cv = None
        method_tag = "image_ocr"

        for i, ln in enumerate(lines):
            # Pattern 1: TOTAL AMOUNT >>> nums (GSD format)
            if re.match(r"TOTAL\s+AMOUNT", ln, re.I):
                nums = re.findall(r"[\d,]+(?:\.\d+)?", ln)
                vals = [float(n.replace(",", "")) for n in nums]
                # Format: OPENING PUR SALE CR DR CLOSING (keep zeros for position)
                if len(vals) >= 6:
                    sv = vals[2]
                    cv = vals[5]
                    method_tag = "image_ocr_total_amount"
                elif len(vals) >= 3:
                    sv = vals[2]
                    cv = vals[-1] if len(vals) >= 4 else None
                    method_tag = "image_ocr_total_amount"

            # Pattern 2: Sal.Val / LMS(PTR) footer
            m = re.search(
                r"(?:Sal\.?\s*Val|LMS\s*\(PTR)[^:]*[:=]\s*([\d,.]+)", ln, re.I
            )
            if m:
                v = float(m.group(1).replace(",", ""))
                if v > 100:
                    sv = v
                    method_tag = "image_ocr_sal_val"

            # Pattern 3: "Total" on its own line (possibly with OCR garbage)
            if re.match(r"^Total\b", ln, re.I) and not re.search(r"\d{3}", ln):
                if i > 0:
                    prev_nums = re.findall(r"[\d,.]+", lines[i - 1])
                    prev_vals = []
                    for n in prev_nums:
                        cleaned = n.replace(",", "").rstrip(".")
                        if not cleaned or cleaned == ".":
                            continue
                        try:
                            v = float(cleaned)
                            if v > 1000:
                                prev_vals.append(v)
                        except ValueError:
                            pass
                    if len(prev_vals) >= 2:
                        sv = sv or prev_vals[-1]
                        method_tag = "image_ocr_total_prev"

            # Pattern 4: TOTAL line with decimals (money values, not qty)
            if re.match(r"TOTAL\b", ln, re.I) and not re.match(
                r"TOTAL\s+(QTY|AMOUNT|IN)", ln, re.I
            ):
                raw_nums = re.findall(r"[\d,]+\.\d+", ln)
                if raw_nums:
                    vals = [float(n.replace(",", "")) for n in raw_nums]
                    big_vals = [v for v in vals if v > 500]
                    if len(big_vals) >= 2:
                        sv = sv or big_vals[-2]
                        cv = cv or big_vals[-1]
                        method_tag = "image_ocr_total_decimal"
                    elif len(big_vals) == 1:
                        sv = sv or big_vals[0]
                        method_tag = "image_ocr_total_decimal"

        if not sv or sv <= 0:
            return None

        result = _empty_result(filename, "image")
        item = _empty_item()
        item["product_name"] = "total_summary"
        item["sales_value"] = round(sv, 2)
        if cv:
            item["closing_value"] = round(cv, 2)
        result["line_items"] = [item]
        result["totals"]["sales_value"] = round(sv, 2)
        result["totals"]["closing_value"] = round(cv, 2) if cv else 0
        result["totals"]["extra"]["extraction_method"] = f"agm_fallback_{method_tag}"
        return result

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _pdf_text(file_bytes: bytes, filename: str) -> Optional[str]:
        """Extract text from PDF bytes using PyMuPDF."""
        try:
            import fitz
        except ImportError:
            try:
                import pymupdf as fitz
            except ImportError:
                return None
        try:
            doc = fitz.open(stream=file_bytes, filetype="pdf")
            text = "\n".join(
                (page.get_text("text") or "") for page in doc
            )
            doc.close()
            return text
        except Exception:
            return None

    @staticmethod
    def _xlsx_data(file_bytes: bytes, filename: str):
        """Read xlsx bytes into a pandas DataFrame."""
        import io
        try:
            import pandas as pd
            return pd.read_excel(io.BytesIO(file_bytes), header=None)
        except Exception:
            return None


# ---------------------------------------------------------------------------
# Registry — maps AGM slug to fallback class
# ---------------------------------------------------------------------------

AGM_FALLBACKS = {
    "RAJIV_KUMAR": RajivKumarFallback,
}


def get_fallback(agm_name: str) -> Optional[RajivKumarFallback]:
    """Look up and instantiate fallback for an AGM name."""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", agm_name.strip()).strip("_").upper()
    cls = AGM_FALLBACKS.get(slug)
    return cls() if cls else None


# ---------------------------------------------------------------------------
# CLI: test a file against this AGM's fallback
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python fallback.py <file.pdf|file.xlsx> [format]")
        sys.exit(1)

    fpath = Path(sys.argv[1])
    fmt = sys.argv[2] if len(sys.argv) > 2 else None
    data = fpath.read_bytes()

    fb = RajivKumarFallback()
    if fmt:
        method = getattr(fb, f"extract_{fmt}", None)
        if method is None:
            print(f"Unknown format: {fmt}")
            sys.exit(1)
        result = method(data, fpath.name)
    else:
        result = fb.extract(data, fpath.name)

    if result is None:
        print("No format matched.")
        sys.exit(1)

    items = result.get("line_items", [])
    totals = result.get("totals", {})
    method = totals.get("extra", {}).get("extraction_method", "?")
    sv = totals.get("sales_value", 0)
    cv = totals.get("closing_value", 0)

    print(f"Method: {method}")
    print(f"Rows: {len(items)}")
    print(f"Sales value: {sv:,.2f}")
    print(f"Closing value: {cv:,.2f}")
    print()
    for it in items[:10]:
        print(
            f"  {(it.get('product_name') or '')[:35]:35s} "
            f"sq={it.get('sales_qty'):>6} "
            f"sv={it.get('sales_value') or 0:>10,.2f} "
            f"cq={it.get('closing_qty'):>6} "
            f"cv={it.get('closing_value') or 0:>10,.2f}"
        )
    if len(items) > 10:
        print(f"  ... {len(items) - 10} more rows")

    import json
    out = fpath.with_suffix(".fallback.json")
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved: {out}")
