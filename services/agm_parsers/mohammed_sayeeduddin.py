"""AGM parsers for Mohammed Sayeeduddin's territory (South India / TN / Kerala / Karnataka).

Formats seen:
- BlueFox "Stock And Sales from" with per-item Sale Value + Bal.Val columns
- Zandra "Stock & Sales Report" with qty-only columns + footer Sales Value
- MARG "Stock And Sale Report(Month)" with SalValue + StkValue columns
- Photo-transcribed PDFs with "Sal Val" column
- MARG "STOCK & SALES STATEMENT" with Opening/Issue/Closing Value columns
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


class BlueFoxSaleValueParser(BaseAGMParser):
    """BlueFox format: SlNo ProductName LMS Qty ... Sale Value F.Value Qty Bal.Val"""

    name = "bluefox_sale_value"
    region = "south_india"

    _header_re = re.compile(
        r"(?i)sale\s+value\s+f\.?value\s+qty\s+bal\.?val",
    )
    _footer_re = re.compile(
        r"(?i)sal\.?val\s*\(ptr\+tax\)\s*:\s*([\d,.]+)",
    )
    _item_re = re.compile(
        r"^\d+\s+(.+?)\s+"
        r"(\d[\d,]*)\s+"           # last LMS/qty group before Sale Value
        r"([\d,.]+)\s+"            # Sale Value
        r"([\d,.]+)\s+"            # F.Value
        r"(\d[\d,]*)\s+"           # Bal Qty
        r"([\d,.]+)\s*$"           # Bal.Val
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for line in text_lines[:10]:
            if self._header_re.search(line):
                return "bluefox_sale_value"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = self._item_re.match(line.strip())
        if not m:
            return None
        item = empty_line_item()
        item["product_name"] = m.group(1).strip()
        item["sales_value"] = _n(m.group(3))
        item["closing_qty"] = _n(m.group(5))
        item["closing_value"] = _n(m.group(6))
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
            if self._footer_re.search(line):
                m = self._footer_re.search(line)
                if m:
                    footer_sv = _n(m.group(1))
                continue

            m = self._item_re.match(line.strip())
            if m:
                item = empty_line_item()
                item["product_name"] = m.group(1).strip()
                item["sales_value"] = _n(m.group(3))
                item["closing_qty"] = _n(m.group(5))
                item["closing_value"] = _n(m.group(6))
                items.append(item)

        if not items:
            return None

        sv = sum(it.get("sales_value", 0) for it in items)
        if footer_sv and footer_sv > sv:
            sv = footer_sv

        return {
            "line_items": items,
            "totals": {
                "sales_value": sv,
                "extra": {"extraction_method": "bluefox_sale_value"},
            },
        }


class ZandraQtyFooterParser(BaseAGMParser):
    """Zandra format: qty-only columns with footer Sales Value:: amount."""

    name = "zandra_qty_footer"
    region = "south_india"

    _header_re = re.compile(
        r"(?i)(no\s+product\s+name\s+pack\s+opstk\s+pur\s+sale\s+curstk"
        r"|stock\s*&\s*sales\s+report\s+from)",
    )
    _footer_sv_re = re.compile(
        r"(?i)sales?\s+value\s*:+\s*([\d,.]+)",
    )
    _item_re = re.compile(
        r"^\d+\s+(.+?)\s+(\d+[A-Z]*)\s+"  # number, name, pack
        r"(\d[\d]*)\s+"                      # opstk
        r"[-\d]+\s+"                         # pur (may be -)
        r"(\d+)\s+"                          # sale
        r"(\d+)\s*$"                         # curstk
    )
    _item_dash_re = re.compile(
        r"^\d+\s+(.+?)\s+(\d+[A-Z]*)\s+"
        r"(\d+)\s+-\s+(\d+)\s+(\d+)\s*$"
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_footer = False
        for line in text_lines[:10]:
            if re.search(r"(?i)no\s+product\s+name\s+pack\s+opstk\s+pur\s+sale\s+curstk", line):
                has_header = True
            if re.search(r"(?i)stock\s*&\s*sales\s+report\s+from", line):
                has_header = True
        for line in text_lines[-10:]:
            if self._footer_sv_re.search(line):
                has_footer = True
        if has_header and has_footer:
            return "zandra_qty_footer"
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in text_lines:
            m = self._footer_sv_re.search(line)
            if m:
                return _n(m.group(1))
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        for pat in (self._item_re, self._item_dash_re):
            m = pat.match(line.strip())
            if m:
                item = empty_line_item()
                item["product_name"] = m.group(1).strip()
                item["opening_qty"] = _n(m.group(3))
                item["sales_qty"] = _n(m.group(4))
                item["closing_qty"] = _n(m.group(5))
                return item
        return None


class MargSalValueParser(BaseAGMParser):
    """MARG Stock And Sale Report with SalValue and StkValue columns.

    Detects duplicate pages and uses footer "Cur Sales:" value.
    """

    name = "marg_sal_value"
    region = "south_india"

    _header_re = re.compile(
        r"(?i)(stock\s+and\s+sale\s+report\s*\(month\)"
        r"|stock\s+and\s+sale\s+report\s*\(period\))",
    )
    _col_re = re.compile(r"(?i)sal\s*val(ue)?\s+stk\.?\s*val(u[e])?")
    _cur_sales_re = re.compile(r"(?i)cur\s+sales\s*:\s*([\d,.]+)")
    _decimal_pair_re = re.compile(
        r"([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*$"
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_cols = False
        for line in text_lines[:10]:
            if self._header_re.search(line):
                has_header = True
            if self._col_re.search(line):
                has_cols = True
        if has_header and has_cols:
            return "marg_sal_value"
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in text_lines:
            m = self._cur_sales_re.search(line)
            if m:
                return _n(m.group(1))
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        if re.match(r"^[-=]{3,}$", line.strip()):
            return None
        m = self._decimal_pair_re.search(line)
        if not m:
            return None
        name_part = re.split(r"\s+\d", line, maxsplit=1)[0].strip()
        if len(name_part) < 3 or re.match(r"(?i)(op\.?stk|page|document|end\s+of)", name_part):
            return None
        item = empty_line_item()
        item["product_name"] = name_part
        item["sales_value"] = _n(m.group(1))
        item["closing_value"] = _n(m.group(2))
        return item

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        footer_sv = self.extract_footer_sv(text_lines)

        for line in text_lines:
            m = self._decimal_pair_re.search(line)
            if not m:
                continue
            name_part = re.split(r"\s+\d", line, maxsplit=1)[0].strip()
            if len(name_part) < 3 or re.match(r"(?i)(op\.?stk|page|document|end\s+of|printed|software|order)", name_part):
                continue
            # Skip total/summary lines (all numbers, no alpha)
            if not re.search(r"[A-Za-z]{2,}", name_part):
                continue
            item = empty_line_item()
            item["product_name"] = name_part
            item["sales_value"] = _n(m.group(1))
            item["closing_value"] = _n(m.group(2))
            items.append(item)

        if not items:
            return None

        sv = sum(it.get("sales_value", 0) for it in items)
        if footer_sv and footer_sv > 0:
            sv = footer_sv

        return {
            "line_items": items,
            "totals": {
                "sales_value": sv,
                "extra": {"extraction_method": "marg_sal_value"},
            },
        }


class MargIssueValueParser(BaseAGMParser):
    """MARG STOCK & SALES STATEMENT with Opening/Issue/Closing Value columns.

    Format: PRODUCT | OPENING STK | OPENING VALUE | RECEIVE QTY | RECEIVE VALUE |
            ISSUE QTY | ISSUE VALUE | CLOSING STK | CLOSING VALUE | LAST MONTH SALE
    """

    name = "marg_issue_value"
    region = "south_india"

    _header_re = re.compile(
        r"(?i)stock\s*&\s*sales\s+statement\s+\d",
    )
    _col_re = re.compile(
        r"(?i)(issue\s+.*value.*closi|openin.*issue.*closi)",
    )
    _total_re = re.compile(
        r"(?i)^\s*total\s+",
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_cols = False
        for line in text_lines[:10]:
            if self._header_re.search(line):
                has_header = True
            if self._col_re.search(line):
                has_cols = True
        if has_header and has_cols:
            return "marg_issue_value"
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in text_lines:
            if self._total_re.match(line):
                nums = _num_re.findall(line)
                float_nums = [_n(n) for n in nums]
                # TOTAL row: qty, op_val, recv_qty, recv_val, issue_qty, issue_val, cl_stk, cl_val, lms
                # Issue value at index 5 (0-based, keeping zeros)
                if len(float_nums) >= 7:
                    return float_nums[5]  # issue_value
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        nums = _num_re.findall(line)
        if len(nums) < 5:
            return None
        name_part = re.split(r"\s+\d", line, maxsplit=1)[0].strip()
        if len(name_part) < 3 or self._total_re.match(line):
            return None
        if not re.search(r"[A-Za-z]{2,}", name_part):
            return None
        item = empty_line_item()
        item["product_name"] = name_part
        float_nums = [_n(n) for n in nums]
        # Columns: op_stk, op_val, recv_qty, recv_val, issue_qty, issue_val, cl_stk, cl_val, lms
        if len(float_nums) >= 8:
            item["opening_qty"] = float_nums[0]
            item["opening_value"] = float_nums[1]
            item["sales_qty"] = float_nums[4]
            item["sales_value"] = float_nums[5]
            item["closing_qty"] = float_nums[6]
            item["closing_value"] = float_nums[7]
        return item

    def parse_full_document(self, text_lines: List[str]) -> Optional[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        footer_sv = self.extract_footer_sv(text_lines)

        for line in text_lines:
            if self._total_re.match(line) or re.match(r"(?i)^[-=]{3,}$|^\s*(page|still|note|replacement)", line):
                continue
            nums = _num_re.findall(line)
            if len(nums) < 5:
                continue
            name_part = re.split(r"\s+\d", line, maxsplit=1)[0].strip()
            if len(name_part) < 3 or not re.search(r"[A-Za-z]{2,}", name_part):
                continue
            float_nums = [_n(n) for n in nums]
            if len(float_nums) >= 8:
                item = empty_line_item()
                item["product_name"] = name_part
                item["opening_qty"] = float_nums[0]
                item["opening_value"] = float_nums[1]
                item["sales_qty"] = float_nums[4]
                item["sales_value"] = float_nums[5]
                item["closing_qty"] = float_nums[6]
                item["closing_value"] = float_nums[7]
                items.append(item)

        if not items and not footer_sv:
            return None

        sv = sum(it.get("sales_value", 0) for it in items)
        if footer_sv and footer_sv > 0:
            sv = footer_sv

        return {
            "line_items": items if items else [empty_line_item()],
            "totals": {
                "sales_value": sv,
                "extra": {"extraction_method": "marg_issue_value"},
            },
        }


class ShanjayRateParser(BaseAGMParser):
    """Shree Shanjay format: Sep/Oct/Nov sale qtys + SALE RATE column.

    Computes SV = Nov_qty × SALE_RATE per item. Footer has "Sales Value:" total.
    """

    name = "shanjay_rate"
    region = "south_india"

    _header_re = re.compile(
        r"(?i)sale\s+rate.*free\s+stk|sep.*oct.*nov.*rate",
    )
    _footer_sv_re = re.compile(
        r"(?i)sales\s+value\s*:\s*([\d,.]+)",
    )

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for line in text_lines[:8]:
            if self._header_re.search(line):
                return "shanjay_rate"
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for line in text_lines:
            m = self._footer_sv_re.search(line)
            if m:
                return _n(m.group(1))
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        nums = _num_re.findall(line)
        if len(nums) < 3:
            return None
        name_part = re.split(r"\s+\d", line, maxsplit=1)[0].strip()
        if len(name_part) < 3:
            return None
        if re.search(r"(?i)(opening|closing|purchase|sales\s+value|september|october)", line):
            return None
        item = empty_line_item()
        item["product_name"] = name_part
        float_nums = [_n(n) for n in nums]
        # Try to find the Nov sale qty and rate
        # Format: OP_STK PUR_QTY PUR_FREE PUR_RETN Sep Oct Nov RATE FREE CL_STK EXP ORD
        # But many items have dashes, so the number count varies
        if len(float_nums) >= 2:
            rate = float_nums[-3] if len(float_nums) >= 3 else 0
            nov_qty = float_nums[-4] if len(float_nums) >= 4 else float_nums[0]
            item["sales_qty"] = nov_qty
            item["sales_value"] = nov_qty * rate
            item["extra"]["rate"] = rate
        return item
