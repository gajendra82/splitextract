"""AGM Mumbai — Vikram Aditya Maruti Kapare (Vacant).

Handles stockist PDF formats common in the Mumbai region:
- Murli-style: "SNo 7digitCode ProductName MRP SecRate Opening Primary Closing"
  Example stockists: MURLI PHARMACEUTICALS (SID 967279)
- Gayatri-style: Many columns ending in "Sa val" (last numeric column)
  Example: GAYATRI MEDICAL DISTRIBUTORS (SID 36166)
- Ubale-style: "Particulars Pkg Open Purch Sales SalesVal Misc Cls ClosingVal"
  Example: UBALE AGENCIES (SID 35826)
- S5-style: "ItemDesc TotalStock Sales ClosingStock" qty-only, footer has values
  Example: S5 PHARMACEUTICALS (SID 37777)
- Sharda-style: "ProductName Pack LstSL Open Recd Sales Close Order Pend" qty-only, footer SV
  Example: SHARDA PHARMACEUTICALS (SID 967720)
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from services.agm_parsers import BaseAGMParser, _sfb_num, empty_line_item

# "SNo Code ProductName MRP Rate Opening Primary Closing"
_SN_CODE_RE = re.compile(
    r"^(\d+)\s+(\d{7})\s+(.+?)\s+(\d+)\s+([\d.]+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s*$"
)

# Wrapped: "SNo Code MRP Rate Opening Primary Closing" (name was on previous line)
_SN_CODE_WRAPPED_RE = re.compile(
    r"^(\d+)\s+(\d{7})\s+(\d+)\s+([\d.]+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s*$"
)

# Gayatri: "ProductName ### Unit Comp Op OpVal Purc Scm PurcVal SR SRVal Sale Scm WSale OctSale SepSale SaVal"
# Last number on line is SaVal (sales value)
_GAYATRI_LINE_RE = re.compile(
    r"^(.+?)\s+#{2,}\s+(.+?)\s+HIMAL\s+(.+)$", re.IGNORECASE
)

# Ubale: "ProductName Pkg Open Purch - Sales - Closing ClosingVal SalesVal"
# Pattern: name + pkg + numbers where last 2 are closing_value and sales_value
_UBALE_LINE_RE = re.compile(
    r"^(.+?)\s+(\S+)\s+(\d+)\s+(\d+|-)\s+(\d+|-)\s+(\d+)\s+(-)\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s*$"
)


class MumbaiParser(BaseAGMParser):
    """Vikram Aditya Maruti Kapare — Vacant AGM Mumbai."""

    name = "mumbai"
    region = "Mumbai"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:30]:
            low = ln.lower()
            if "material" in low and "mrp" in low and ("sec" in low or "rate" in low):
                return "murli"
            if "s.no" in low and "material" in low and "code" in low:
                return "murli"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        # Full line: SNo Code ProductName MRP Rate Opening Primary Closing
        m = _SN_CODE_RE.match(line)
        if m:
            item = empty_line_item()
            item["product_name"] = m.group(3).strip()
            item["product_code"] = m.group(2)
            item["opening_qty"] = _sfb_num(m.group(6))
            item["receipts_qty"] = _sfb_num(m.group(7))
            item["closing_qty"] = _sfb_num(m.group(8))
            return item

        # Wrapped line: name was on previous line, this line has SNo Code + numbers
        m2 = _SN_CODE_WRAPPED_RE.match(line)
        if m2 and prev_unmatched:
            item = empty_line_item()
            item["product_name"] = prev_unmatched
            item["product_code"] = m2.group(2)
            item["opening_qty"] = _sfb_num(m2.group(5))
            item["receipts_qty"] = _sfb_num(m2.group(6))
            item["closing_qty"] = _sfb_num(m2.group(7))
            return item

        return None


class GayatriParser(BaseAGMParser):
    """Gayatri Medical format — many columns, last is sales value."""

    name = "gayatri"
    region = "Mumbai"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:30]:
            low = ln.lower()
            if "sa val" in low:
                return "gayatri"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        # Skip headers, page breaks, "Continued", "Totals" lines
        low = line.lower().strip()
        if not low or low.startswith("product") or low.startswith("page") or low.startswith("continued"):
            return None
        if low.startswith("totals") or "stock and sales" in low or "company:" in low:
            return None
        if "gayatri" in low or "medical" in low or "distributors" in low:
            return None
        if "###" not in line and "HIMAL" not in line.upper():
            return None

        # Format: "ProductName ### Unit HIMAL nums..."
        # Extract all numbers from the line, last one is sales value
        tokens = line.split()
        nums_from_right = []
        name_tokens = []
        found_himal = False
        for t in reversed(tokens):
            if t.upper() == "HIMAL":
                found_himal = True
                continue
            if found_himal and not re.match(r"^[\d,.]+$", t):
                break
            if re.match(r"^[\d,.]+$", t):
                nums_from_right.append(t)
            elif not found_himal:
                nums_from_right.append(t)
            else:
                break

        if not found_himal:
            return None

        # Rebuild: everything before HIMAL (minus ### and unit) is product name
        himal_idx = None
        for i, t in enumerate(tokens):
            if t.upper() == "HIMAL":
                himal_idx = i
                break
        if himal_idx is None:
            return None

        name_parts = []
        for t in tokens[:himal_idx]:
            if t.startswith("###"):
                break
            name_parts.append(t)
        name = " ".join(name_parts).strip()
        if not name:
            return None

        # Numbers after HIMAL: Op OpVal Purc Scm PurcVal SR SRVal Sale Scm WSale OctSale SepSale SaVal
        after_himal = tokens[himal_idx + 1:]
        nums = []
        for t in after_himal:
            if re.match(r"^[\d,.]+$", t):
                nums.append(_sfb_num(t))
            else:
                nums.append(0.0)

        item = empty_line_item()
        item["product_name"] = name
        if len(nums) >= 1:
            item["opening_qty"] = nums[0]
        # Last number is sales value
        if len(nums) >= 2:
            item["sales_value"] = nums[-1]
        # Sale qty is typically nums[7] in the full format, but varies
        # Find it by counting: Op OpVal Purc Scm PurcVal SR SRVal Sale...
        if len(nums) >= 8:
            item["sales_qty"] = nums[7]  # "Sale" column

        return item


class UbaleParser(BaseAGMParser):
    """Ubale Agencies format — Closing Value + Sales Value columns."""

    name = "ubale"
    region = "Mumbai"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:30]:
            low = ln.lower()
            if "particulars" in low and ("s a l es" in low or "sales" in low):
                if "closing" in low or "value" in low:
                    return "ubale"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        low = line.lower().strip()
        if not low or "particulars" in low or "category" in low or "grand" in low:
            return None
        if "total" in low or "list of" in low or "product" in low.split()[0:1]:
            return None
        if "himalaya" in low and ("zeal" in low or "wellness" in low):
            return None
        if "stock and" in low or "company" in low:
            return None

        # Format: "Name Pkg Open Purch SRet Sales - Closing ClosingVal SalesVal"
        # Scan from right for numbers
        tokens = line.split()
        nums_rev = []
        for t in reversed(tokens):
            clean = t.replace(",", "").replace("-", "0")
            if re.match(r"^[\d.]+$", clean):
                nums_rev.append(t)
            else:
                break

        if len(nums_rev) < 4:
            return None

        nums = list(reversed(nums_rev))
        name_end = len(tokens) - len(nums)
        name_tokens = tokens[:name_end]

        # Skip if name looks like just a package continuation
        name = " ".join(name_tokens).strip()
        if not name or len(name) < 3:
            return None
        # Skip lines that are just package/batch info
        if re.match(r"^\d+\s*(GM|ML|S|TAB|CAP)?\s*$", name, re.IGNORECASE):
            return None

        item = empty_line_item()
        item["product_name"] = name

        # Last 2 numbers: closing_value, sales_value
        # Full pattern: Open Purch SRet Sales - Closing ClosingVal SalesVal
        if len(nums) >= 2:
            sv_str = nums[-1].replace(",", "").replace("-", "0")
            cv_str = nums[-2].replace(",", "").replace("-", "0")
            item["sales_value"] = _sfb_num(sv_str)
            item["closing_value"] = _sfb_num(cv_str)

        if len(nums) >= 5:
            item["opening_qty"] = _sfb_num(nums[0].replace("-", "0"))
        if len(nums) >= 4:
            sales_idx = -3 if len(nums) >= 7 else 3
            if 0 <= sales_idx < len(nums):
                item["sales_qty"] = _sfb_num(nums[sales_idx].replace("-", "0"))

        return item


class S5QtyParser(BaseAGMParser):
    """S5 Pharmaceuticals format — qty-only with footer values."""

    name = "s5"
    region = "Mumbai"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:10]:
            low = ln.lower()
            if "stock & sales analysis" in low:
                return "s5"
            if "total" in low and "stock" in low and "sales" in low and "closing" in low:
                if "item" in low or "description" in low:
                    return "s5"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        low = line.lower().strip()
        if not low or "item" in low or "description" in low or "stock &" in low:
            return None
        if "himalaya" in low or "quantity" in low or "value" in low:
            return None
        # "ProductName Pack TotalStock Sales ClosingStock"
        tokens = line.split()
        nums_rev = []
        for t in reversed(tokens):
            if re.match(r"^[\d,.]+$", t):
                nums_rev.append(t)
            else:
                break
        if len(nums_rev) < 3:
            return None
        nums = list(reversed(nums_rev))
        name_end = len(tokens) - len(nums)
        name = " ".join(tokens[:name_end]).strip()
        if not name or len(name) < 3:
            return None

        item = empty_line_item()
        item["product_name"] = name
        # 3 nums: TotalStock, Sales, Closing
        item["opening_qty"] = _sfb_num(nums[0])
        item["sales_qty"] = _sfb_num(nums[1])
        item["closing_qty"] = _sfb_num(nums[2])
        return item

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for ln in text_lines:
            low = ln.lower()
            if "value in rs" in low or "value in rs." in low:
                nums = [n for n in re.findall(r"[\d,.]+", ln) if any(c.isdigit() for c in n)]
                if len(nums) >= 2:
                    return _sfb_num(nums[1])  # 2nd number is Sales Value
        return None


class ShardaQtyParser(BaseAGMParser):
    """Sharda Pharmaceuticals format — qty-only with footer Sales Value."""

    name = "sharda"
    region = "Mumbai"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:5]:
            low = ln.lower()
            if "stock & sales from" in low:
                return "sharda"
        for ln in text_lines[:10]:
            low = ln.lower()
            if "lstsl" in low and "open" in low and "recd" in low and "sales" in low:
                return "sharda"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        low = line.lower().strip()
        if not low or "product" in low or "stock &" in low:
            return None
        if low.startswith("-") or "last month" in low or "receipt" in low:
            return None
        if "sales value" in low or "closing value" in low or "order value" in low:
            return None
        if "near expiry" in low or "scheme" in low:
            return None
        # "ProductName Pack LstSL Open Recd Sales Close Order Pend"
        tokens = line.split()
        nums_rev = []
        for t in reversed(tokens):
            clean = t.replace(",", "").replace("-", "0")
            if re.match(r"^[\d.]+$", clean):
                nums_rev.append(t)
            else:
                break
        if len(nums_rev) < 4:
            return None
        nums = list(reversed(nums_rev))
        name_end = len(tokens) - len(nums)
        name = " ".join(tokens[:name_end]).strip()
        if not name or len(name) < 3:
            return None

        item = empty_line_item()
        item["product_name"] = name
        # Columns: LstSL Open Recd Sales Close Order Pend
        def n(s):
            return _sfb_num(s.replace("-", "0"))
        if len(nums) >= 7:
            item["opening_qty"] = n(nums[1])
            item["receipts_qty"] = n(nums[2])
            item["sales_qty"] = n(nums[3])
            item["closing_qty"] = n(nums[4])
        elif len(nums) >= 5:
            item["opening_qty"] = n(nums[0])
            item["receipts_qty"] = n(nums[1])
            item["sales_qty"] = n(nums[2])
            item["closing_qty"] = n(nums[3])
        return item

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for ln in text_lines:
            m = re.search(r"sales\s+value\s+([\d,.]+)", ln, re.IGNORECASE)
            if m:
                return _sfb_num(m.group(1))
        return None
