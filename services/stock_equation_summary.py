"""Read-only stock-equation summary for the production response.

Does not change quantities. A line is checkable when opening, receipt, sales
and closing are all present. Blank (None) is not checkable. A printed 0 is.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

EQ_FRACTION = 0.05
EQ_UNITS = 2.0
MIN_CHECKABLE = 3
_SCHEME_ROW = re.compile(
    r"^(sample|samples|scheme|schemes|free goods|physician sample|promo scheme)\b",
    re.IGNORECASE,
)


def _num(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_scheme_row(name: str) -> bool:
    text = " ".join((name or "").split())
    if re.search(r"sugar\s*-?\s*free", text, re.IGNORECASE):
        return False
    return bool(_SCHEME_ROW.match(text))


def _first_number(item: Dict[str, Any], extra: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        if key in item and _num(item.get(key)) is not None:
            return _num(item.get(key))
        if key in extra and _num(extra.get(key)) is not None:
            return _num(extra.get(key))
    return None


def _optional_qty(item: Dict[str, Any], extra: Dict[str, Any], *keys: str) -> float:
    found = _first_number(item, extra, *keys)
    return 0.0 if found is None else found


def stock_equation_summary(line_items: Any) -> Dict[str, Any]:
    """Equation pass percent, checkable line count, and the not-checkable flag.

    Pass means |opening + receipt - sales - free - returns - breakage
    - purchase_return - other printed outflows - closing| is within
    max(2, 5% of |opening + receipt|). Purchase return and other outflows
    are optional: a missing column counts as 0 and stays checkable.
    Fewer than 3 checkable lines is not_checkable. The percent is still
    reported when any line is checkable.
    """
    items: List[Dict[str, Any]] = [
        item for item in (line_items or []) if isinstance(item, dict)
    ]
    checkable = 0
    passed = 0
    for item in items:
        name = str(item.get("product_name") or item.get("product") or "")
        if _is_scheme_row(name):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        opening = _first_number(item, extra, "opening_qty")
        receipt = _first_number(item, extra, "receipts_qty", "purchase_qty")
        sales = _first_number(item, extra, "sales_qty")
        closing = _first_number(item, extra, "closing_qty")
        if None in (opening, receipt, sales, closing):
            continue
        free = _optional_qty(item, extra, "free_qty", "free")
        returns = _optional_qty(
            item, extra, "sales_return_qty", "return_qty", "returns"
        )
        breakage = _optional_qty(
            item, extra, "breakage_qty", "expiry_qty", "damage_qty", "breakage"
        )
        purchase_return = _optional_qty(
            item, extra, "purchase_return_qty", "purchase_return"
        )
        others_out = _optional_qty(
            item, extra, "others_out_qty", "others_out", "other_outward_qty"
        )
        gap = abs(
            opening
            + receipt
            - sales
            - free
            - returns
            - breakage
            - purchase_return
            - others_out
            - closing
        )
        limit = max(EQ_UNITS, EQ_FRACTION * abs(opening + receipt))
        checkable += 1
        if gap <= limit:
            passed += 1
    percent = round(100.0 * passed / checkable, 1) if checkable else None
    return {
        "stock_equation_pass_pct": percent,
        "checkable_lines": checkable,
        "not_checkable": checkable < MIN_CHECKABLE,
    }


def attach_stock_equation_summary(result: Dict[str, Any]) -> Dict[str, Any]:
    """Add result['validation'] after extraction. Line items are not modified."""
    if not isinstance(result, dict):
        return result
    statements = result.get("statements") if result.get("multi_statement") else None
    if (
        isinstance(statements, list)
        and statements
        and not (result.get("line_items") or [])
    ):
        combined: List[Any] = []
        for statement in statements:
            if not isinstance(statement, dict):
                continue
            statement["validation"] = stock_equation_summary(
                statement.get("line_items") or []
            )
            combined.extend(statement.get("line_items") or [])
        result["validation"] = stock_equation_summary(combined)
        return result
    result["validation"] = stock_equation_summary(result.get("line_items") or [])
    return result
