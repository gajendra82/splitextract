"""AGM Vijay Dixit — UP East / Lucknow region.

Handles stockist PDF formats common in Vijay Dixit's territory:

- SplitColumn-style: 2-page MARG "STOCK & SALES STATEMENT" where page 1 has
  Opening Stock/Value + Receive Qty/Value, and page 2 has Issue Qty/Value +
  Closing Stock/Value.  Total row on page 2 gives the correct Issue Value = SV.
  Example: AGRAWAL MEDICAL STORE (SID 42329)

- MurliStock-style: Multi-page "STOCK STATEMENT" with columns
  SNo MaterialCode MaterialName MRP SecRate Opening Primary Closing (qty-only).
  Sales qty = Opening + Primary - Closing; SV = sales_qty * SecRate per item.
  Example: MURLI PHARMACEUTICALS (SID 967279)

- SSAIssueValue-style: MARG "STOCK & SALES ANALYSIS" with per-item columns
  Opening Qty + Value, Receipt Qty + Value, Issue Qty + Value, Closing Qty + Value.
  "Value in Rs." footer row has the correct totals.  Existing pipeline sometimes
  reads the wrong column (Total instead of Issue).
  Example: INDRA MEDICAL STORE (SID 42323), DEV MEDICOSE (SID 966951)

- MargSaleQty-style: MARG "STOCK & SALES ANALYSIS" with qty-only item lines and
  a "Value in Rs." footer.  Columns: Opening, Sale, Repl/Purchase, Total, Purchase,
  Repl/Sales, Closing, Rate.  The 6th number in footer = Sale Value.
  Example: RAMA MEDICAL STORE (SID 968213)
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from services.agm_parsers import BaseAGMParser, _sfb_num, empty_line_item


# ── SplitColumn parser ──────────────────────────────────────────────────────

_SPLIT_HEADER_RE = re.compile(
    r"(?i)stock\s*&?\s*sales\s+statement\s+\d{2}/\d{2}/\d{4}"
)
_SPLIT_COL_PAGE1_RE = re.compile(
    r"opening\s+opening\s+receive\s+receive|"
    r"stock\s+value\s+quantity\s+value",
    re.IGNORECASE,
)
_SPLIT_COL_PAGE2_RE = re.compile(
    r"issue\s+issue\s+closing\s+closing|"
    r"quantity\s+value\s+stock\s+value",
    re.IGNORECASE,
)


class SplitColumnParser(BaseAGMParser):
    """MARG 2-page split-column stock & sales statement."""

    name = "split_column"
    region = "UP East"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_header = False
        has_page2 = False
        for ln in text_lines[:20]:
            if _SPLIT_HEADER_RE.search(ln):
                has_header = True
        for ln in text_lines:
            if _SPLIT_COL_PAGE2_RE.search(ln):
                has_page2 = True
                break
        if has_header and has_page2:
            return "split_column"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        return None

    def parse_full_document(
        self, text_lines: List[str],
    ) -> Optional[Dict[str, Any]]:
        """Parse the 2-page split-column format by merging page halves.

        Page 1 lines: "ProductName Unit Num Num Num Num"
        Page 2 lines: "Num Num Num Num Date" (numbers only, no product names)
        """
        page1_items: List[Dict[str, Any]] = []
        page2_nums: List[List[float]] = []
        in_page2 = False
        page1_total: Optional[List[float]] = None
        page2_total: Optional[List[float]] = None

        num_tok_re = re.compile(r"^-?[\d,.]+$")
        skip_re = re.compile(
            r"stock\s*&?\s*sales|phone|e-?mail|gstin|d\.?l\.?no|"
            r"product\s+desc|opening|receive|issue|closing|"
            r"stock\s+value|quantity\s+value|UP\s+Govt|"
            r"website\s+order|expiry",
            re.IGNORECASE,
        )

        for ln in text_lines:
            stripped = ln.strip()
            if not stripped or stripped.startswith("---") or stripped.startswith("==="):
                continue

            if _SPLIT_COL_PAGE2_RE.search(stripped):
                in_page2 = True
                continue

            if skip_re.search(stripped):
                continue

            if not in_page2 and re.match(r"(?i)^\s*TOTAL\b", stripped):
                nums = [_sfb_num(t) for t in stripped.split() if num_tok_re.match(t)]
                page1_total = nums
                continue

            if not in_page2:
                tokens = stripped.split()
                nums_from_right = []
                for t in reversed(tokens):
                    if num_tok_re.match(t):
                        nums_from_right.insert(0, t)
                    else:
                        break
                if len(nums_from_right) < 2:
                    continue
                name_tokens = tokens[:len(tokens) - len(nums_from_right)]
                name = " ".join(name_tokens).strip()
                if not name:
                    continue
                if re.search(r"(?i)himalaya|mr\s+\w{3,}", name):
                    continue
                page1_items.append({
                    "name": name,
                    "nums": [_sfb_num(n) for n in nums_from_right],
                })
            else:
                tokens = stripped.split()
                nums = []
                for t in tokens:
                    if num_tok_re.match(t):
                        nums.append(_sfb_num(t))
                    elif re.match(r"\d{2}-\w{3}-\d{2}", t):
                        continue
                    elif t == "-":
                        continue
                if len(nums) >= 4:
                    page2_nums.append(nums[:4])
                elif len(nums) >= 2:
                    page2_nums.append(nums)

        if not page1_items:
            return None

        if page2_nums and page1_total and len(page2_nums) >= len(page1_items):
            page2_total = page2_nums.pop()

        merged = []
        for i, p1 in enumerate(page1_items):
            item = empty_line_item()
            item["product_name"] = p1["name"]
            p1n = p1["nums"]
            if len(p1n) >= 4:
                item["opening_qty"] = p1n[0]
                item["extra"]["opening_value"] = p1n[1]
                item["receipts_qty"] = p1n[2]
                item["extra"]["receipt_value"] = p1n[3]
            elif len(p1n) >= 2:
                item["opening_qty"] = p1n[0]
                item["extra"]["opening_value"] = p1n[1]

            if i < len(page2_nums):
                p2n = page2_nums[i]
                if len(p2n) >= 4:
                    item["sales_qty"] = p2n[0]
                    item["sales_value"] = p2n[1]
                    item["closing_qty"] = p2n[2]
                    item["closing_value"] = p2n[3]
                elif len(p2n) >= 2:
                    item["sales_qty"] = p2n[0]
                    item["sales_value"] = p2n[1]

            merged.append(item)

        total_sv = sum(it.get("sales_value", 0) for it in merged)
        if page2_total and len(page2_total) >= 2:
            footer_sv = page2_total[1]
            if footer_sv > total_sv:
                total_sv = footer_sv

        return {
            "line_items": merged,
            "totals": {
                "sales_value": total_sv,
                "sales_qty": sum(it.get("sales_qty", 0) for it in merged),
                "opening_qty": sum(it.get("opening_qty", 0) for it in merged),
                "closing_qty": sum(it.get("closing_qty", 0) for it in merged),
                "extra": {
                    "sparse_text_fallback": True,
                    "sparse_text_fallback_parser": "split_column",
                },
            },
        }


# ── MurliStock parser ───────────────────────────────────────────────────────

_MURLI_STOCK_RE = re.compile(
    r"^(\d+)\s+(\d{7})\s+(.+?)\s+(\d+)\s+([\d.]+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s*$"
)
_MURLI_STOCK_WRAPPED_RE = re.compile(
    r"^(\d+)\s+(\d{7})\s+(\d+)\s+([\d.]+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s*$"
)


class MurliStockParser(BaseAGMParser):
    """Multi-page STOCK STATEMENT with SNo/Code/Name/MRP/SecRate/Open/Primary/Close."""

    name = "murli_stock"
    region = "UP East"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        for ln in text_lines[:10]:
            if re.search(r"(?i)^STOCK\s+STATEMENT\s*$", ln.strip()):
                for ln2 in text_lines[:20]:
                    if "Customer Code" in ln2 or "Period:" in ln2:
                        return "murli_stock"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        m = _MURLI_STOCK_RE.match(line)
        if m:
            item = empty_line_item()
            item["product_code"] = m.group(2)
            item["product_name"] = m.group(3).strip()
            sec_rate = _sfb_num(m.group(5))
            opening = _sfb_num(m.group(6))
            primary = _sfb_num(m.group(7))
            closing = _sfb_num(m.group(8))
            sales_qty = max(0, opening + primary - closing)
            item["opening_qty"] = opening
            item["receipts_qty"] = primary
            item["sales_qty"] = sales_qty
            item["sales_value"] = round(sales_qty * sec_rate, 2)
            item["closing_qty"] = closing
            item["extra"]["mrp"] = _sfb_num(m.group(4))
            item["extra"]["sec_rate"] = sec_rate
            return item

        m2 = _MURLI_STOCK_WRAPPED_RE.match(line)
        if m2 and prev_unmatched:
            item = empty_line_item()
            item["product_code"] = m2.group(2)
            item["product_name"] = prev_unmatched
            sec_rate = _sfb_num(m2.group(4))
            opening = _sfb_num(m2.group(5))
            primary = _sfb_num(m2.group(6))
            closing = _sfb_num(m2.group(7))
            sales_qty = max(0, opening + primary - closing)
            item["opening_qty"] = opening
            item["receipts_qty"] = primary
            item["sales_qty"] = sales_qty
            item["sales_value"] = round(sales_qty * sec_rate, 2)
            item["closing_qty"] = closing
            item["extra"]["sec_rate"] = sec_rate
            return item

        return None


# ── SSA Issue-Value parser ──────────────────────────────────────────────────

_SSA_ISSUE_HEADER_RE = re.compile(
    r"(?i)stock\s*&?\s*sales\s+analysis"
)
_SSA_ISSUE_LINE_RE = re.compile(
    r"^(.+?)\s+(\S+)\s+"           # name + pack
    r"(\d+)\s+([\d.]+)\s+"         # opening qty + val
    r"(-|0|\d+)\s+([\d.]+|0\.00)\s+"  # receipt qty + val
    r"(\d+)\s+([\d.]+)\s+"         # issue qty + val
    r"(-?\d+)\s+([\d.-]+)"         # closing qty + val
)
_VALUE_IN_RS_RE = re.compile(r"(?i)value\s+in\s+rs")
_TOTAL_LINE_RE = re.compile(r"(?i)^\s*TOTAL\b")


class SSAIssueValueParser(BaseAGMParser):
    """SSA format with Opening/Receipt/Issue/Closing Qty+Value per item."""

    name = "ssa_issue_value"
    region = "UP East"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_ssa = False
        has_issue = False
        for ln in text_lines[:20]:
            if _SSA_ISSUE_HEADER_RE.search(ln):
                has_ssa = True
            low = ln.lower()
            if ("opening" in low or "receipt" in low) and "issue" in low and "closing" in low:
                has_issue = True
        if has_ssa and has_issue:
            return "ssa_issue_value"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        if _TOTAL_LINE_RE.match(line) or _VALUE_IN_RS_RE.search(line):
            return None
        if line.startswith("---") or line.startswith("==="):
            return None

        m = _SSA_ISSUE_LINE_RE.match(line)
        if m:
            item = empty_line_item()
            item["product_name"] = m.group(1).strip()
            item["packing"] = m.group(2)
            item["opening_qty"] = _sfb_num(m.group(3))
            item["extra"]["opening_value"] = _sfb_num(m.group(4))
            item["receipts_qty"] = _sfb_num(m.group(5))
            item["sales_qty"] = _sfb_num(m.group(7))
            item["sales_value"] = _sfb_num(m.group(8))
            item["closing_qty"] = _sfb_num(m.group(9))
            item["closing_value"] = _sfb_num(m.group(10))
            return item
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for i, ln in enumerate(text_lines):
            if _TOTAL_LINE_RE.match(ln):
                nums = re.findall(r"[\d,.]+", ln)
                if len(nums) >= 6:
                    return _sfb_num(nums[5])
            if _VALUE_IN_RS_RE.search(ln):
                nums = re.findall(r"[\d,.]+", ln)
                if len(nums) >= 6:
                    return _sfb_num(nums[5])
        return None


# ── MARG Sale-Qty-Only parser ──────────────────────────────────────────────

_MARG_QTY_HEADER_RE = re.compile(
    r"(?i)stock\s*&?\s*sales\s+analysis"
)
_MARG_QTY_LINE_RE = re.compile(
    r"^(.+?)\s+"         # product name
    r"(\d+)\s+"          # opening
    r"(\d+)\s+"          # sale / purchase
    r"(\d+)\s+"          # repl
    r"(\d+)\s+"          # others / total
    r"(\d+)\s+"          # purchase / total
    r"(\d+)\s+"          # repl
    r"(\d+)\s+"          # others
    r"(\d+)\s+"          # closing
    r"([\d.]+)\s*$"      # rate
)


class MargSaleQtyParser(BaseAGMParser):
    """MARG SSA with qty-only lines and 'Value in Rs.' footer."""

    name = "marg_sale_qty"
    region = "UP East"

    def detect_layout(self, text_lines: List[str]) -> Optional[str]:
        has_ssa = False
        has_footer = False
        has_rate_col = False
        for ln in text_lines[:20]:
            if _MARG_QTY_HEADER_RE.search(ln):
                has_ssa = True
            low = ln.lower()
            if "rate" in low and ("closing" in low or "stock" in low):
                has_rate_col = True
        for ln in text_lines:
            if _VALUE_IN_RS_RE.search(ln):
                has_footer = True
                break
        if has_ssa and has_footer and has_rate_col:
            return "marg_sale_qty"
        return None

    def parse_line(self, line: str, prev_unmatched: str = "") -> Optional[Dict[str, Any]]:
        if _TOTAL_LINE_RE.match(line) or _VALUE_IN_RS_RE.search(line):
            return None
        if line.startswith("---") or line.startswith("==="):
            return None
        m = _MARG_QTY_LINE_RE.match(line)
        if m:
            item = empty_line_item()
            item["product_name"] = m.group(1).strip()
            item["opening_qty"] = _sfb_num(m.group(2))
            item["sales_qty"] = _sfb_num(m.group(3))
            item["closing_qty"] = _sfb_num(m.group(9))
            item["extra"]["rate"] = _sfb_num(m.group(10))
            return item
        return None

    def extract_footer_sv(self, text_lines: List[str]) -> Optional[float]:
        for ln in text_lines:
            if _VALUE_IN_RS_RE.search(ln):
                nums = re.findall(r"[\d,.]+", ln)
                if len(nums) >= 6:
                    return _sfb_num(nums[5])
        return None
