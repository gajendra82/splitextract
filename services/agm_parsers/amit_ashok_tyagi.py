"""AGM parsers for Amit Ashok Tyagi's territory (Maharashtra / Gujarat).

Formats seen:
- B04 Medica Ultimate "S T O C K  S T A T E M E N T" with SALE VAL column + Division Total footer
- B08 BlueFox "Stock and sales Statement from" with Closing Value / Sales Value columns
- B12 BlueFox variant with Sa val / Cl val columns (JANATA, ANAND PHARMA)
- B18 MARG "Stock & Sales Report" with footer-only Sales Value
- B27 BALDAWA "Stock Statment" with per-item Stock-Value / Sales-Value + TOTALS footer
- PROMPT "Stock Statement (Datewise)" with Sales Amount / Closing Amount columns
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from services.agm_parsers import BaseAGMParser, empty_line_item

_num_re = re.compile(r"[\d,]+\.?\d*")


def _n(s: str) -> float:
    s = s.replace(",", "").strip()
    try:
        return float(s)
    except (ValueError, TypeError):
        return 0.0


class MedicaUltimateParser(BaseAGMParser):
    """B04 Medica Ultimate: spaced header, SALE VAL column, Division Total footer.

    Header: PRODUCT DESCRIPTION PACKING OPSTK PURCH SALE SALE VAL IN/OTSTOCK STK VAL ...
    Items:  ASHVAGANDHA CAP 1X60CAP 126 0 83 16442 0 43 7590 86 83
    Footer: Division Total 216325 108114S 28172E 0
    """

    name = "medica_ultimate"
    region = "maharashtra"

    _header_re = re.compile(r"S\s+T\s+O\s+C\s+K\s+S\s+T\s+A\s+T\s+E\s+M\s+E\s+N\s+T")
    _col_re = re.compile(r"(?i)OPSTK\s+PURCH\s+SALE\s+SALE\s*VAL")
    _footer_re = re.compile(r"(?i)(?:division|end\s+of\s+report)\s+total\s+([\d,]+)")
    _item_re = re.compile(
        r"^(.+?)\s+"           # product name (greedy until numbers)
        r"(\S+)\s+"            # packing
        r"(\d+)\s+"            # OPSTK
        r"(\d+)\s+"            # PURCH
        r"(\d+)\s+"            # SALE qty
        r"(\d+)\s+"            # SALE VAL
        r"(\d+)\s+"            # IN/OTSTOCK
        r"(\d+)\s+"            # closing qty or STK VAL part 1
        r"(\d+)"               # STK VAL or more
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_cols = False
        for line in text_lines[:15]:
            if self._header_re.search(line):
                has_header = True
            if self._col_re.search(line):
                has_cols = True
        if has_header and has_cols:
            return "medica_ultimate"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = self._item_re.match(line.strip())
        if not m:
            return None
        name = m.group(1).strip()
        if re.match(r"(?i)(HIMALAYA|Division|End\s+Of|This\s+PDF|From\s+Date|PRODUCT\s+DESC)", name):
            return None
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = m.group(2)
        item["opening_qty"] = _n(m.group(3))
        item["receipts_qty"] = _n(m.group(4))
        item["sales_qty"] = _n(m.group(5))
        item["sales_value"] = _n(m.group(6))
        return item

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in text_lines:
            m = self._footer_re.search(line)
            if m:
                return _n(m.group(1))
        return None

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        footer_sv = None

        for line in text_lines:
            fm = self._footer_re.search(line)
            if fm:
                footer_sv = _n(fm.group(1))
                continue
            item = self.parse_line(line)
            if item:
                items.append(item)

        if not items:
            return None

        item_sv = sum(it.get("sales_value", 0) for it in items)
        total_sv = footer_sv if footer_sv and footer_sv > item_sv else item_sv

        return {
            "line_items": items,
            "totals": {
                "sales_value": total_sv,
                "sales_qty": sum(it.get("sales_qty", 0) for it in items),
                "opening_qty": sum(it.get("opening_qty", 0) for it in items),
                "extra": {
                    "extraction_method": "medica_ultimate_parser",
                    "medica_footer_sv": footer_sv,
                    "medica_item_sv": item_sv,
                },
            },
        }


class BaldawaParser(BaseAGMParser):
    """B27 BALDAWA: Code Item Description Packing ... Stock-Value Sales-Value + TOTALS footer.

    Items: 2153 ASHVAGANDHA CAP (HIMALAYA60 CAP 27 60 68 85 66 1 22 4077.50 13074.60
    Footer: TOTALS 156162.04 542596.91  (Stock-Value, Sales-Value)
    """

    name = "baldawa"
    region = "maharashtra"

    _header_re = re.compile(r"(?i)stock-value\s+sales-value")
    _footer_re = re.compile(r"(?i)^\s*TOTALS\s+([\d,.]+)\s+([\d,.]+)")
    _item_re = re.compile(
        r"^\d+\s+"                     # code
        r"(.+?)\s+"                    # item description
        r"(\d[\d,.]*)\s+"              # last numeric before the two value columns
        r"([\d,.]+)\s+"                # Stock-Value
        r"([\d,.]+)\s*$"               # Sales-Value
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for line in text_lines[:10]:
            if self._header_re.search(line):
                return "baldawa"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = self._item_re.match(line.strip())
        if not m:
            return None
        item = empty_line_item()
        item["product_name"] = m.group(1).strip()
        item["closing_value"] = _n(m.group(3))
        item["sales_value"] = _n(m.group(4))
        return item

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in text_lines:
            m = self._footer_re.search(line)
            if m:
                return _n(m.group(2))
        return None

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        footer_sv = None

        for line in text_lines:
            fm = self._footer_re.search(line)
            if fm:
                footer_sv = _n(fm.group(2))
                continue
            item = self.parse_line(line)
            if item:
                items.append(item)

        if not items:
            return None

        item_sv = sum(it.get("sales_value", 0) for it in items)
        total_sv = footer_sv if footer_sv and footer_sv > item_sv else item_sv

        return {
            "line_items": items,
            "totals": {
                "sales_value": total_sv,
                "extra": {
                    "extraction_method": "baldawa_parser",
                    "baldawa_footer_sv": footer_sv,
                    "baldawa_item_sv": item_sv,
                },
            },
        }


class GayatriPromptParser(BaseAGMParser):
    """PROMPT variant with Sr No. and Free+Amount columns (GAYATRI style).

    Header: Sr No. Product Name Pack OpStk Pur Sales ClStk
            Qty Qty Qty Free Amount Qty Amount A3Mn E/E Age Exp
    Items:  1 ASHVAGANDHA TAB 60T 40 60 38 0 7107 60 10591 63 09-29 00 0

    Uses token-based parsing (count 11 data columns from right) because
    Pack can be a pure number (e.g. "200") indistinguishable from data columns.
    """

    name = "gayatri_prompt"
    region = "gujarat"

    _header_re = re.compile(r"(?i)stock\s+statement\s+\(datewise\)")
    _srno_col_re = re.compile(r"(?i)sr\s+no\.\s+product\s+name")
    _powered_re = re.compile(r"(?i)powered\s+by:\s+prompt")
    _data_tok_re = re.compile(r"^[\d,.]+$|^\d{2}-\d{2}$")

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_srno = False
        for line in text_lines[:15]:
            if self._header_re.search(line):
                has_header = True
            if self._srno_col_re.search(line):
                has_srno = True
        if has_header and has_srno:
            return "gayatri_prompt"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        line = line.strip()
        if not re.match(r"^\d+\s+[A-Z]", line):
            return None
        tokens = line.split()
        if len(tokens) < 13:
            return None
        tokens = tokens[1:]
        n = len(tokens)
        data = None
        pack = None
        name_tokens = None
        for dcols in (11, 10):
            if n < dcols + 2:
                continue
            d = tokens[n - dcols:]
            p = tokens[n - dcols - 1]
            nm = tokens[:n - dcols - 1]
            if nm and re.match(r"^[\d,.]+$", d[0]):
                data = d
                pack = p
                name_tokens = nm
                break
        if data is None or not name_tokens:
            return None
        name = " ".join(name_tokens)
        if re.match(r"(?i)(HIMALAYA|THE\s+HIMALAY|total|for,\s|authorized|powered|bills|o/s|pending)", name):
            return None
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = pack
        item["opening_qty"] = _n(data[0])
        item["receipts_qty"] = _n(data[1])
        item["sales_qty"] = _n(data[2])
        item["sales_value"] = _n(data[4]) if len(data) > 4 else 0.0
        item["closing_qty"] = _n(data[5]) if len(data) > 5 else 0.0
        item["closing_value"] = _n(data[6]) if len(data) > 6 else 0.0
        return item

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for line in text_lines:
            item = self.parse_line(line)
            if item:
                items.append(item)

        if not items:
            return None

        item_sv = sum(it.get("sales_value", 0) for it in items)

        return {
            "line_items": items,
            "totals": {
                "sales_value": item_sv,
                "sales_qty": sum(it.get("sales_qty", 0) for it in items),
                "opening_qty": sum(it.get("opening_qty", 0) for it in items),
                "closing_qty": sum(it.get("closing_qty", 0) for it in items),
                "extra": {
                    "extraction_method": "gayatri_prompt_parser",
                },
            },
        }


class PromptStockFreeParser(BaseAGMParser):
    """PROMPT variant with Free columns (SHREE NRUSINH style).

    Header: Product Name Pack OpStk Pur Sales ClStk
            Qty Qty Free Qty Free mount Qty Amount A3Mn E/E Age
    Items:  4 ASHWAGANDHA TABL 60 TAB 46 60 0 16 0 2989 90 15886 22 3
    """

    name = "prompt_stock_free"
    region = "gujarat"

    _header_re = re.compile(r"(?i)stock\s+statement\s+\(datewise\)")
    _free_col_re = re.compile(r"(?i)qty\s+free\s+qty\s+free\s+mount")
    _powered_re = re.compile(r"(?i)powered\s+by:\s+prompt")
    _item_re = re.compile(
        r"^\d+\s+"                     # serial number
        r"(.+?)\s+"                    # product name
        r"(\S+)\s+"                    # packing
        r"(\d+)\s+"                    # OpStk
        r"(\d+)\s+(\d+)\s+"           # Pur qty, Pur Free
        r"(\d+)\s+(\d+)\s+"           # Sales qty, Sales Free
        r"(\d+)\s+"                    # Sales Amount (mount)
        r"(\d+)\s+"                    # ClStk qty
        r"(\d+)"                       # ClStk Amount
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_free = False
        for line in text_lines[:15]:
            if self._header_re.search(line):
                has_header = True
            if self._free_col_re.search(line):
                has_free = True
        if has_header and has_free:
            return "prompt_stock_free"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = self._item_re.match(line.strip())
        if not m:
            return None
        name = m.group(1).strip()
        if re.match(r"(?i)(HIMALAYA|THE\s+HIMALAY|total|for,\s|authorized|powered|bills)", name):
            return None
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = m.group(2)
        item["opening_qty"] = _n(m.group(3))
        item["receipts_qty"] = _n(m.group(4))
        item["sales_qty"] = _n(m.group(6))
        item["sales_value"] = _n(m.group(8))
        item["closing_qty"] = _n(m.group(9))
        item["closing_value"] = _n(m.group(10))
        return item

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for line in text_lines:
            item = self.parse_line(line)
            if item:
                items.append(item)

        if not items:
            return None

        item_sv = sum(it.get("sales_value", 0) for it in items)

        return {
            "line_items": items,
            "totals": {
                "sales_value": item_sv,
                "sales_qty": sum(it.get("sales_qty", 0) for it in items),
                "opening_qty": sum(it.get("opening_qty", 0) for it in items),
                "closing_qty": sum(it.get("closing_qty", 0) for it in items),
                "extra": {
                    "extraction_method": "prompt_stock_free_parser",
                },
            },
        }


class PromptStockParser(BaseAGMParser):
    """PROMPT "Stock Statement (Datewise)" with Sales Amount column (basic variant).

    Header: Product Name Pack OpStk Pur Sales ClStk
            Qty Qty Qty mount Qty Amount A3Mn E/E Age
    Items:  1 AACTARIL SOAP 1X75GM 11 0 3 263 8 701 3 25 -
    Footer: Total: 554 63 215 33841 402 56732
    Powered By: PROMPT
    """

    name = "prompt_stock"
    region = "gujarat"

    _header_re = re.compile(r"(?i)stock\s+statement\s+\(datewise\)")
    _powered_re = re.compile(r"(?i)powered\s+by:\s+prompt")
    _srno_col_re = re.compile(r"(?i)sr\s+no\.\s+product\s+name")
    _free_col_re = re.compile(r"(?i)qty\s+free\s+qty\s+free\s+mount")
    _footer_re = re.compile(r"(?i)^\s*total:?\s+([\d,]+(?:\s+[\d,]+)*)")
    _item_re = re.compile(
        r"^\d+\s+"                     # serial number
        r"(.+?)\s+"                    # product name
        r"(\S+)\s+"                    # packing
        r"(\d+)\s+"                    # OpStk
        r"(\d+)\s+"                    # Pur (may include Free)
        r"(\d+)\s+"                    # Sales qty (may include Free)
        r"(\d+)\s+"                    # Sales Amount (mount)
        r"(\d+)\s+"                    # ClStk qty
        r"(\d+)"                       # ClStk Amount
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_prompt = False
        for line in text_lines[:15]:
            if self._header_re.search(line):
                has_header = True
            if self._srno_col_re.search(line):
                return None
            if self._free_col_re.search(line):
                return None
        if not has_header:
            return None
        for line in text_lines[-5:]:
            if self._powered_re.search(line):
                has_prompt = True
        if has_header and has_prompt:
            return "prompt_stock"
        if has_header:
            for line in text_lines:
                if self._powered_re.search(line):
                    return "prompt_stock"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = self._item_re.match(line.strip())
        if not m:
            return None
        name = m.group(1).strip()
        if re.match(r"(?i)(HIMALAYA|THE\s+HIMALAY|total|for,\s|authorized|powered)", name):
            return None
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = m.group(2)
        item["opening_qty"] = _n(m.group(3))
        item["receipts_qty"] = _n(m.group(4))
        item["sales_qty"] = _n(m.group(5))
        item["sales_value"] = _n(m.group(6))
        item["closing_qty"] = _n(m.group(7))
        item["closing_value"] = _n(m.group(8))
        return item

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in reversed(text_lines):
            if self._powered_re.search(line):
                continue
            m = self._footer_re.search(line)
            if m:
                nums = re.findall(r"[\d,]+", m.group(1))
                float_nums = [_n(n) for n in nums]
                if len(float_nums) >= 4:
                    return float_nums[3]
                break
        return None

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        footer_sv = self.extract_footer_sv(text_lines)

        for line in text_lines:
            item = self.parse_line(line)
            if item:
                items.append(item)

        if not items:
            return None

        item_sv = sum(it.get("sales_value", 0) for it in items)
        total_sv = footer_sv if footer_sv and footer_sv > 0 else item_sv

        return {
            "line_items": items,
            "totals": {
                "sales_value": total_sv,
                "sales_qty": sum(it.get("sales_qty", 0) for it in items),
                "opening_qty": sum(it.get("opening_qty", 0) for it in items),
                "closing_qty": sum(it.get("closing_qty", 0) for it in items),
                "extra": {
                    "extraction_method": "prompt_stock_parser",
                    "prompt_footer_sv": footer_sv,
                    "prompt_item_sv": item_sv,
                },
            },
        }


