"""AGM Kolkata — Sourav Mukherjee.

Handles stockist PDF formats common in the Kolkata region:
- Sitaram-style: merged columns with "ProductName<opbal>. Recpts Sale SaleVal Adjust ClBal ClBalVal"
  Example stockists: SITARAM AGENCY (SID 43262)
- Jay Agency-style: "ProductName OpQty OpAmt [InQty] MRP MRPValue OutQty MRPValue ClQty ClAmt"
  Multi-company summary with TOTAL/G TOTAL lines. Example: JAY AGENCY (SID 41881)
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from services.agm_parsers import BaseAGMParser, _sfb_num, empty_line_item

# Line ending in 6 numbers: Recpts Sale Sale(Val) Adjust Cl-Bal ClBal(Val)
_TRAILING_6_RE = re.compile(
    r"^(.+?)\s+(\d+)\s+(\d+)\s+([\d,.]+)\s+(\d+)\s+(\d+)\s+([\d,.]+)\s*$"
)

# Jay Agency: ProductName <numbers...> where trailing numbers are financial columns
# Format varies: some lines have InQty+MRP+MRPValue, others just OpQty OpAmt ... ClQty ClAmt
_JAY_LINE_RE = re.compile(
    r"^([A-Z][A-Z &/.\-()]+?)\s+(-?\d[\d,.]*)\s+(-?[\d,.]+)\s+(.+)$"
)


class KolkataParser(BaseAGMParser):
    """Sourav Mukherjee — AGM Kolkata."""

    name = "kolkata"
    region = "Kolkata"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:30]:
            low = ln.lower()
            # Exclude saras-style (handled by bangalore parser)
            if "totpurqty" in low or "totsalqty" in low or "sr amt" in low:
                return None
            if "recpts" in low or "adjust" in low or "sale(val)" in low:
                return "sitaram"
            if "product nam" in low and ("b a l" in low or "op-bal" in low or "op - bal" in low):
                return "sitaram"
        # Jay Agency: "SALES & STOCK STATEMENT COMPANY SUMMARY" + "OP QTY"
        for ln in text_lines[:30]:
            low = ln.lower()
            if "sales & stock statement" in low and "company summary" in low:
                return "jay_agency"
            if "op qty" in low and "op amt" in low and "out qty" in low:
                return "jay_agency"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        # Sitaram format
        m = _TRAILING_6_RE.match(line)
        if m:
            raw_name = m.group(1).strip()
            name = re.sub(r"\d+\S*$", "", raw_name).strip()
            op_m = re.search(r"(\d+)\S*$", raw_name)
            item = empty_line_item()
            item["product_name"] = name
            if op_m:
                item["opening_qty"] = _sfb_num(op_m.group(1))
            item["receipts_qty"] = _sfb_num(m.group(2))
            item["sales_qty"] = _sfb_num(m.group(3))
            item["sales_value"] = _sfb_num(m.group(4))
            item["closing_qty"] = _sfb_num(m.group(6))
            item["closing_value"] = _sfb_num(m.group(7))
            return item

        # Jay Agency format: "ProductName nums..."
        # Skip headers, totals, page breaks
        low = line.lower().strip()
        if not low or "total" in low or "continued" in low or "brought forward" in low:
            return None
        if "page" in low and "of" in low:
            return None
        if "report period" in low or "company" in low or "op qty" in low or "product" in low:
            return None
        if low.startswith("himalay") or low.startswith("himalaya"):
            return None

        # Extract trailing numbers from right
        tokens = line.split()
        nums_rev = []
        for t in reversed(tokens):
            clean = t.replace(",", "")
            if re.match(r"^-?[\d.]+$", clean):
                nums_rev.append(t)
            else:
                break
        if len(nums_rev) < 2:
            return None
        nums = list(reversed(nums_rev))
        name_end = len(tokens) - len(nums)
        name = " ".join(tokens[:name_end]).strip()
        if not name or len(name) < 3:
            return None
        if re.match(r"^\d+$", name):
            return None

        item = empty_line_item()
        item["product_name"] = name

        # Column mapping depends on number count:
        # 2 nums: OpQty ClAmt (no sales)
        # 4 nums: OpQty OpAmt ClQty ClAmt
        # 6 nums: OpQty OpAmt OutQty MRPValue ClQty ClAmt
        # 8 nums: OpQty OpAmt InQty MRP MRPValue OutQty MRPValue ClQty ClAmt
        # Last 2 always: ClQty ClAmt
        # OutQty MRPValue (sales) are -3 and -2 from end when present
        if len(nums) >= 4:
            item["opening_qty"] = _sfb_num(nums[0])
            item["closing_qty"] = _sfb_num(nums[-2])
            item["closing_value"] = _sfb_num(nums[-1])
        if len(nums) >= 6:
            item["sales_qty"] = _sfb_num(nums[-4])
            item["sales_value"] = _sfb_num(nums[-3])
        if len(nums) >= 8:
            item["receipts_qty"] = _sfb_num(nums[2])

        return item
