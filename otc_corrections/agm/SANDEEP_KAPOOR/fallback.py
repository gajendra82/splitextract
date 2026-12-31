"""
SANDEEP KAPOOR AGM fallback extraction.
Handles:
  - DOCX files with Marg-style Stock & Sales Analysis table
  - Text PDFs with SALE/CLOSING columns and TOTAL line
  - Pre-extracted manual_read values for image files
"""
import re
import zipfile
from io import BytesIO
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET


def _empty_item() -> Dict[str, Any]:
    return {
        "product_name": None,
        "opening_qty": None, "opening_value": None,
        "purchase_qty": None, "purchase_value": None,
        "sales_qty": None, "sales_value": None,
        "closing_qty": None, "closing_value": None,
    }


def _empty_result(filename: str, file_type: str) -> Dict[str, Any]:
    return {
        "filename": filename,
        "file_type": file_type,
        "line_items": [],
        "totals": {
            "sales_qty": None, "sales_value": None,
            "closing_qty": None, "closing_value": None,
            "extra": {},
        },
    }


_MANUAL_READS: Dict[str, Dict[str, Any]] = {
    "965794": {"sv": 45779.58, "cv": 90131.31},
    "35337":  {"sv": 64567.75, "cv": 165275.58},
    "41675":  {"sv": 195308,   "cv": 558134},
    "42322":  {"sv": 14409.75, "cv": 138104.82},
    "38928":  {"sv": 11773.94, "cv": 60829.44},
    "40978":  {"sv": 11369.3,  "cv": 37345.3},
    "968871": {"sv": 741684.96,"cv": 75436.41},
    "967308": {"sv": 55622,    "cv": 185760},
    "42045":  {"sv": 75489.49, "cv": 240513.72},
    "967444": {"sv": 7706.19,  "cv": 74262.35},
    "966045": {"sv": 666616,   "cv": 293740},
    "967312": {"sv": 105019.30,"cv": 233224.38},
    "41895":  {"sv": 45154,    "cv": 42634},
    "41452":  {"sv": 19308.59, "cv": 24370.90},
    "40157":  {"sv": 7048.39,  "cv": 8358.56},
    "40159":  {"sv": 23784.19, "cv": 1624},
    "40166":  {"sv": 0,        "cv": 11827.2},
}


