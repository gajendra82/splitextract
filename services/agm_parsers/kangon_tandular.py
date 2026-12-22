"""AGM Bangalore — Kangon Tandular (Vacant).

Handles stockist PDF formats common in the Bangalore region:
- Saras-style: "<SlNo><ProductName> <Pack> Op TotPur ... TotSalQty SalAmt ... ClStock StockValue"
  Example stockists: SARAS PHARMA (SID 38828). 14 numeric columns.
- CityChem-style: "SlNo Product Pack Op.Stock TotPurQty TotSalQty Cl.Stock"
  Qty-only 4 columns. Summary footer has values. Example: CITY CHEM (SID 43383)
- Siva-style: "No Product Pack Opstk Pur Sale CurStk"
  Qty-only with footer "Sales Value:: <value>". Example: SIVA ENTERPRISES (SID 35596)
- Cannanore-style: "SlNo ProductName ... Op Pur PurF Sale SaleF ... SaleValue BalVal Bal"
  Many columns with per-item sale value + footer total. Example: CANNANORE DRUG CENTRE (SID 964870)
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from services.agm_parsers import BaseAGMParser, _sfb_num, empty_line_item


class BangaloreParser(BaseAGMParser):
    """Kangon Tandular — Vacant AGM Bangalore."""

    name = "bangalore"
    region = "Bangalore"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        # Full saras with 14 columns
        for ln in text_lines[:30]:
            low = ln.lower()
            if ("totpurqty" in low or "totsalqty" in low or "sr amt" in low) and "sal" in low:
                # Check if it's the full 14-column version or the 4-column version
                if "sal. amt" in low or "sr amt" in low or "salamt" in low.replace(" ", ""):
                    return "saras"
        for ln in text_lines[:30]:
            low = ln.lower()
            if "slno" in low and "sal. amt" in low:
                return "saras"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = re.match(r"^(\d{1,4})([A-Z].+)", line)
        if not m:
            return None
        rest = m.group(2)
        tokens = rest.split()
        nums_rev: list[str] = []
        for t in reversed(tokens):
            if re.match(r"^[\d,.]+$", t):
                nums_rev.append(t)
            else:
                break
        if len(nums_rev) < 10:
            return None
        nums = list(reversed(nums_rev))
        name_end = len(tokens) - len(nums)
        name = " ".join(tokens[:name_end]).strip()

        item = empty_line_item()
        item["product_name"] = name
        item["opening_qty"] = _sfb_num(nums[0])
        # Columns: Op TotPur TotSR SRAmt SalesQty SalesFree TotSalQty SalAmt LM BLM 2MB TotPR ClStock StockValue
        #          0   1      2     3     4        5         6         7      8   9   10  11    12      13
        if len(nums) >= 7:
            item["sales_qty"] = _sfb_num(nums[6])
        if len(nums) >= 8:
            item["sales_value"] = _sfb_num(nums[7])
        if len(nums) >= 13:
            item["closing_qty"] = _sfb_num(nums[12])
        if len(nums) >= 14:
            item["closing_value"] = _sfb_num(nums[13])
        return item


class CityChem4ColParser(BaseAGMParser):
    """CityChem qty-only format with summary footer values."""

    name = "citychem"
    region = "Bangalore"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:30]:
            low = ln.lower()
            if "slno" in low and "totsalqty" in low and "cl.stock" in low:
                # Must NOT have "sal. amt" or "sr amt" (that's full saras)
                if "sal. amt" not in low and "sr amt" not in low and "salamt" not in low.replace(" ", ""):
                    return "citychem"
            if "totpurqty" in low and "totsalqty" in low:
                if "sal. amt" not in low and "sr amt" not in low:
                    return "citychem"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        low = line.lower().strip()
        if not low or "slno" in low or "product" in low or "stock and" in low:
            return None
        if "summary" in low or "himalaya" in low or "page" in low or "non moving" in low:
            return None
        if "purchase" in low or "supplier" in low or "short expiry" in low:
            return None
        # Format: "N ProductName Pack Op Pur Sal Cl"
        m = re.match(r"^(\d{1,3})\s+(.+?)\s+(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$", line)
        if m:
            item = empty_line_item()
            item["product_name"] = m.group(2).strip()
            item["packing"] = m.group(3)
            item["opening_qty"] = _sfb_num(m.group(4))
            item["receipts_qty"] = _sfb_num(m.group(5))
            item["sales_qty"] = _sfb_num(m.group(6))
            item["closing_qty"] = _sfb_num(m.group(7))
            return item
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        """Extract sales value from Summary footer."""
        for i, ln in enumerate(text_lines):
            if ln.strip().lower() == "summary":
                # Next lines: "Summary OpStockValue Purchase Sales ClStockValue"
                # Then: "Goods Value <op> <pur> <sales> <cl>"
                for j in range(i + 1, min(i + 5, len(text_lines))):
                    low = text_lines[j].lower()
                    if "goods value" in low:
                        nums = re.findall(r"[\d,.]+", text_lines[j])
                        if len(nums) >= 3:
                            return _sfb_num(nums[2])  # 3rd number is Sales
        return None


class SivaQtyParser(BaseAGMParser):
    """Siva-style qty-only format with footer sales value."""

    name = "siva"
    region = "Bangalore"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:15]:
            low = ln.lower()
            if "opstk" in low and "pur" in low and "sale" in low and "curstk" in low:
                return "siva"
            if "stock & sales report" in low:
                return "siva"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        low = line.lower().strip()
        if not low or "product" in low or "company" in low or "stock &" in low:
            return None
        if low.startswith("=") or low.startswith("-") or low.startswith("*"):
            return None
        if "total" in low or "val:" in low or "sal:" in low or "moving" in low:
            return None
        if "date:" in low or "report" in low or "batch" in low:
            return None
        # "N ProductName Pack Opstk Pur Sale CurStk"
        m = re.match(r"^(\d{1,3})\s+(.+?)\s+(\S+)\s+(\d+)\s+([\d-]+)\s+([\d-]+)\s+(\d+)\s*$", line)
        if m:
            item = empty_line_item()
            item["product_name"] = m.group(2).strip()
            item["packing"] = m.group(3)
            item["opening_qty"] = _sfb_num(m.group(4))
            pur = m.group(5).replace("-", "0")
            sale = m.group(6).replace("-", "0")
            item["receipts_qty"] = _sfb_num(pur)
            item["sales_qty"] = _sfb_num(sale)
            item["closing_qty"] = _sfb_num(m.group(7))
            return item
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        """Extract sales value from footer line like 'Sales Value:: 69002.11'"""
        for ln in text_lines:
            m = re.search(r"sales\s+value\s*:+\s*([\d,.]+)", ln, re.IGNORECASE)
            if m:
                return _sfb_num(m.group(1))
        return None


class CannanoreParser(BaseAGMParser):
    """Cannanore Drug Centre format — many columns with per-item sale value."""

    name = "cannanore"
    region = "Bangalore"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:10]:
            low = ln.lower()
            if "sale" in low and "value" in low and "bal.val" in low:
                return "cannanore"
            if "manufacturer mailer" in low:
                return "cannanore"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        low = line.lower().strip()
        if not low or "slno" in low or "product" in low or "himalaya" in low:
            return None
        if low.startswith("-") or "printed" in low or "software" in low:
            return None
        if "op.stk" in low or "cl.stk" in low or "sal.val" in low:
            return None
        # "N ProductName-Pack nums..."
        m = re.match(r"^(\d{1,3})\s+(.+)", line)
        if not m:
            return None
        rest = m.group(2)
        tokens = rest.split()
        nums_rev = []
        for t in reversed(tokens):
            if re.match(r"^[\d,.]+$", t):
                nums_rev.append(t)
            else:
                break
        if len(nums_rev) < 4:
            return None
        nums = list(reversed(nums_rev))
        name_end = len(tokens) - len(nums)
        name = " ".join(tokens[:name_end]).strip()

        item = empty_line_item()
        item["product_name"] = name
        # Columns end with: ... SaleValue 0.00 BalQty BalVal
        # nums[-4] = SaleValue, nums[-2] = ClosingQty, nums[-1] = ClosingValue
        if len(nums) >= 4:
            item["sales_value"] = _sfb_num(nums[-4])
        item["closing_value"] = _sfb_num(nums[-1])
        item["closing_qty"] = _sfb_num(nums[-2])
        item["opening_qty"] = _sfb_num(nums[0])
        return item

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for ln in text_lines:
            m = re.search(r"sal\.val\s*\([^)]*\)\s*:\s*([\d,.]+)", ln, re.IGNORECASE)
            if m:
                return _sfb_num(m.group(1))
        return None