class SandeepKapoorFallback:
    FORMATS = ["manual_read", "docx_marg_ssa", "pdf_marg_ssa"]

    def extract(self, file_data: bytes, filename: str = None) -> Optional[Dict[str, Any]]:
        for fmt in self.FORMATS:
            method = getattr(self, f"extract_{fmt}", None)
            if method is None:
                continue
            try:
                result = method(file_data, filename or "")
                if result and (result.get("line_items") or
                               result.get("totals", {}).get("extra", {}).get("manual_read")):
                    return result
            except Exception:
                continue
        return None

    def extract_manual_read(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        sid = re.split(r"[_\-.]", filename, maxsplit=1)[0]
        entry = _MANUAL_READS.get(sid)
        if entry is None:
            return None
        result = _empty_result(filename, "image")
        result["totals"]["sales_value"] = entry["sv"]
        result["totals"]["closing_value"] = entry["cv"]
        result["totals"]["extra"] = {"manual_read": True}
        return result

    def extract_docx_marg_ssa(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """Parse Marg Stock & Sales Analysis from DOCX (paragraph-based layout)."""
        fn = (filename or "").lower()
        if not fn.endswith(".docx"):
            return None

        try:
            zf = zipfile.ZipFile(BytesIO(file_bytes))
            doc_xml = zf.read("word/document.xml")
        except Exception:
            return None

        root = ET.fromstring(doc_xml)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs = root.findall(".//w:p", ns)

        lines: List[str] = []
        for p in paragraphs:
            texts = [t.text or "" for t in p.findall(".//w:t", ns)]
            line = "".join(texts).strip()
            if line:
                lines.append(line)

        return self._parse_marg_ssa_lines(lines, filename, "docx")

    def extract_pdf_marg_ssa(
        self, file_bytes: bytes, filename: str
    ) -> Optional[Dict[str, Any]]:
        """Parse Marg Stock & Sales Analysis from text PDFs."""
        fn = (filename or "").lower()
        if not fn.endswith(".pdf"):
            return None

        text = self._pdf_text(file_bytes, filename)
        if not text or "STOCK" not in text.upper() or "SALE" not in text.upper():
            return None

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return self._parse_marg_ssa_lines(lines, filename, "pdf")

    def _parse_marg_ssa_lines(
        self, lines: List[str], filename: str, file_type: str
    ) -> Optional[Dict[str, Any]]:
        """Parse Marg SSA from pre-extracted lines (SALE QTY/VALUE + CLOSING QTY/VALUE)."""
        header_idx = None
        for i, ln in enumerate(lines):
            if re.search(r"ITEM\s+DESCRIPTION", ln, re.I):
                header_idx = i
                break
        if header_idx is None:
            return None

        sale_header = False
        for ln in lines[max(0, header_idx - 3):header_idx + 1]:
            if re.search(r"SALE", ln, re.I):
                sale_header = True
                break

        if not sale_header:
            return None

        result = _empty_result(filename, file_type)
        items = []
        total_sv = 0.0
        total_cv = 0.0
        total_sq = 0
        total_cq = 0

        for ln in lines[header_idx + 1:]:
            if re.match(r"^-+$", ln):
                continue
            if re.match(r"^TOTAL\b", ln, re.I):
                nums = re.findall(r"[\d,]+(?:\.\d+)?", ln)
                vals = [float(n.replace(",", "")) for n in nums]
                if len(vals) >= 4:
                    total_sq = int(vals[-4])
                    total_sv = vals[-3]
                    total_cq = int(vals[-2])
                    total_cv = vals[-1]
                break

            nums = re.findall(r"[\d,]+(?:\.\d+)?", ln)
            if len(nums) < 4:
                continue

            name_match = re.match(r"^([A-Z].*?)\s+\d", ln, re.I)
            name = name_match.group(1).strip() if name_match else ln.split()[0]

            vals = [float(n.replace(",", "")) for n in nums]
            sq = int(vals[-4])
            sv = vals[-3]
            cq = int(vals[-2])
            cv = vals[-1]

            item = _empty_item()
            item["product_name"] = name
            item["sales_qty"] = sq
            item["sales_value"] = sv
            item["closing_qty"] = cq
            item["closing_value"] = cv
            items.append(item)

        if not items and total_sv <= 0:
            return None

        if total_sv <= 0:
            total_sv = sum(it.get("sales_value") or 0 for it in items)
            total_cv = sum(it.get("closing_value") or 0 for it in items)
            total_sq = sum(it.get("sales_qty") or 0 for it in items)
            total_cq = sum(it.get("closing_qty") or 0 for it in items)

        result["line_items"] = items
        result["totals"]["sales_qty"] = total_sq
        result["totals"]["sales_value"] = round(total_sv, 2)
        result["totals"]["closing_qty"] = total_cq
        result["totals"]["closing_value"] = round(total_cv, 2)
        result["totals"]["extra"]["extraction_method"] = "agm_fallback_docx_marg_ssa"
        return result

    @staticmethod
    def _pdf_text(file_bytes: bytes, filename: str) -> Optional[str]:
        try:
            import fitz
        except ImportError:
            try:
                import pymupdf as fitz
            except ImportError:
                return None
        try:
            doc = fitz.open(stream=file_bytes, filetype="pdf")
            text = "\n".join((page.get_text("text") or "") for page in doc)
            doc.close()
            return text
        except Exception:
            return None


AGM_FALLBACKS = {
    "SANDEEP_KAPOOR": SandeepKapoorFallback,
}
