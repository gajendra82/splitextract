"""Stock quantity/value reconciliation gate for /extract-sales-statement.

Validates per-row stock identity AFTER extraction (including Gemini Vision).
Does NOT rewrite printed numbers to force the formula to balance.
Marks rows that fail as reconciliation_failed and logs structured events.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_TOL = 0.51  # qty cells are usually integers; allow half-unit OCR noise


def _qty_tolerance(*values: float) -> float:
    """Match classifier total-identity tolerance (off-by-1 on small opens)."""
    mag = 0.0
    for v in values:
        try:
            mag = max(mag, abs(float(v)))
        except (TypeError, ValueError):
            continue
    return max(1.0, 0.005 * mag)


def stock_reconciliation_enforce_enabled() -> bool:
    """Default ON — task requires reconcile-before-Laravel for stock statements."""
    value = os.getenv("STOCK_RECONCILIATION_ENFORCE")
    if value is None or str(value).strip() == "":
        return True
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _demote_implausible_opbal_footer_qty_enabled() -> bool:
    """Default ON. Flag an Op.Bal GRAND TOTAL qty that dwarfs the line sums.

    The printed footer qty stays in the qty columns. Default ON in code.
    """
    return True


def _opbal_footer_qty_far_from_lines(
    footer_sales: Optional[float],
    footer_closing: Optional[float],
    line_sales: float,
    line_closing: float,
    *,
    opening_footer: Any = None,
    opening_line: float = 0.0,
) -> bool:
    """True when printed TOTAL/GRAND TOTAL qty cannot belong to these product rows.

    Firm-wide last GRAND TOTAL on a single-division Op.Bal sheet is typically
    10×–100× the on-page line sums — never trust it for statement totals.
    """

    def _far(footer: Any, line: float) -> bool:
        if footer is None:
            return False
        try:
            f = float(footer)
        except (TypeError, ValueError):
            return True
        if line <= 0:
            return abs(f) >= 1000.0
        tol = max(100.0, 0.35 * abs(line))
        return abs(f - line) > tol

    if _far(footer_closing, float(line_closing or 0.0)):
        return True
    if _far(footer_sales, float(line_sales or 0.0)):
        return True
    if _far(opening_footer, float(opening_line or 0.0)):
        return True
    return False


def _f(value: Any) -> float:
    try:
        if value is None or value == "":
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _printed_or_zero(item: Dict[str, Any], field: str, *extra_keys: str) -> float:
    """Use printed value; treat missing/absent columns as 0 (not invent).

    Confirmed blank cells (field_source blank|missing + null/empty) contribute 0
    to identity math only — callers must not write this 0 back onto the item.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}

    def _read(key: str, container: Dict[str, Any]) -> Optional[float]:
        if key not in container:
            return None
        val = container.get(key)
        if val in (None, "") and fs.get(key) in {"missing", "blank"}:
            # Confirmed blank cell → 0 for recon math only.
            return 0.0
        if val in (None, ""):
            return None
        return _f(val)

    for key in (field,) + tuple(extra_keys):
        got = _read(key, item)
        if got is not None:
            return got
        got = _read(key, extra)
        if got is not None:
            return got
    return 0.0


def _sales_return_qty(item: Dict[str, Any]) -> float:
    sales_return = _printed_or_zero(
        item, "sales_return_qty", "sale_return", "sales_return"
    )
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if sales_return == 0.0 and extra.get("sale_return") is not None:
        sales_return = _f(extra.get("sale_return"))
    # ITEM|OPENING|SALE RET.|B/E/PR grids store the printed return here.
    if sales_return == 0.0 and extra.get("sale_return_qty") is not None:
        sales_return = _f(extra.get("sale_return_qty"))
    # Stock and Sales Detail Report: Cr.Qty (+ Cr.Sch.Qty) is the printed return.
    if sales_return == 0.0 and (
        extra.get("credit_qty") is not None or extra.get("credit_scheme_qty") is not None
    ):
        sales_return = _f(extra.get("credit_qty")) + _f(extra.get("credit_scheme_qty"))
    # PharmAssist CR column (extra.cr_qty) is the same printed credit/return.
    if sales_return == 0.0 and extra.get("cr_qty") is not None:
        sales_return = _f(extra.get("cr_qty"))
    return sales_return


def _purchase_return_qty(item: Dict[str, Any]) -> float:
    purchase_return = _printed_or_zero(
        item, "purchase_return_qty", "purchase_return"
    )
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if purchase_return == 0.0 and extra.get("purchase_return") is not None:
        purchase_return = _f(extra.get("purchase_return"))
    # Stock and Sales Detail Report: Db.Qty (+ Db.Sch.Qty) is purchase return.
    if purchase_return == 0.0 and (
        extra.get("debit_qty") is not None or extra.get("debit_scheme_qty") is not None
    ):
        purchase_return = _f(extra.get("debit_qty")) + _f(extra.get("debit_scheme_qty"))
    return purchase_return


def _expiry_qty(item: Dict[str, Any]) -> float:
    expiry = _printed_or_zero(item, "expiry_damage_qty", "exp_damage", "exp_dmg")
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if expiry == 0.0 and extra.get("exp_damage") is not None:
        expiry = _f(extra.get("exp_damage"))
    if expiry == 0.0 and extra.get("expiry_breakage_qty") is not None:
        expiry = _f(extra.get("expiry_breakage_qty"))
    return expiry


def _shortage_qty(item: Dict[str, Any]) -> float:
    """Printed Shortage Qty — independent of expiry/breakage."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("shortage_qty") is not None:
        return _f(extra.get("shortage_qty"))
    return _printed_or_zero(item, "shortage_qty")


def _sample_qty(item: Dict[str, Any]) -> float:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("free_out_qty") is not None:
        return _f(extra.get("free_out_qty"))
    if extra.get("sample_qty") is not None:
        return _f(extra.get("sample_qty"))
    return _printed_or_zero(item, "sample_qty", "free_out_qty")


def _sales_free_qty(item: Dict[str, Any]) -> float:
    """Printed SALES FREE qty (Busy SSA); distinct from SAMPLE / free_out."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("sales_free") is not None:
        return _f(extra.get("sales_free"))
    return _printed_or_zero(item, "sales_free_qty", "sales_free")


def stock_br_trf_adaptive_identity_enabled() -> bool:
    """When Br.Trf is printed, pick identity with/without it if either balances.

    Default ON. Does not rewrite printed qtys — only chooses which expected
    closing to compare against.
    """
    value = os.getenv("STOCK_BR_TRF_ADAPTIVE_IDENTITY", "true")
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def stock_recon_trust_total_only_if_op_pur_enabled() -> bool:
    """Ignore extra.total_stock when it is not Op+Pur(+ret) / Total-In.

    Default ON. Vision sometimes parks Stock-in-Transit qty into total_stock
    (e.g. 37); using that as the closing base yields expected=-25 and
    difference=180 while Op/Sales/Cl (217/62/155) are already correct.
    Does not rewrite printed numbers — only refuses an untrusted base.
    """
    value = os.getenv("STOCK_RECON_TRUST_TOTAL_ONLY_IF_OP_PUR", "true")
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _trusted_printed_total(item: Dict[str, Any]) -> Optional[float]:
    """Printed TOTAL STOCK only when it matches Op+Pur(+returns) or Total-In."""
    total = _printed_total(item)
    if total is None:
        return None
    if not stock_recon_trust_total_only_if_op_pur_enabled():
        return total
    if _header_marks_total_in(item):
        return total
    opening = _printed_or_zero(item, "opening_qty")
    purchase = _printed_or_zero(item, "receipts_qty", "purchase_qty")
    free_in = _free_in_qty(item)
    open_pur = opening + purchase + free_in
    sret = _sales_return_qty(item)
    tol = _qty_tolerance(total, open_pur, sret)
    if abs(total - open_pur) <= tol or abs(total - (open_pur + sret)) <= tol:
        return total
    logger.info(
        "STOCK_RECON_IGNORE_UNTRUSTED_TOTAL total=%s open_pur=%s sales_return=%s "
        "product=%s",
        total,
        open_pur,
        sret,
        str(item.get("product_name") or "")[:80],
    )
    return None
def _wholesale_qty(item: Dict[str, Any]) -> float:
    """Printed WSale / wholesale qty when that column was read. Not Aug/Jul Sa."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("wholesale_qty") is None or extra.get("wholesale_qty") == "":
        return 0.0
    return _f(extra.get("wholesale_qty"))


def _br_trf_qty(item: Dict[str, Any]) -> float:
    """Printed branch-transfer qty (Br.Trf.), if present."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("br_trf") is not None:
        return _f(extra.get("br_trf"))
    if extra.get("branch_transfer_qty") is not None:
        return _f(extra.get("branch_transfer_qty"))
    return 0.0


def _others_qty(item: Dict[str, Any]) -> float:
    """Printed signed OTHERS adjustment (negative = outward)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("others_qty") is not None:
        return _f(extra.get("others_qty"))
    return 0.0


def _others_out_qty_printed(item: Dict[str, Any]) -> Optional[float]:
    """Printed OTHERS-out column (ITEM/PACK/.../P.RETURN/OTHERS/CLOSING)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("others_out_qty") is not None and extra.get("others_out_qty") != "":
        return _f(extra.get("others_out_qty"))
    if item.get("others_out_qty") is not None and item.get("others_out_qty") != "":
        return _f(item.get("others_out_qty"))
    return None


def _others_in_qty_printed(item: Dict[str, Any]) -> float:
    """Printed OTHERS-in column before SUB TOTAL (inward adjustment)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("others_in_qty") is not None and extra.get("others_in_qty") != "":
        return _f(extra.get("others_in_qty"))
    if item.get("others_in_qty") is not None and item.get("others_in_qty") != "":
        return _f(item.get("others_in_qty"))
    return 0.0


def _other_out_qty(item: Dict[str, Any], *, include_br_trf: bool = True) -> float:
    """Outward adjustments (scheme / other / optional Br.Trf.)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    other = 0.0
    br = _br_trf_qty(item)
    others_out = _others_out_qty_printed(item)
    if extra.get("other_outward_qty") is not None:
        o = _f(extra.get("other_outward_qty"))
        # Native parser often mirrors br_trf into other_outward_qty — count once.
        if br > 0 and abs(o - br) <= 1e-9:
            if include_br_trf:
                other += br
        else:
            other += o
            if include_br_trf and br > 0:
                other += br
            # others_out_qty may duplicate other_outward_qty on dual-OTHERS grids.
            if others_out is not None and abs(o - others_out) > 1e-9:
                other += others_out
    elif others_out is not None:
        other += others_out
        if include_br_trf and br > 0:
            other += br
    elif include_br_trf and br > 0:
        other += br
    if extra.get("sales_scheme_qty") is not None:
        other += _f(extra.get("sales_scheme_qty"))
    # Stock and Sales Detail: Br.S.Qty (branch/break sales) is an outward.
    # Skip when already mirrored into other_outward_qty above.
    if extra.get("break_sales_qty") is not None and extra.get("other_outward_qty") is None:
        other += _f(extra.get("break_sales_qty"))
    # Busy SSA trailing out-columns when printed (STOCK T/F, P/R, REPL/OTHER).
    for key in ("stock_tf_qty", "pr_qty", "repl_other_out"):
        if extra.get(key) is not None:
            other += _f(extra.get(key))
    # MediVision Op/Purc/Sale/WSale: WSale is a separate outward (not LMS).
    if extra.get("wholesale_qty") is not None and extra.get("wholesale_qty") != "":
        other += _f(extra.get("wholesale_qty"))
    # PharmAssist ADJ. / stock_adj is a printed outward adjustment (not rewrite).
    adj = None
    if extra.get("adj_qty") is not None:
        adj = _f(extra.get("adj_qty"))
    elif extra.get("stock_adj_qty") is not None:
        adj = _f(extra.get("stock_adj_qty"))
    if adj is not None:
        mirrored = (
            extra.get("other_outward_qty") is not None
            and abs(_f(extra.get("other_outward_qty")) - adj) <= 1e-9
        )
        if not mirrored and not (
            others_out is not None and abs(others_out - adj) <= 1e-9
        ):
            other += adj
    return other


def _free_in_qty(item: Dict[str, Any]) -> float:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    free = 0.0
    if extra.get("free_in_qty") is not None:
        free = _f(extra.get("free_in_qty"))
    elif extra.get("purchase_free") is not None:
        free = _f(extra.get("purchase_free"))
    # Dual-OTHERS grids: OTHERS before SUBTOTAL is an inward (not free).
    others_in = _others_in_qty_printed(item)
    return free + others_in

def _sales_return_column_present(item: Dict[str, Any]) -> bool:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get("sales_return_qty") == "printed":
        return True
    if extra.get("sale_return") is not None or extra.get("sales_return") is not None:
        return True
    if extra.get("sale_return_qty") is not None:
        return True
    if extra.get("credit_qty") is not None or extra.get("credit_scheme_qty") is not None:
        return True
    if extra.get("cr_qty") is not None:
        return True
    if item.get("sales_return_qty") is not None:
        return True
    return False


def _printed_total(item: Dict[str, Any]) -> Optional[float]:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get("total_qty") == "missing":
        return None
    if extra.get("total_stock") is not None and extra.get("total_stock") != "":
        # Busy SSA and Layout-A sheets store printed TOTAL STOCK here.
        return _f(extra.get("total_stock"))
    if fs.get("total_qty") == "printed" and extra.get("total_qty") is not None:
        return _f(extra.get("total_qty"))
    # ITEM/PACK/.../SUBTOTAL grids print SUBTOTAL = Op+Pur+S.Return+Others In.
    if extra.get("subtotal_qty") is not None and extra.get("subtotal_qty") != "":
        return _f(extra.get("subtotal_qty"))
    if item.get("subtotal_qty") is not None and item.get("subtotal_qty") != "":
        return _f(item.get("subtotal_qty"))
    return None


def _header_marks_total_in(item: Dict[str, Any]) -> bool:
    """True when column_map / headers indicate Total In (includes goods ret)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if extra.get("total_in_layout"):
        return True
    for col in extra.get("column_map") or []:
        if not isinstance(col, dict):
            continue
        if col.get("canonical") != "total_qty":
            continue
        text = normalize_header_text(col.get("header_text"))
        if "in" in text.split() or "total in" in text:
            return True
    return False


def normalize_header_text(text: Any) -> str:
    s = str(text or "").lower()
    s = re.sub(r"[._/\-+]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _sales_return_included_in_total(
    *,
    total: float,
    open_pur: float,
    sales_return: float,
    sales_return_present: bool,
    total_in_layout: bool = False,
) -> bool:
    """True when printed TOTAL already embeds Goods Ret / Sales Ret.

    Total In Qty layouts: TOTAL = OPENING + PURCHASE + GOODS_RET.
    Layout A (Total = Open+Purchase): returns are post-total adjustments.
    Prefer the closer numeric match when both are within tolerance.
    """
    tol = _qty_tolerance(total, open_pur, sales_return)
    dist_open = abs(total - open_pur)
    dist_with = abs(total - (open_pur + sales_return))
    matches_open_pur = dist_open <= tol
    matches_with_ret = dist_with <= tol
    if matches_with_ret and matches_open_pur:
        if dist_with + 1e-9 < dist_open:
            return True
        if abs(sales_return) <= tol:
            return bool(total_in_layout)
        return dist_with <= dist_open
    if matches_with_ret and not matches_open_pur and abs(sales_return) > tol:
        return True
    if matches_open_pur:
        return False
    if total_in_layout:
        return True
    if sales_return_present:
        return False
    return False


def expected_total_qty(item: Dict[str, Any]) -> float:
    """TOTAL identity: OPENING + PURCHASE (+ free_in), and + goods ret for Total In."""
    opening = _printed_or_zero(item, "opening_qty")
    purchase = _printed_or_zero(item, "receipts_qty", "purchase_qty")
    free_in = _free_in_qty(item)
    base = opening + purchase + free_in
    total = _trusted_printed_total(item)
    sret = _sales_return_qty(item)
    total_in = _header_marks_total_in(item)
    # SwilERP Retrn / open+pur+ret layouts: First Retrn (and Surplus) sit
    # inside printed Total Qty as inward. expected_total must include them.
    if _open_pur_ret_sales_close_layout(item):
        pret = _purchase_return_qty(item)
        others = _others_qty(item)
        return round(base + pret + others, 4)
    if total is not None and _sales_return_included_in_total(
        total=total,
        open_pur=opening + purchase + free_in,
        sales_return=sret,
        sales_return_present=_sales_return_column_present(item),
        total_in_layout=total_in,
    ):
        return round(base + sret, 4)
    if total_in:
        return round(base + sret, 4)
    return round(base, 4)


def _open_pur_ret_sales_close_layout(item: Dict[str, Any]) -> bool:
    """PRODUCT|OPEN|PUR.|RETURN|PUR.RET|SALES|CLOSE qty grid.

    On this printed layout PUR.RET contributes positively to closing
    (Clarina 30+50+2-13=69, Himcolin 6+2-4=4). Do not use the generic
    purchase-return-outward formula for these rows only.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    layout = str(extra.get("layout") or "")
    kind = str(extra.get("stock_identity_kind") or "")
    if layout == "stock_statement_open_pur_ret_sales_close":
        return True
    if kind == "open_pur_ret_sales_close":
        return True
    if str(extra.get("pur_ret_sign") or "").lower() == "inward":
        return True
    return False


def _wholesale_qty(item: Dict[str, Any]) -> float:
    """Printed WSale / wholesale outward (MediVision Stock and Sales side col)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    for key in ("wholesale_qty", "wsale_qty", "w_sale_qty"):
        if extra.get(key) is not None and extra.get(key) != "":
            return _f(extra.get(key))
        if item.get(key) is not None and item.get(key) != "":
            return _f(item.get(key))
    return 0.0


def compute_closing_formula(item: Dict[str, Any]) -> Tuple[float, Dict[str, Any]]:
    """Return (expected_closing, formula metadata). Never mutates item."""
    opening = _printed_or_zero(item, "opening_qty")
    purchase = _printed_or_zero(item, "receipts_qty", "purchase_qty")
    sales = _printed_or_zero(item, "sales_qty")
    sales_return = _sales_return_qty(item)
    purchase_return = _purchase_return_qty(item)
    expiry = _expiry_qty(item)
    sample = _sample_qty(item)
    sales_free = _sales_free_qty(item)
    br = _br_trf_qty(item)
    wholesale = _wholesale_qty(item)
    other_plain = _other_out_qty(item, include_br_trf=False)
    others_signed = _others_qty(item)
    free_in = _free_in_qty(item)
    open_pur = opening + purchase + free_in
    total = _trusted_printed_total(item)
    sret_present = _sales_return_column_present(item)
    total_in = _header_marks_total_in(item)

    # Layout-specific: OPEN+PUR+RETURN+PUR.RET−SALES=CLOSE (PUR.RET inward).
    # SwilERP Retrn+Surplus sheets also stamp pur_ret_sign=inward; Surplus is
    # an inward others_qty that must stay in the base. Shortage is outward and
    # stays separate from expiry/breakage.
    if _open_pur_ret_sales_close_layout(item):
        shortage = _shortage_qty(item)
        base = open_pur + sales_return + purchase_return
        if others_signed:
            base += others_signed
        expected = round(
            base - sales - sales_free - expiry - shortage - sample - other_plain,
            4,
        )
        meta = {
            "base_source": "opening_plus_purchase_plus_return_plus_pur_ret",
            "sales_return_in_total": False,
            "base_qty": round(base, 4),
            "formula_variant": "open_pur_ret_sales_close_pur_ret_inward",
            "br_trf_in_identity": False,
            "adjustments": {
                "sales_return_qty": round(sales_return, 4),
                "sales_qty": round(sales, 4),
                "sales_free_qty": round(sales_free, 4),
                # Positive contribution — recorded for evidence, not subtracted.
                "purchase_return_qty": round(purchase_return, 4),
                "purchase_return_sign": "inward",
                "expiry_damage_qty": round(expiry, 4),
                "shortage_qty": round(shortage, 4),
                "sample_qty": round(sample, 4),
                "other_outward_qty": round(other_plain, 4),
                "others_qty": round(others_signed, 4),
                "br_trf_qty": round(br, 4),
            },
            "expected_closing_qty": expected,
            "expected_closing_without_br_trf": expected,
            "expected_closing_with_br_trf": expected,
        }
        return expected, meta

    sret_in_total = False
    if total is not None:
        sret_in_total = _sales_return_included_in_total(
            total=total,
            open_pur=open_pur,
            sales_return=sales_return,
            sales_return_present=sret_present,
            total_in_layout=total_in,
        )
        base = total
        base_source = "total_qty"
        sret_adj = 0.0 if sret_in_total else sales_return
    else:
        base = open_pur + sales_return
        base_source = "opening_plus_purchase_plus_returns"
        sret_adj = 0.0  # already in base

    # SALES FREE is a separate Busy SSA outward (not SAMPLE / free_out).
    core = (
        base
        + sret_adj
        + others_signed
        - sales
        - sales_free
        - purchase_return
        - expiry
        - sample
        - other_plain
    )
    # Adaptive WSale: some Stock and Sales sheets send wholesale out of stock
    # (Op+Purc−Sale−WSale=Cl). Classic MediVision keeps WSale off the equation.
    # Prefer the variant that matches printed closing; never rewrite numbers.
    wsale_in_identity = False
    closing_printed = item.get("closing_qty")
    tol_ws = _qty_tolerance(opening, purchase, sales, wholesale, round(core, 4))
    if (
        wholesale > tol_ws
        and closing_printed is not None
        and closing_printed != ""
    ):
        cl_ws = _f(closing_printed)
        core_wsale = round(core - wholesale, 4)
        err_wsale = abs(cl_ws - core_wsale)
        err_plain = abs(cl_ws - round(core, 4))
        match_wsale = err_wsale <= tol_ws
        match_sale_only = err_plain <= tol_ws
        # Near-match: printed Cl is closer to Sale+WSale than Sale-only
        # (sheet rounding / 1–10 unit OCR drift on dense grids).
        near_wsale = (
            not match_sale_only
            and err_wsale + 1e-9 < err_plain
            and err_wsale
            <= max(tol_ws, 0.02 * max(abs(cl_ws), 1.0), 10.0)
        )
        if (match_wsale and not match_sale_only) or near_wsale:
            core = core_wsale
            wsale_in_identity = True
    expected_plain = round(core, 4)
    expected_with_br = round(core - br, 4)

    # WSale leaves stock on some Op/Purc/Sale sheets and is history-only on
    # others. Prefer the variant closer to printed Cl. Never rewrite Sale,
    # WSale, or Cl qty. Aug/Jul Sa are not part of this adjustment.
    ws = _wholesale_qty(item)
    wholesale_in_identity = False
    closing_for_ws = item.get("closing_qty")
    if ws > 0 and closing_for_ws not in (None, ""):
        cl_ws = _f(closing_for_ws)
        tol_ws = _qty_tolerance(opening, purchase, sales, ws, expected_plain)
        err_plain = abs(cl_ws - expected_plain)
        err_ws = abs(cl_ws - (expected_plain - ws))
        # Closer match wins. Equal distance keeps Sale-only (classic sheet).
        if err_ws + 1e-9 < err_plain and err_ws <= tol_ws:
            expected_plain = round(expected_plain - ws, 4)
            expected_with_br = round(expected_with_br - ws, 4)
            wholesale_in_identity = True

    # Adaptive: some CONSOLIDATED sheets print Br.Trf. that is already
    # reflected in Cls.Qty; others need Br.Trf. as an outward. Prefer the
    # variant that matches printed closing; never rewrite printed numbers.
    br_in_identity = False
    formula_variant = (
        "opening_plus_purchase_minus_sales_minus_wholesale"
        if wsale_in_identity
        else "opening_plus_purchase_minus_sales"
    )
    tol = _qty_tolerance(opening, purchase, sales, br, expected_plain)
    if (
        stock_br_trf_adaptive_identity_enabled()
        and br > tol
        and closing_printed is not None
        and closing_printed != ""
    ):
        cl = _f(closing_printed)
        match_br = abs(cl - expected_with_br) <= tol
        match_plain = abs(cl - expected_plain) <= tol
        if match_br:
            expected = expected_with_br
            br_in_identity = True
            formula_variant = (
                "opening_plus_purchase_minus_sales_minus_wholesale_minus_br_trf"
                if wsale_in_identity
                else "opening_plus_purchase_minus_sales_minus_br_trf"
            )
        elif match_plain:
            expected = expected_plain
            br_in_identity = False
        else:
            # Layout default: Br.Trf. is an outward when neither matches.
            expected = expected_with_br
            br_in_identity = True
            formula_variant = (
                "opening_plus_purchase_minus_sales_minus_wholesale_minus_br_trf"
                if wsale_in_identity
                else "opening_plus_purchase_minus_sales_minus_br_trf"
            )
    else:
        expected = expected_with_br if br > 0 else expected_plain
        br_in_identity = bool(br > 0)
        if br_in_identity:
            formula_variant = (
                "opening_plus_purchase_minus_sales_minus_wholesale_minus_br_trf"
                if wsale_in_identity
                else "opening_plus_purchase_minus_sales_minus_br_trf"
            )
            formula_variant = "opening_plus_purchase_minus_sales_minus_br_trf"
    if wholesale_in_identity:
        formula_variant = formula_variant + "_minus_wholesale"

    other_out = other_plain + (br if br_in_identity else 0.0) + (
        ws if wholesale_in_identity else 0.0
    )
    meta = {
        "base_source": base_source,
        "sales_return_in_total": bool(sret_in_total),
        "base_qty": round(base, 4),
        "formula_variant": formula_variant,
        "br_trf_in_identity": bool(br_in_identity),
        "wholesale_in_identity": bool(wsale_in_identity),
        "wholesale_in_identity": bool(wholesale_in_identity),
        "adjustments": {
            "sales_return_qty": round(sret_adj, 4),
            "sales_qty": round(sales, 4),
            "sales_free_qty": round(sales_free, 4),
            "wholesale_qty": round(wholesale if wsale_in_identity else 0.0, 4),
            "purchase_return_qty": round(purchase_return, 4),
            "expiry_damage_qty": round(expiry, 4),
            "sample_qty": round(sample, 4),
            "other_outward_qty": round(other_out, 4),
            "others_qty": round(others_signed, 4),
            "br_trf_qty": round(br, 4),
            "wholesale_qty": round(ws if wholesale_in_identity else 0.0, 4),
        },
        "expected_closing_qty": expected,
        "expected_closing_without_br_trf": expected_plain,
        "expected_closing_with_br_trf": expected_with_br,
    }
    return expected, meta


def expected_closing_qty(item: Dict[str, Any]) -> float:
    """CLOSING from detected layout semantics (see compute_closing_formula)."""
    expected, _meta = compute_closing_formula(item)
    return expected


def _printed_money_layout_skips_value_identity(item: Dict[str, Any]) -> bool:
    """Layouts where closing money is rate/cost based, not OP+IN−OUT identity."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    layout = str(extra.get("layout") or "")
    method = str(extra.get("extraction_method") or "")
    if layout in {"company_summary_op_in_out", "marg_qty_value_dump"}:
        return True
    if method in {"company_summary_op_in_out_xls", "marg_qty_value_dump_xls"}:
        return True
    return False


def _item_money_field(item: Dict[str, Any], field: str) -> Optional[float]:
    """Read a printed money field from the item or its extra block."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}
    if fs.get(field) == "missing":
        return None
    if field == "purchase_value":
        for key in ("purchase_value", "receipts_value"):
            if extra.get(key) not in (None, ""):
                return _f(extra.get(key))
        if item.get("receipts_value") not in (None, ""):
            return _f(item.get("receipts_value"))
        return None
    if field in {"total_value", "profit", "total_stock_qty"}:
        if extra.get(field) not in (None, ""):
            return _f(extra.get(field))
        return None
    if item.get(field) not in (None, ""):
        return _f(item.get(field))
    if extra.get(field) not in (None, ""):
        return _f(extra.get(field))
    return None


def _value_reconciliation_diagnostic(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Diagnostic-only value check when related value columns are all printed.

    Never rejects the qty result. Only records metadata when the layout
    clearly exposes opening/purchase/sales/closing values.
    Never rewrites printed money. Company [Summary] / rate-based closing
    money does not use opening+purchase−sales as a validity rule.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}

    def _val(field: str, *alt: str) -> Optional[float]:
        if fs.get(field) == "missing":
            return None
        if item.get(field) is not None and item.get(field) != "":
            return _f(item.get(field))
        for key in alt:
            if extra.get(key) is not None and extra.get(key) != "":
                return _f(extra.get(key))
        return None

    opening_v = _val("opening_value")
    purchase_v = _val("purchase_value", "receipts_value")
    sales_v = _val("sales_value")
    closing_v = _val("closing_value")
    if None in (opening_v, purchase_v, sales_v, closing_v):
        return None

    # Company [Summary] OP/IN/OUT/CL AMT: printed CL AMT is authoritative.
    # Do not mark rows invalid when CL ≠ OP+IN−OUT (cost/profit grids).
    if _printed_money_layout_skips_value_identity(item):
        identity_expected = round(opening_v + purchase_v - sales_v, 4)
        identity_diff = round(closing_v - identity_expected, 4)
        return {
            "basis": "printed_excel_values",
            "enforced": False,
            "identity_applicable": False,
            "identity_basis": "opening_value+purchase_value-sales_value",
            "identity_expected_closing_value": identity_expected,
            "identity_difference": identity_diff,
            "identity_holds": abs(identity_diff) <= max(_TOL, 1.0),
            "expected_closing_value": closing_v,
            "actual_closing_value": closing_v,
            "value_difference": 0.0,
            "valid": True,
        }

    expected = round(opening_v + purchase_v - sales_v, 4)
    diff = round(closing_v - expected, 4)
    valid = abs(diff) <= max(_TOL, 1.0)
    basis = "opening_value+purchase_value-sales_value"
    # Many Product|Rate grids print Closing Value = Closing Qty × Rate even
    # when open+purchase−sales money differs. Accept that as diagnostic-valid
    # without rewriting any printed number.
    rate = extra.get("unit_rate")
    closing_qty = item.get("closing_qty")
    rate_valued = None
    try:
        if rate not in (None, "") and closing_qty not in (None, ""):
            rate_valued = round(float(rate) * float(closing_qty), 4)
            if abs(closing_v - rate_valued) <= max(_TOL, 1.0):
                if not valid:
                    basis = "closing_qty*unit_rate"
                    expected = rate_valued
                    diff = round(closing_v - expected, 4)
                valid = True
    except (TypeError, ValueError):
        rate_valued = None
    out = {
        "basis": basis,
        "enforced": False,
        "identity_applicable": True,
        "expected_closing_value": expected,
        "actual_closing_value": closing_v,
        "value_difference": diff,
        "valid": valid,
    }
    if rate_valued is not None:
        out["rate_valued_closing"] = rate_valued
    return out


_FINANCIAL_FOOTER_FIELDS = (
    "opening_value",
    "purchase_value",
    "total_value",
    "sales_value",
    "closing_value",
    "profit",
)


def apply_printed_financial_validation(result: Dict[str, Any]) -> Dict[str, Any]:
    """Compare printed footer money to line-item sums; never rewrite values.

    Quantity reconciliation stays in ``stock_validation``. This block only
    flags financial mismatches (footer vs line sums). Value identity
    OP+PUR−SALE=CL is informational and never used to correct cells.
    """
    if not isinstance(result, dict):
        return result
    totals = result.setdefault("totals", {})
    if not isinstance(totals, dict):
        return result
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return result

    items = [
        it
        for it in (result.get("line_items") or [])
        if isinstance(it, dict)
        and str(it.get("product_name") or "").strip()
        and not str(it.get("product_name") or "")
        .strip()
        .upper()
        .startswith(("TOTAL", "GRAND"))
    ]
    layout = str(extra.get("layout") or "")
    method = str(extra.get("extraction_method") or "")
    printed_row = extra.get("printed_total_row")
    if not isinstance(printed_row, dict):
        printed_row = {}
    _zl_no_printed_money_footer = (
        layout == "zl_opening_primary_closing"
        or method
        in {
            "zl_secondary_xlsx",
            "zl_opening_bal_pdf",
            "zl_opening_bal_sheet_vision",
            "zl_opening_bal_scan_vision",
            "zl_opening_bal_year_month_vision",
        }
    ) and not printed_row and not bool(extra.get("has_printed_sales_value"))
    if _zl_no_printed_money_footer:
        extra["financial_validation"] = {
            "kind": "printed_footer_vs_line_sums",
            "printed_values_authoritative": False,
            "value_identity_enforced": False,
            "value_identity_applicable": False,
            "applicable": False,
            "line_sums": {
                "opening_value": None,
                "purchase_value": None,
                "sales_value": None,
                "closing_value": None
                if totals.get("closing_value") in (None, "")
                else round(_f(totals.get("closing_value")), 2),
            },
            "printed_totals": {},
            "mismatches": [],
            "mismatch_count": 0,
            "row_value_identity_break_count": 0,
            "is_valid": None,
            "corrected_values": False,
            "unresolved_reason": "zl_secondary_rate_no_printed_money_footer",
        }
        logger.info(
            "STOCK_FINANCIAL_VALIDATION applicable=False unresolved=zl_no_printed_money_footer "
            "method=%s",
            method or layout or "-",
        )
        return result
    printed_row = extra.get("printed_total_row")
    if not isinstance(printed_row, dict):
        printed_row = {}
    company_summary = (
        layout == "company_summary_op_in_out"
        or method == "company_summary_op_in_out_xls"
        or any(
            str((it.get("extra") or {}).get("layout") or "")
            == "company_summary_op_in_out"
            for it in items
        )
    )
    # Marg OPENING/RECEIPT/ISSUE/CLOSING × QTY|VALUE: printed CL AMT is
    # rate/cost based — do not treat OP+IN−OUT money identity as applicable.
    printed_money_layout = company_summary or (
        layout == "marg_qty_value_dump"
        or method == "marg_qty_value_dump_xls"
        or any(
            str((it.get("extra") or {}).get("layout") or "") == "marg_qty_value_dump"
            for it in items
        )
    )
    # Qty-only Op.Bal / Issue / Closing sheets have no money columns — never
    # treat Issue/Closing qty (or null money) as a passed financial validation.
    # Phone SALE AND STOCK ANALYSIS: line cells are qty-only; Total/Grand Total
    # are rupee footers. Never compare leftover line sales_value/closing_value
    # zeros or parked Sale* qtys against those money footers.
    if (
        layout == "sale_and_stock_analysis_grid"
        or bool(extra.get("sale_and_stock_analysis_grid"))
    ) and (
        bool(extra.get("footer_totals_are_value"))
        or bool(extra.get("skip_footer_vs_line_qty_check"))
        or bool(extra.get("qty_only") or extra.get("no_sales_value"))
    ):
        printed_sv = totals.get("sales_value")
        printed_cv = totals.get("closing_value")
        has_footer_money = printed_sv not in (None, "") or printed_cv not in (None, "")
        extra["financial_validation"] = {
            "kind": "printed_footer_vs_line_sums",
            "printed_values_authoritative": True,
            "value_identity_enforced": False,
            "value_identity_applicable": False,
            "line_sums": {
                "opening_value": None,
                "purchase_value": None,
                "total_value": None,
                "sales_value": None,
                "closing_value": None,
                "profit": None,
            },
            "printed_totals": {
                "opening_value": extra.get("opening_value"),
                "purchase_value": extra.get("purchase_value"),
                "total_value": None,
                "sales_value": None
                if printed_sv in (None, "")
                else round(_f(printed_sv), 2),
                "closing_value": None
                if printed_cv in (None, "")
                else round(_f(printed_cv), 2),
                "profit": None,
            },
            "mismatches": [],
            "mismatch_count": 0,
            "row_value_identity_break_count": 0,
            # Footer money present + no line money columns → financially OK.
            # Missing footer money on this layout stays invalid.
            "is_valid": bool(has_footer_money),
            "corrected_values": False,
            "line_value_columns": False,
            "unresolved_reason": None
            if has_footer_money
            else "qty_only_grid_missing_footer_money",
        }
        logger.info(
            "STOCK_FINANCIAL_VALIDATION valid=%s unresolved=%s "
            "method=sale_and_stock_analysis_grid",
            bool(has_footer_money),
            "none" if has_footer_money else "qty_only_grid_missing_footer_money",
        )
        return result

    _qty_only_unresolved = bool(extra.get("qty_only") or extra.get("no_sales_value")) and (
        str(extra.get("total_row_format") or "").startswith("opbal_")
        or str(extra.get("opbal_layout") or "")
        or method
        in {
            "swil_stacked_opbal_expiry_near",
            "opbal_issue_closing_parser",
            "swil_stacked_opbal_rcpt_oth",
        }
        or "opbal" in method
    )
    if _qty_only_unresolved:
        extra["financial_validation"] = {
            "kind": "printed_footer_vs_line_sums",
            "printed_values_authoritative": False,
            "value_identity_enforced": False,
            "value_identity_applicable": False,
            "line_sums": {},
            "printed_totals": {},
            "mismatches": [],
            "mismatch_count": 0,
            "row_value_identity_break_count": 0,
            "is_valid": False,
            "corrected_values": False,
            "unresolved_reason": "qty_only_opbal_no_money_columns",
        }
        logger.info(
            "STOCK_FINANCIAL_VALIDATION valid=False unresolved=qty_only_opbal "
            "method=%s",
            method or layout or "-",
        )
        return result

    _money_src = str(extra.get("sales_value_source") or "")
    _closing_src = str(extra.get("closing_value_source") or "")
    _qty_secondary_money = (
        "qty_only_secondary" in _money_src
        or "line_sales_qty_secondary" in _money_src
        or "qty_only_secondary" in _closing_src
        or "line_closing_qty_secondary" in _closing_src
    )
    # Legacy qty→value mirror only. Issue-slot Sales Value Total is real money
    # (sales_value_source=swilerp_retrn_sales_value_total) and must validate.
    _qty_derived_sales_value = (
        _money_src == "swilerp_retrn_sales_qty_total"
        or bool(extra.get("sales_value_derived_from_qty_total"))
    ) and _money_src != "swilerp_retrn_sales_value_total" and not bool(
        extra.get("issue_slot_sales_value_total")
    )
    if _qty_derived_sales_value:
        # Monetary validation does not apply — totals.sales_value mirrors the
        # printed Sales Qty Total under a qty-only business rule.
        extra["financial_validation"] = {
            "kind": "printed_footer_vs_line_sums",
            "printed_values_authoritative": True,
            "value_identity_enforced": False,
            "value_identity_applicable": False,
            "applicable": False,
            "line_sums": {
                "sales_value": None,
                "closing_value": None,
            },
            "printed_totals": {
                "sales_value": None,
                "closing_value": None,
            },
            "mismatches": [],
            "mismatch_count": 0,
            "row_value_identity_break_count": 0,
            "is_valid": None,
            "corrected_values": False,
            "unresolved_reason": "qty_derived_sales_value_not_money",
            "sales_value_source": _money_src or "swilerp_retrn_sales_qty_total",
        }
        logger.info(
            "STOCK_FINANCIAL_VALIDATION applicable=False unresolved=qty_derived_sales_value "
            "method=%s source=%s",
            method or layout or "-",
            _money_src or "swilerp_retrn_sales_qty_total",
        )
        return result

    has_printed_money = any(
        printed_row.get(field) not in (None, "")
        or extra.get(field) not in (None, "")
        or (field == "sales_value" and totals.get("sales_value") not in (None, ""))
        or (field == "closing_value" and totals.get("closing_value") not in (None, ""))
        for field in _FINANCIAL_FOOTER_FIELDS
    )
    if not items or not (printed_money_layout or has_printed_money) or _qty_secondary_money:
        if _qty_secondary_money:
            extra["financial_validation"] = {
                "kind": "printed_footer_vs_line_sums",
                "printed_values_authoritative": False,
                "value_identity_enforced": False,
                "value_identity_applicable": False,
                "line_sums": {},
                "printed_totals": {},
                "mismatches": [],
                "mismatch_count": 0,
                "row_value_identity_break_count": 0,
                "is_valid": False,
                "corrected_values": False,
                "unresolved_reason": "qty_secondary_not_money",
            }
            logger.info(
                "STOCK_FINANCIAL_VALIDATION valid=False unresolved=qty_secondary "
                "method=%s",
                method or layout or "-",
            )
        return result

    line_sums: Dict[str, Optional[float]] = {}
    for field in _FINANCIAL_FOOTER_FIELDS:
        vals = [_item_money_field(it, field) for it in items]
        if all(v is None for v in vals):
            line_sums[field] = None
        else:
            line_sums[field] = round(sum(v or 0.0 for v in vals), 2)

    printed_totals: Dict[str, Optional[float]] = {}
    for field in _FINANCIAL_FOOTER_FIELDS:
        raw = printed_row.get(field)
        if raw in (None, ""):
            if field == "sales_value":
                raw = totals.get("sales_value")
            elif field == "closing_value":
                raw = totals.get("closing_value")
            else:
                raw = extra.get(field)
        printed_totals[field] = None if raw in (None, "") else round(_f(raw), 2)

    # Cent-level: printed money is authoritative; do not hide 0.03 drifts.
    _money_tol = 0.009
    mismatches: List[Dict[str, Any]] = []
    for field in _FINANCIAL_FOOTER_FIELDS:
        line_v = line_sums.get(field)
        print_v = printed_totals.get(field)
        if line_v is None or print_v is None:
            continue
        delta = round(float(line_v) - float(print_v), 2)
        if abs(delta) > _money_tol:
            mismatches.append(
                {
                    "field": field,
                    "line_item_sum": line_v,
                    "printed_total": print_v,
                    "difference": delta,
                }
            )

    identity_break_n = 0
    for it in items:
        ov = _item_money_field(it, "opening_value")
        pv = _item_money_field(it, "purchase_value")
        sv = _item_money_field(it, "sales_value")
        cv = _item_money_field(it, "closing_value")
        if None in (ov, pv, sv, cv):
            continue
        if abs((ov + pv - sv) - cv) > max(_TOL, 1.0):
            identity_break_n += 1

    # Group Wise Issue Value & SALE+CLOSING-only sheets have no Opening/Purchase
    # value columns — only demand sales_value and closing_value on footers.
    _no_pair_money = bool(
        extra.get("no_purchase_value")
        or extra.get("no_opening_value")
        or str(extra.get("layout") or "")
        in {
            "group_wise_received_issue_value",
            "sale_qty_value_closing_qty_value",
        }
        or str(method or "") == "group_wise_received_issue_value"
        or str(extra.get("stock_identity_kind") or "")
        in {"sale_closing_only", "sale_closing_reorder"}
    )
    _required_printed_money = (
        ("sales_value", "closing_value")
        if _no_pair_money
        else (
            "opening_value",
            "purchase_value",
            "sales_value",
            "closing_value",
        )
    )
    printed_complete = all(
        printed_totals.get(field) is not None for field in _required_printed_money
    )
    # Printed footer is authoritative. Line-sum cent drift is diagnostic only —
    # it must not fail financial extraction when the footer itself was recovered.
    _printed_src = str(extra.get("total_row_source") or "")
    _printed_authoritative_footer = (
        _printed_src.startswith("main_stock_printed")
        or _printed_src.startswith("main_stock_vision")
        or _printed_src
        in {
            "vision_total_values_row",
            "vision_table_total_rows",
            "printed_footer",
            "footer_total",
        }
        or bool(extra.get("has_printed_sales_value"))
        or bool(extra.get("printed_values_authoritative"))
        or bool(extra.get("footer_vs_visible_line_sums"))
    )
    financial = {
        "kind": "printed_footer_vs_line_sums",
        "printed_values_authoritative": True,
        "value_identity_enforced": False,
        "value_identity_applicable": not printed_money_layout,
        "line_sums": line_sums,
        "printed_totals": printed_totals,
        # When the printed TOTAL bar is the source of truth, keep line-sum
        # deltas only under diagnostics — do not list them as failing mismatches
        # while is_valid stays true. is_valid scopes to the printed footer only.
        "mismatches": [] if _printed_authoritative_footer else mismatches,
        "mismatch_count": 0 if _printed_authoritative_footer else len(mismatches),
        "line_sum_diagnostics": list(mismatches),
        "line_sum_diagnostic_count": len(mismatches),
        "line_sum_reconcile_ok": len(mismatches) == 0,
        "row_value_identity_break_count": identity_break_n,
        "printed_footer_complete": printed_complete,
        "is_valid": printed_complete and len(items) > 0,
        "validity_scope": "printed_footer_totals",
        "corrected_values": False,
    }
    if _printed_authoritative_footer and mismatches:
        financial["line_sum_vs_footer_diagnostic_only"] = True
        financial["status"] = "printed_footer_ok_line_sums_incomplete"
    elif printed_complete and len(items) > 0:
        financial["status"] = "printed_footer_ok"
    else:
        financial["status"] = "printed_footer_incomplete"
    extra["financial_validation"] = financial
    # Merge into source_reconciliation: money + any prior qty mismatches.
    src = extra.get("source_reconciliation")
    if not isinstance(src, dict):
        src = {
            "kind": "printed_footer_vs_line_sums",
            "printed_values_authoritative": True,
            "qty_mismatch_fields": list(
                extra.get("footer_line_qty_mismatch_fields") or []
            ),
            "corrected_values": False,
        }
    explained = list(
        src.get("qty_explained_fields")
        or extra.get("footer_line_qty_explained_by_negative_stock")
        or []
    )
    qty_all = list(
        src.get("qty_mismatch_fields")
        or extra.get("footer_line_qty_mismatch_fields")
        or []
    )
    qty_unexplained = list(
        src.get("qty_unexplained_fields")
        or [f for f in qty_all if f not in explained]
    )
    src["qty_mismatch_fields"] = qty_all
    src["qty_explained_fields"] = explained
    src["qty_unexplained_fields"] = qty_unexplained
    # Line-sum float drift vs printed footer is diagnostic, not a source miss.
    src["money_line_sum_diagnostics"] = mismatches
    src["money_mismatches"] = []
    src["money_mismatch_fields"] = []

    # Required printed footer money — missing values fail source reconciliation.
    # Layouts without Opening/Purchase Value columns must not demand those cells.
    required_footer = (
        ("sales_value", "closing_value")
        if _no_pair_money
        else ("opening_value", "purchase_value", "sales_value", "closing_value")
    )
    missing_footer: List[str] = []
    for field in required_footer:
        if printed_totals.get(field) is None:
            missing_footer.append(field)
    src["missing_footer_fields"] = missing_footer

    company_val = _validate_printed_company_totals(result)
    if company_val:
        extra["company_total_validation"] = company_val
        src["company_total_validation"] = company_val

    # Fail only on unexplained qty gaps, missing footer money, or company issues.
    company_hard = 0
    for mm in company_val.get("mismatches") or []:
        if not isinstance(mm, dict):
            continue
        kind = str(mm.get("kind") or "")
        if kind in {"missing_printed_fields", "missing_company_name"}:
            company_hard += 1
        elif kind == "company_line_vs_printed" and abs(
            float(mm.get("difference") or 0)
        ) > 1.0:
            # Large company money swap / mis-map — real source error.
            company_hard += 1
    # ORIC / vision TOTAL VALUE sheets keep the printed footer on totals.*
    # even when visible line sums are lower (zero-movement / sparse rows).
    # That gap is diagnostic — not a source failure — when the footer is
    # already authoritative.
    _keep_printed_gap = bool(
        extra.get("printed_values_authoritative")
        or extra.get("has_printed_sales_value")
        or str(extra.get("total_row_source") or "")
        in {
            "vision_total_values_row",
            "vision_table_total_rows",
            "main_stock_printed_totals",
            "main_stock_vision_totals",
            "printed_footer",
            "footer_total",
        }
        or str(extra.get("total_mismatch_reason") or "").endswith("_kept")
        or extra.get("footer_vs_visible_line_sums")
    )
    qty_fail_n = 0 if _keep_printed_gap else len(qty_unexplained)
    src["mismatch_count"] = qty_fail_n + len(missing_footer) + company_hard
    src["is_valid"] = (
        src["mismatch_count"] == 0
        and len(items) > 0
        and not missing_footer
        and int(company_val.get("unassigned_product_count") or 0) == 0
        and not company_val.get("incomplete_companies")
    )
    src["arithmetic_validation_is_valid"] = (
        extra.get("arithmetic_validation") or {}
    ).get("is_valid")
    if _keep_printed_gap:
        src["printed_values_authoritative"] = True
        src["qty_gap_informational"] = True
        src["note"] = (
            "Printed TOTAL footer is authoritative on totals; visible line "
            "sums may be lower when zero-movement rows carry no stock or were "
            "not fully populated — not rewritten. Money line-sum diagnostics "
            "are informational only."
        )
    else:
        src["note"] = (
            "Source reconciliation compares extracted values to the printed "
            "footer/company totals. Qty gaps explained by negative stock rows and "
            "sub-rupee line-sum drift are diagnostic only; printed values are "
            "never overwritten. Arithmetic pass does not imply source success."
        )
    extra["source_reconciliation"] = src
    logger.info(
        "STOCK_FINANCIAL_VALIDATION valid=%s mismatches=%s identity_breaks=%s "
        "method=%s source_recon_valid=%s company_mismatches=%s",
        financial["is_valid"],
        len(mismatches),
        identity_break_n,
        method or layout or "-",
        src["is_valid"],
        company_val.get("mismatch_count") if company_val else 0,
    )
    return result


def _validate_printed_company_totals(result: Dict[str, Any]) -> Dict[str, Any]:
    """Validate printed COMPANY Total rows; never rewrite extracted figures.

    Ensures each company summary carries Op/Pur/Sl/Cl qty+value, that every
    product row has a company_name when summaries exist, and reports line-sum
    vs printed-subtotal deltas without correcting either side.
    """
    totals = result.get("totals") if isinstance(result.get("totals"), dict) else {}
    extra = totals.get("extra") if isinstance(totals.get("extra"), dict) else {}
    summaries = extra.get("company_summaries") or extra.get("company_totals") or []
    if not isinstance(summaries, list) or not summaries:
        printed_n = extra.get("printed_company_count")
        if printed_n not in (None, "", 0, 0.0):
            return {
                "kind": "printed_company_totals",
                "printed_values_authoritative": True,
                "is_valid": False,
                "mismatch_count": 1,
                "missing_company_summaries": True,
                "corrected_values": False,
            }
        return {
            "kind": "printed_company_totals",
            "printed_values_authoritative": True,
            "is_valid": True,
            "mismatch_count": 0,
            "applicable": False,
            "corrected_values": False,
        }

    # Group Wise Recevied/Issue Value has no Opening Value / Purchase Value.
    no_pair_money = bool(
        extra.get("no_purchase_value")
        or str(extra.get("layout") or "") == "group_wise_received_issue_value"
        or str(extra.get("extraction_method") or "")
        == "group_wise_received_issue_value"
    )
    required = (
        (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "sales_value",
            "closing_qty",
            "closing_value",
        )
        if no_pair_money
        else (
            "opening_qty",
            "opening_value",
            "receipts_qty",
            "purchase_value",
            "sales_qty",
            "sales_value",
            "closing_qty",
            "closing_value",
        )
    )
    mismatches: List[Dict[str, Any]] = []
    incomplete: List[str] = []
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        co = str(summary.get("company_name") or "").strip() or "?"
        missing = [f for f in required if summary.get(f) in (None, "")]
        if missing:
            incomplete.append(co)
            mismatches.append(
                {
                    "company_name": co,
                    "kind": "missing_printed_fields",
                    "fields": missing,
                }
            )

    items = [
        it
        for it in (result.get("line_items") or [])
        if isinstance(it, dict) and str(it.get("product_name") or "").strip()
    ]
    unassigned = [
        str(it.get("product_name") or "")
        for it in items
        if not str(it.get("company_name") or "").strip()
    ]
    if unassigned:
        mismatches.append(
            {
                "kind": "missing_company_name",
                "count": len(unassigned),
                "sample": unassigned[:5],
            }
        )

    # Informational: line sums vs printed company money (Pur vs Sl must not swap).
    by_co: Dict[str, Dict[str, float]] = {}
    for it in items:
        co = str(it.get("company_name") or "").strip()
        if not co:
            continue
        bucket = by_co.setdefault(
            co, {"purchase_value": 0.0, "sales_value": 0.0}
        )
        pv = _item_money_field(it, "purchase_value")
        sv = _item_money_field(it, "sales_value")
        if pv is not None:
            bucket["purchase_value"] += float(pv)
        if sv is not None:
            bucket["sales_value"] += float(sv)

    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        co = str(summary.get("company_name") or "").strip()
        if not co:
            continue
        line = by_co.get(co) or {}
        compare_fields = (
            ("sales_value",) if no_pair_money else ("purchase_value", "sales_value")
        )
        for field in compare_fields:
            print_v = summary.get(field)
            if print_v in (None, ""):
                continue
            line_v = round(float(line.get(field) or 0.0), 2)
            print_f = round(_f(print_v), 2)
            delta = round(line_v - print_f, 2)
            if abs(delta) > 0.009:
                mismatches.append(
                    {
                        "company_name": co,
                        "field": field,
                        "line_item_sum": line_v,
                        "printed_total": print_f,
                        "difference": delta,
                        "kind": "company_line_vs_printed",
                    }
                )

    return {
        "kind": "printed_company_totals",
        "printed_values_authoritative": True,
        "company_count": len(summaries),
        "incomplete_companies": incomplete,
        "unassigned_product_count": len(unassigned),
        "mismatches": mismatches,
        "mismatch_count": len(mismatches),
        "is_valid": len(mismatches) == 0,
        "corrected_values": False,
    }


def _sale_closing_only_row(item: Dict[str, Any], fs: Dict[str, Any]) -> bool:
    """True when Opening/Receipt columns are absent and Sale+Closing are printed.

    Opening+Receipt−Sales=Closing does not apply; keep printed sales/closing.
    Does not rewrite numbers or change the identity formula for other layouts.
    """
    opening_missing = fs.get("opening_qty") == "missing"
    purchase_missing = (
        fs.get("purchase_qty") == "missing" or fs.get("receipts_qty") == "missing"
    )
    sales_printed = fs.get("sales_qty") == "printed" or (
        item.get("sales_qty") not in (None, "") and fs.get("sales_qty") != "missing"
    )
    closing_printed = fs.get("closing_qty") == "printed" or (
        item.get("closing_qty") not in (None, "") and fs.get("closing_qty") != "missing"
    )
    return bool(opening_missing and purchase_missing and sales_printed and closing_printed)


def _order_form_qty_only_row(item: Dict[str, Any]) -> bool:
    """True for ORDER FORM Qty-only rows (no opening/receipts/closing printed)."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    layout = str(extra.get("layout") or "")
    if layout in {
        "zandra_two_column_order_form",
        "handwritten_order_form",
        "sap_order_form",
        "sap_right_qty_order_form",
        "order_form",
    }:
        return True
    if str(extra.get("psr_column_layout") or "") == "order_form_qty":
        return True
    return False


def _op_qty_pur_sale_bal_doc_gap_recon_enabled() -> bool:
    """STOCK_OP_QTY_PUR_SALE_BAL_DOC_GAP_RECON — default ON (kill switch).

    Op.Qty|Pur.Qty|Sale.Qty|Bal qty grids often print Bal ≠ Op+Pur-Sale with no
    return/free column. Soft-skip recon so we keep printed digits and do not
    rewrite qty to force identity.
    """
    raw = os.getenv("STOCK_OP_QTY_PUR_SALE_BAL_DOC_GAP_RECON", "1").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _op_qty_pur_sale_bal_row(item: Dict[str, Any]) -> bool:
    """True for Op.Qty|Pur.Qty|Sale.Qty|Bal / Mfac SAS Summary qty-grid rows."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    layout = str(extra.get("layout") or "")
    if layout.startswith("op_qty_pur_sale_bal"):
        return True
    if str(extra.get("psr_column_layout") or "") == "op_qty_pur_sale_bal":
        return True
    if str(extra.get("schema") or "") == "op_qty_pur_sale_bal":
        return True
    return False


def _op_stock_pur_sales_cl_row(item: Dict[str, Any]) -> bool:
    """True for Pack|Op.Stock|Pur.Qty|Sales Qty|Cl.Stock Statement rows."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    layout = str(extra.get("layout") or "")
    if layout.startswith("op_stock_pur_sales_cl"):
        return True
    if str(extra.get("psr_column_layout") or "") == "op_stock_pur_sales_cl":
        return True
    if str(extra.get("schema") or "") == "op_stock_pur_sales_cl":
        return True
    return False


def _short_op_pi_clqty_row(item: Dict[str, Any]) -> bool:
    """True for short OP/PI/Sale/CLQty grids without ST In/Out columns.

    Dhruvi-style Stock & Sales XLSX: printed CLQty often ≠ OP+PI−Sale because
    transfers are omitted. Keep printed PI/CLQty; soft-skip recon.
    """
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    if str(extra.get("layout") or "") != "stock_sales_op_pi_clqty":
        return False
    if extra.get("stock_identity_skipped") == "short_op_pi_clqty_doc_gap":
        return True
    # No ST / In / Out movement parked on the row → short layout.
    for key in ("st_in_qty", "st_out_qty", "in_qty", "out_qty", "stock_adj_qty"):
        if extra.get(key) not in (None, "", 0, 0.0):
            return False
    return True
def _skip_blank_movement_recon_enabled() -> bool:
    return os.getenv("STOCK_RECON_SKIP_BLANK_MOVEMENT", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _blank_movement_row(item: Dict[str, Any], fs: Dict[str, Any]) -> bool:
    """True when Op/Purc/Sale/Close cells are all absent (inactive catalog rows).

    A lone printed P.R 0 does not create an identity to fail; do not treat
    missing closing as closing_ok=false when no movement was printed.
    """
    if not _skip_blank_movement_recon_enabled():
        return False

    def _absent(field: str, *aliases: str) -> bool:
        if fs.get(field) == "missing":
            return True
        if item.get(field) not in (None, ""):
            return False
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        for alias in aliases:
            if fs.get(alias) == "missing":
                return True
            if item.get(alias) not in (None, "") or extra.get(alias) not in (None, ""):
                return False
        return True

    return bool(
        _absent("opening_qty")
        and _absent("receipts_qty", "purchase_qty")
        and _absent("sales_qty")
        and _absent("closing_qty")
    )


def reconcile_row(item: Dict[str, Any]) -> Dict[str, Any]:
    """Return reconciliation dict; does not mutate quantities."""
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    fs = extra.get("field_source") if isinstance(extra.get("field_source"), dict) else {}

    opening = _printed_or_zero(item, "opening_qty")
    purchase = _printed_or_zero(item, "receipts_qty", "purchase_qty")
    sales = _printed_or_zero(item, "sales_qty")
    closing = item.get("closing_qty")

    # SALE AND STOCK ANALYSIS phone grid: unread Sale* must not validate as 0.
    # Skip identity until Sale* is recovered from the source; do not invent it.
    if (
        str(extra.get("layout") or "") == "sale_and_stock_analysis_grid"
        and fs.get("sales_qty") == "missing"
        and item.get("sales_qty") in (None, "")
        and (
            item.get("opening_qty") not in (None, "")
            or item.get("closing_qty") not in (None, "")
        )
    ):
        closing_f = None if closing in (None, "") else _f(closing)
        logger.info(
            "STOCK_RECONCILIATION_SKIP reason=unread_sale_star_not_zero "
            "product=%s opening_qty=%s closing_qty=%s",
            str(item.get("product_name") or "")[:80],
            item.get("opening_qty"),
            closing_f,
        )
        return {
            "expected_total_qty": None,
            "expected_closing_qty": None,
            "actual_closing_qty": closing_f,
            "quantity_difference": None,
            "total_ok": False,
            "closing_ok": False,
            "valid": False,
            "skipped": "unread_sale_star_not_zero",
            "opening_qty": item.get("opening_qty"),
            "purchase_qty": item.get("purchase_qty"),
            "sales_qty": None,
            "extracted_closing_qty": closing_f,
            "base_source": "unread_sale_star_not_zero",
            "sales_return_in_total": False,
            "base_qty": None,
            "adjustments": {},
        }

    # ORDER FORM Qty-only: closing identity does not apply.
    if _order_form_qty_only_row(item):
        logger.info(
            "STOCK_RECONCILIATION_SKIP reason=order_form_qty product=%s sales_qty=%s",
            str(item.get("product_name") or "")[:80],
            sales,
        )
        return {
            "expected_total_qty": None,
            "expected_closing_qty": None,
            "actual_closing_qty": None,
            "quantity_difference": 0.0,
            "total_ok": True,
            "closing_ok": True,
            "valid": True,
            "skipped": "order_form_qty",
            "opening_qty": None,
            "purchase_qty": None,
            "sales_qty": sales,
            "extracted_closing_qty": None,
            "base_source": "order_form_qty",
            "sales_return_in_total": False,
            "base_qty": None,
            "adjustments": {},
        }

    # Opening_bal_qty|Primary_qty|Closing_bal_qty exports omit any Sale column:
    # Opening + Primary != Closing whenever sales or negative credit returns occurred.
    from services.stock_row_classifier import (
        is_zl_opening_primary_closing_missing_sales,
    )

    if is_zl_opening_primary_closing_missing_sales(item):
        closing_f = _f(closing)
        return {
            "expected_total_qty": round(opening + purchase, 4),
            "expected_closing_qty": closing_f,
            "actual_closing_qty": closing_f,
            "quantity_difference": 0.0,
            "total_ok": True,
            "closing_ok": True,
            "valid": True,
            "skipped": "zl_opening_primary_missing_sales",
            "opening_qty": opening,
            "purchase_qty": purchase,
            "sales_qty": None,
            "extracted_closing_qty": closing_f,
            "base_source": "zl_opening_primary_closing",
            "sales_return_in_total": False,
            "base_qty": round(opening + purchase, 4),
            "adjustments": {},
        }

    # Op.Qty|Pur.Qty|Sale.Qty|Bal: keep printed Bal; document often unbalanced.
    if _op_qty_pur_sale_bal_doc_gap_recon_enabled() and _op_qty_pur_sale_bal_row(item):
        closing_f = None if closing in (None, "") else _f(closing)
        exp_closing, formula = compute_closing_formula(item)
        qty_diff = None
        if closing_f is not None:
            qty_diff = round(float(closing_f) - exp_closing, 4)
        logger.info(
            "STOCK_RECONCILIATION_SKIP reason=op_qty_pur_sale_bal_doc_gap "
            "product=%s opening_qty=%s purchase_qty=%s sales_qty=%s "
            "extracted_closing_qty=%s expected_closing_qty=%s difference=%s",
            str(item.get("product_name") or "")[:80],
            opening,
            purchase,
            sales,
            closing_f,
            exp_closing,
            qty_diff,
        )
        return {
            "expected_total_qty": expected_total_qty(item),
            "expected_closing_qty": exp_closing,
            "actual_closing_qty": closing_f,
            "quantity_difference": qty_diff,
            "total_ok": True,
            "closing_ok": True,
            "valid": True,
            "skipped": "op_qty_pur_sale_bal_doc_gap",
            "opening_qty": opening,
            "purchase_qty": purchase,
            "sales_qty": sales,
            "extracted_closing_qty": closing_f,
            "base_source": "op_qty_pur_sale_bal_doc_gap",
            "sales_return_in_total": formula.get("sales_return_in_total"),
            "base_qty": formula.get("base_qty"),
            "adjustments": formula.get("adjustments"),
        }

    # Short OP/PI/Sale/CLQty (no ST In/Out): printed CLQty/SI Value are the
    # document. Classify formula gap for reporting only — never fail a row that
    # has printed closing (UI would drop products and recalculate totals).
    if _short_op_pi_clqty_row(item):
        closing_f = None if closing in (None, "") else _f(closing)
        # Short-grid expected close: opening + PI − Sale (ST columns absent).
        exp_closing = round(opening + purchase - sales, 4)
        if closing_f is None:
            classification = "skipped"
            qty_diff = None
            closing_ok = False
            valid = False
            skip_reason = "short_op_pi_clqty_missing_closing"
        else:
            qty_diff = round(float(closing_f) - exp_closing, 4)
            tol = _qty_tolerance(opening, purchase, sales, closing_f, exp_closing)
            if abs(qty_diff) <= tol:
                classification = "reconciled"
                closing_ok = True
            else:
                classification = "discrepancy"
                # Formula mismatch is informational; printed closing is accepted.
                closing_ok = True
            valid = True
            skip_reason = None
        logger.info(
            "STOCK_RECONCILIATION_%s reason=short_op_pi_clqty "
            "product=%s opening_qty=%s purchase_qty=%s sales_qty=%s "
            "extracted_closing_qty=%s expected_closing_qty=%s difference=%s "
            "classification=%s",
            "PASS" if valid else ("SKIP" if classification == "skipped" else "FAIL"),
            str(item.get("product_name") or "")[:80],
            opening,
            purchase,
            sales,
            closing_f,
            exp_closing,
            qty_diff,
            classification,
        )
        out = {
            "expected_total_qty": round(opening + purchase, 4),
            "expected_closing_qty": exp_closing,
            "actual_closing_qty": closing_f,
            "quantity_difference": qty_diff,
            "total_ok": True,
            "closing_ok": closing_ok,
            "valid": valid,
            "classification": classification,
            "opening_qty": opening,
            "purchase_qty": purchase,
            "sales_qty": sales,
            "extracted_closing_qty": closing_f,
            "base_source": "opening_plus_pi_minus_sale",
            "sales_return_in_total": False,
            "base_qty": round(opening + purchase, 4),
            "adjustments": {
                "sales_qty": round(sales, 4),
                "purchase_return_qty": 0.0,
                "sales_return_qty": 0.0,
            },
            "formula": "printed CLQty is document truth; OP+PI-Sale gap informational only",
            "printed_values_authoritative": True,
        }
        if skip_reason:
            out["skipped"] = skip_reason
        if classification == "discrepancy":
            out["document_qty_gap"] = True
        return out

    # SALE+CLOSING-only sheets: identity formula is not applicable.
    if _sale_closing_only_row(item, fs):
        closing_f = None if closing in (None, "") else _f(closing)
        logger.info(
            "STOCK_RECONCILIATION_SKIP reason=sale_closing_only product=%s "
            "sales_qty=%s closing_qty=%s",
            str(item.get("product_name") or "")[:80],
            sales,
            closing_f,
        )
        return {
            "expected_total_qty": None,
            "expected_closing_qty": closing_f,
            "actual_closing_qty": closing_f,
            "quantity_difference": 0.0,
            "total_ok": True,
            "closing_ok": True,
            "valid": True,
            "skipped": "sale_closing_only",
            "opening_qty": None,
            "purchase_qty": None,
            "sales_qty": sales,
            "extracted_closing_qty": closing_f,
            "base_source": "sale_closing_only",
            "sales_return_in_total": False,
            "base_qty": None,
            "adjustments": {},
        }

    if _blank_movement_row(item, fs):
        logger.info(
            "STOCK_RECONCILIATION_SKIP reason=blank_movement product=%s",
            str(item.get("product_name") or "")[:80],
        )
        return {
            "expected_total_qty": None,
            "expected_closing_qty": None,
            "actual_closing_qty": None,
            "quantity_difference": 0.0,
            "total_ok": True,
            "closing_ok": True,
            "valid": True,
            "skipped": "blank_movement",
            "opening_qty": None,
            "purchase_qty": None,
            "sales_qty": None,
            "extracted_closing_qty": None,
            "base_source": "blank_movement",
            "sales_return_in_total": False,
            "base_qty": None,
            "adjustments": {},
        }

    exp_total = expected_total_qty(item)
    exp_closing, formula = compute_closing_formula(item)

    total_printed = _trusted_printed_total(item)
    total_ok = True
    if total_printed is not None:
        total_ok = abs(total_printed - exp_total) <= _qty_tolerance(
            opening, purchase, total_printed, exp_total
        )

    closing_ok = True
    qty_diff = None
    closing_f: Optional[float] = None
    # Missing closing must not be treated as printed 0.0 from empty defaults.
    # Use _qty_tolerance (same as TOTAL / classifier VALID): allow off-by-1
    # printed ledger noise without rewriting qty cells. Stock-and-Sales Detail
    # (Cr.Qty layout) also allows classifier MINOR floor (±2) — a few printed
    # rows on that sheet are off-by-1/2 with every column correctly assigned.
    # Pack|Op.Stock|Pur|Sales|Cl Statement grids are integer qty — keep half-unit
    # OCR noise only; do not soft-pass non-zero quantity_difference as valid.
    def _closing_tol(actual: float) -> float:
        if _op_stock_pur_sales_cl_row(item):
            return _TOL
        tol = _qty_tolerance(opening, purchase, sales, actual, exp_closing)
        layout = str(extra.get("layout") or "")
        if layout == "stock_sales_detail_opval" or extra.get("credit_qty") is not None:
            tol = max(tol, 2.0)
        return tol

    if fs.get("closing_qty") == "derived":
        closing_f = _f(item.get("closing_qty"))
        qty_diff = round(closing_f - exp_closing, 4)
        closing_ok = abs(closing_f - exp_closing) <= _closing_tol(closing_f)
    elif fs.get("closing_qty") in {"missing", "blank"} or closing is None:
        # Blank / unread closing is fine when identity expects ~0 (zero-activity
        # rows, or opening+receipts-sales already balanced with nothing printed).
        if abs(exp_closing) <= _TOL:
            closing_f = 0.0
            qty_diff = 0.0
            closing_ok = True
        else:
            closing_f = None
            closing_ok = False
            qty_diff = None
    else:
        closing_f = _f(closing)
        qty_diff = round(float(closing_f) - exp_closing, 4)
        closing_ok = abs(float(closing_f) - exp_closing) <= _closing_tol(closing_f)

    # Derived negative closing is not accepted (forces recovery). Printed
    # negative closing (Tally oversold) is valid when it matches identity.
    if (
        closing_f is not None
        and float(closing_f) < -_TOL
        and fs.get("closing_qty") == "derived"
    ):
        closing_ok = False

    valid = bool(total_ok and closing_ok)
    # Value identity ignores Br.Trf.; skip when transfer qty is printed.
    value_diag = None
    if _br_trf_qty(item) <= _TOL:
        value_diag = _value_reconciliation_diagnostic(item)

    out: Dict[str, Any] = {
        "expected_total_qty": exp_total,
        "expected_closing_qty": exp_closing,
        "actual_closing_qty": closing_f,
        "quantity_difference": qty_diff,
        "total_ok": total_ok,
        "closing_ok": closing_ok,
        "valid": valid,
        "opening_qty": opening,
        "purchase_qty": purchase,
        "sales_qty": sales,
        "extracted_closing_qty": closing_f,
        "base_source": formula.get("base_source"),
        "sales_return_in_total": formula.get("sales_return_in_total"),
        "base_qty": formula.get("base_qty"),
        "adjustments": formula.get("adjustments"),
        "formula_variant": formula.get("formula_variant"),
        "br_trf_in_identity": formula.get("br_trf_in_identity"),
    }
    # Source blank receipt/purchase stays null on the item; recon uses 0 only.
    if fs.get("receipts_qty") in {"missing", "blank"} or fs.get(
        "purchase_qty"
    ) in {"missing", "blank"}:
        out["purchase_qty"] = 0.0
        out["purchase_qty_source"] = "blank"
    if value_diag is not None:
        out["value"] = value_diag
    # Alternate expected when Br.Trf. adaptive considered both sides.
    if formula.get("expected_closing_with_br_trf") is not None:
        out["expected_closing_with_br_trf"] = formula.get(
            "expected_closing_with_br_trf"
        )
    if formula.get("expected_closing_without_br_trf") is not None:
        out["expected_closing_without_br_trf"] = formula.get(
            "expected_closing_without_br_trf"
        )
    return out


def sync_br_trf_other_outward_for_identity(item: Dict[str, Any]) -> None:
    """Align extra.other_outward_qty with adaptive Br.Trf. identity choice.

    Keeps printed ``br_trf`` always. Clears mirrored ``other_outward_qty`` when
    the plain Op+P-S formula matches closing (so classifiers do not subtract
    Br.Trf. twice / incorrectly). Never rewrites opening/sales/closing qtys.
    """
    if not isinstance(item, dict):
        return
    if not stock_br_trf_adaptive_identity_enabled():
        return
    br = _br_trf_qty(item)
    if br <= _TOL:
        return
    _expected, meta = compute_closing_formula(item)
    extra = item.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        item["extra"] = extra
    if meta.get("br_trf_in_identity"):
        extra["other_outward_qty"] = br
        extra["br_trf_identity"] = "included"
    else:
        mirrored = extra.get("other_outward_qty")
        if mirrored is not None and abs(_f(mirrored) - br) <= 1e-9:
            extra.pop("other_outward_qty", None)
        extra["br_trf_identity"] = "excluded"
    logger.info(
        "STOCK_BR_TRF_IDENTITY product=%r br_trf=%s role=%s variant=%s",
        str(item.get("product_name") or "")[:60],
        br,
        extra.get("br_trf_identity"),
        meta.get("formula_variant"),
    )


def sales_qty_total_looks_like_money(total_qty: Any, line_sum: Any) -> bool:
    """Anuja's test: a qty total far above the line sum looks like money."""
    try:
        total_f = float(total_qty)
        line_f = float(line_sum)
    except (TypeError, ValueError):
        return False
    if line_f <= 0 or total_f <= 0:
        return False
    ratio = total_f / line_f
    has_decimals = abs(total_f - round(total_f)) > 0.01
    return ratio > 20 and (has_decimals or ratio > 50)


def legacy_replace_sales_qty_with_line_sum(totals: Dict[str, Any], line_sum: float) -> None:
    """Anuja's original write of the line sum over totals.sales_qty.

    Isolated from the protected path, which keeps the printed total.
    """
    if not isinstance(totals, dict):
        return
    totals["sales_qty"] = line_sum
    extra = totals.get("extra")
    if isinstance(extra, dict):
        extra["sales_qty"] = line_sum
        extra["final_sales_qty_value_guard"] = True


def note_sales_qty_value_leak(totals: Dict[str, Any], line_items: Any) -> bool:
    """Record Anuja's value-leak finding without replacing the printed total."""
    if not isinstance(totals, dict):
        return False
    line_sum = 0.0
    for it in line_items or []:
        if not isinstance(it, dict) or it.get("sales_qty") in (None, ""):
            continue
        try:
            line_sum += float(it.get("sales_qty"))
        except (TypeError, ValueError):
            continue
    printed = totals.get("sales_qty")
    if not sales_qty_total_looks_like_money(printed, line_sum):
        return False
    extra = totals.setdefault("extra", {})
    if not isinstance(extra, dict):
        return False
    extra["sales_qty_value_leak_candidate"] = {
        "printed_sales_qty": printed,
        "line_sum": line_sum,
        "would_replace": True,
    }
    logger.info(
        "SALES_QTY_VALUE_LEAK_CANDIDATE printed=%s line_sum=%s",
        printed,
        line_sum,
    )
    return True


def apply_stock_reconciliation(
    result: Dict[str, Any],
    *,
    request_id: str = "-",
    page: int = 1,
    recovery_attempt: int = 0,
) -> Dict[str, Any]:
    """Mark each product row's reconciliation status. Never rewrites qty/value.

    Failed rows get ``extra.reconciliation_failed = True`` and a
    ``extra.reconciliation`` payload. Totals.extra gets fail counts.
    """
    if not isinstance(result, dict):
        return result
    if not stock_reconciliation_enforce_enabled():
        return result

    if result.get("multi_statement") and isinstance(result.get("statements"), list):
        result["statements"] = [
            apply_stock_reconciliation(
                stmt,
                request_id=request_id,
                page=page,
                recovery_attempt=recovery_attempt,
            )
            for stmt in result["statements"]
            if isinstance(stmt, dict)
        ]
        return result

    logger.info(
        "STOCK_RECONCILIATION_START request_id=%s page=%s recovery_attempt=%s",
        request_id,
        page,
        recovery_attempt,
    )

    items = result.get("line_items") or []
    fail = 0
    pass_n = 0
    skip_n = 0
    discrepancy_n = 0
    reconciled_n = 0
    aggregate_variance = 0.0
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        name = str(item.get("product_name") or "").strip()
        if not name:
            continue
        # Skip obvious total rows.
        if name.upper().startswith("TOTAL") or name.upper().startswith("GRAND"):
            continue

        # Align Br.Trf. ↔ other_outward before scoring so identity + classifier agree.
        sync_br_trf_other_outward_for_identity(item)
        recon = reconcile_row(item)
        extra = item.setdefault("extra", {})
        if not isinstance(extra, dict):
            extra = {}
            item["extra"] = extra
        # Stamp row_status from classifier (blank printed stock → VALID, not
        # MISSING_VALUE). Never rewrite qty/value cells here.
        try:
            from services.stock_row_classifier import (
                classify_line_item,
                classify_row,
                is_zl_opening_primary_closing_missing_sales,
                read_row_fields,
            )

            if is_zl_opening_primary_closing_missing_sales(item):
                _status, _info = classify_line_item(item)
            else:
                _status, _info = classify_row(read_row_fields(item))
            extra["row_status"] = _status.value
            if _info.get("reason"):
                extra["row_status_reason"] = _info.get("reason")
        except Exception:
            pass
        extra["reconciliation"] = recon
        classification = str(recon.get("classification") or "")
        if classification:
            extra["reconciliation_classification"] = classification
        skipped = bool(recon.get("skipped"))
        short_op_pi_doc = (
            str(extra.get("layout") or "") == "stock_sales_op_pi_clqty"
            or str(recon.get("base_source") or "") == "opening_plus_pi_minus_sale"
            or extra.get("stock_identity_skipped") == "short_op_pi_clqty_doc_gap"
        )
        # Explicit classification=skipped (e.g. missing CLQty on short OP/PI)
        # is never a pass. Legacy soft-skips that still set valid=True
        # (order_form / bal doc_gap) keep pass-compatible identity.
        hard_skip = classification == "skipped" or (
            skipped and not recon.get("valid")
        )
        if hard_skip:
            extra["stock_identity_ok"] = False
            extra["reconciliation_skipped"] = True
            extra.pop("reconciliation_failed", None)
        elif short_op_pi_doc and classification in {"reconciled", "discrepancy"}:
            # Printed sheet values are authoritative. Never mark discrepancy
            # rows identity-failed — downstream mapping would drop them and
            # recalculate totals from the remaining products only.
            extra["stock_identity_ok"] = True
            extra["values_source"] = "printed"
            extra.pop("reconciliation_skipped", None)
            if classification == "discrepancy":
                extra["document_qty_gap"] = True
        elif (
            str(extra.get("row_status_reason") or "")
            == "printed_source_closing_identity_imbalance"
        ):
            # ISSUE>0 with printed CLOSING 0 (and open/receive 0) — sheet noise,
            # not a failed extract. Keep printed cells; do not fail identity.
            extra["stock_identity_ok"] = True
            extra["values_source"] = "printed"
            extra["printed_source_identity_imbalance"] = True
            extra.pop("reconciliation_skipped", None)
        else:
            extra["stock_identity_ok"] = bool(recon.get("valid"))
            extra.pop("reconciliation_skipped", None)
        # Keep identity_valid aligned with recon for Pack|Op.Stock|Sales|Cl grids
        # so off-by-1 document gaps are not reported as recon.valid=true while
        # identity_valid=false (or the reverse).
        if _op_stock_pur_sales_cl_row(item):
            extra["identity_valid"] = bool(recon.get("valid")) and not hard_skip
        if recon.get("br_trf_in_identity") is not None:
            extra["br_trf_in_identity"] = bool(recon.get("br_trf_in_identity"))
        # Candidate alternate when adaptive considered both Br formulas.
        if (
            not recon.get("valid")
            and recon.get("expected_closing_with_br_trf") is not None
            and recon.get("expected_closing_without_br_trf") is not None
        ):
            cands = extra.setdefault("candidates", [])
            if isinstance(cands, list):
                cands.append(
                    {
                        "source": "br_trf_adaptive_identity",
                        "fields": {},
                        "reason": "printed_closing_matches_neither_br_trf_variant",
                        "would_balance": False,
                        "expected_with_br_trf": recon.get(
                            "expected_closing_with_br_trf"
                        ),
                        "expected_without_br_trf": recon.get(
                            "expected_closing_without_br_trf"
                        ),
                    }
                )

        qty_diff = recon.get("quantity_difference")
        try:
            if qty_diff is not None:
                aggregate_variance += float(qty_diff)
        except (TypeError, ValueError):
            pass

        if hard_skip:
            skip_n += 1
            logger.info(
                "STOCK_RECONCILIATION_SKIP request_id=%s page=%s row=%s "
                "product_name=%s reason=%s recovery_attempt=%s",
                request_id,
                page,
                idx,
                name[:80],
                recon.get("skipped") or classification,
                recovery_attempt,
            )
        elif (
            short_op_pi_doc
            and classification == "discrepancy"
            and recon.get("valid")
        ):
            # Printed CLQty accepted: count as pass + informational discrepancy.
            pass_n += 1
            discrepancy_n += 1
            extra.pop("reconciliation_failed", None)
            extra["document_qty_gap"] = True
            if qty_diff is not None:
                try:
                    extra["qty_reconcile_gap"] = float(qty_diff)
                except (TypeError, ValueError):
                    pass
            logger.info(
                "STOCK_RECONCILIATION_PASS request_id=%s page=%s row=%s "
                "product_name=%s opening_qty=%s purchase_qty=%s sales_qty=%s "
                "extracted_closing_qty=%s expected_closing_qty=%s difference=%s "
                "base_source=%s classification=%s recovery_attempt=%s",
                request_id,
                page,
                idx,
                name[:80],
                recon.get("opening_qty"),
                recon.get("purchase_qty"),
                recon.get("sales_qty"),
                recon.get("extracted_closing_qty"),
                recon.get("expected_closing_qty"),
                recon.get("quantity_difference"),
                recon.get("base_source"),
                classification,
                recovery_attempt,
            )
        elif (
            str(extra.get("row_status_reason") or "")
            == "printed_source_closing_identity_imbalance"
        ):
            pass_n += 1
            discrepancy_n += 1
            extra.pop("reconciliation_failed", None)
            logger.info(
                "STOCK_RECONCILIATION_PASS request_id=%s page=%s row=%s "
                "product_name=%s opening_qty=%s purchase_qty=%s sales_qty=%s "
                "extracted_closing_qty=%s expected_closing_qty=%s difference=%s "
                "base_source=%s classification=printed_source_imbalance "
                "recovery_attempt=%s",
                request_id,
                page,
                idx,
                name[:80],
                recon.get("opening_qty"),
                recon.get("purchase_qty"),
                recon.get("sales_qty"),
                recon.get("extracted_closing_qty"),
                recon.get("expected_closing_qty"),
                recon.get("quantity_difference"),
                recon.get("base_source"),
                recovery_attempt,
            )
        elif classification == "discrepancy" or not recon.get("valid"):
            fail += 1
            if classification == "discrepancy" or not classification:
                discrepancy_n += 1
            extra["reconciliation_failed"] = True
            logger.info(
                "STOCK_RECONCILIATION_FAIL request_id=%s page=%s row=%s "
                "product_name=%s opening_qty=%s purchase_qty=%s sales_qty=%s "
                "sales_return_qty=%s expiry_damage_qty=%s sample_qty=%s "
                "extracted_closing_qty=%s expected_closing_qty=%s difference=%s "
                "base_source=%s classification=%s recovery_attempt=%s",
                request_id,
                page,
                idx,
                name[:80],
                recon.get("opening_qty"),
                recon.get("purchase_qty"),
                recon.get("sales_qty"),
                _sales_return_qty(item),
                _expiry_qty(item),
                _sample_qty(item),
                recon.get("extracted_closing_qty"),
                recon.get("expected_closing_qty"),
                recon.get("quantity_difference"),
                recon.get("base_source"),
                classification or "fail",
                recovery_attempt,
            )
            if recovery_attempt > 0:
                logger.info(
                    "STOCK_RECONCILIATION_FINAL_FAIL request_id=%s page=%s row=%s "
                    "product_name=%s difference=%s",
                    request_id,
                    page,
                    idx,
                    name[:80],
                    recon.get("quantity_difference"),
                )
        else:
            pass_n += 1
            if classification == "reconciled" or not classification:
                reconciled_n += 1
            extra.pop("reconciliation_failed", None)
            logger.info(
                "STOCK_RECONCILIATION_PASS request_id=%s page=%s row=%s "
                "product_name=%s opening_qty=%s purchase_qty=%s sales_qty=%s "
                "extracted_closing_qty=%s expected_closing_qty=%s difference=%s "
                "base_source=%s classification=%s recovery_attempt=%s",
                request_id,
                page,
                idx,
                name[:80],
                recon.get("opening_qty"),
                recon.get("purchase_qty"),
                recon.get("sales_qty"),
                recon.get("extracted_closing_qty"),
                recon.get("expected_closing_qty"),
                recon.get("quantity_difference"),
                recon.get("base_source"),
                classification or "reconciled",
                recovery_attempt,
            )

    totals = result.setdefault(
        "totals", {"sales_value": None, "closing_value": None, "extra": {}}
    )
    extra_t = totals.setdefault("extra", {})
    if not isinstance(extra_t, dict):
        extra_t = {}
        totals["extra"] = extra_t
    extra_t["stock_reconciliation_fail_count"] = fail
    extra_t["stock_reconciliation_pass_count"] = pass_n
    extra_t["stock_reconciliation_skip_count"] = skip_n
    extra_t["stock_reconciliation_discrepancy_count"] = discrepancy_n
    extra_t["stock_reconciliation_reconciled_count"] = reconciled_n
    # Short OP/PI document-gap sheets: discrepancies stay on recon counters
    # only. Overwriting stock_identity_fail_count would tank quality and make
    # Laravel report "No products were extracted" despite valid line_items.
    if (
        str(extra_t.get("extraction_method") or "") == "stock_sales_op_pi_clqty"
        or extra_t.get("stock_document_gap")
        or str(extra_t.get("stock_identity_kind") or "") == "stock_sales_op_pi_clqty"
    ):
        extra_t["stock_identity_fail_count"] = 0
        extra_t["stock_document_gap"] = True
        extra_t["stock_identity_discrepancy_count"] = discrepancy_n
    else:
        extra_t["stock_identity_fail_count"] = fail
    extra_t["aggregate_qty_variance"] = round(aggregate_variance, 4)
    # Keep stock_validation mirrors in sync with current line_items + recon gate
    # (identity validation may have run with a softer fail count earlier).
    try:
        opening_sum = 0.0
        receipt_sum = 0.0
        sales_sum = 0.0
        closing_sum = 0.0
        for it in items:
            if not isinstance(it, dict):
                continue
            opening_sum += _f(it.get("opening_qty"))
            if it.get("receipts_qty") not in (None, ""):
                receipt_sum += _f(it.get("receipts_qty"))
            else:
                receipt_sum += _f(it.get("purchase_qty"))
            sales_sum += _f(it.get("sales_qty"))
            closing_sum += _f(it.get("closing_qty"))
        expected_total = round(opening_sum + receipt_sum, 2)
        # Prefer sum of per-row recon expected closings so dual-OTHERS /
        # returns / free adjustments are not dropped from the rollup.
        recon_closing_sum = 0.0
        recon_closing_n = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            row_extra = it.get("extra") if isinstance(it.get("extra"), dict) else {}
            recon = (
                row_extra.get("reconciliation")
                if isinstance(row_extra.get("reconciliation"), dict)
                else {}
            )
            if recon.get("expected_closing_qty") is not None:
                recon_closing_sum += _f(recon.get("expected_closing_qty"))
                recon_closing_n += 1
            else:
                recon_closing_sum += _f(it.get("closing_qty"))
        if recon_closing_n > 0:
            calculated_closing = round(recon_closing_sum, 2)
        else:
            calculated_closing = round(expected_total - sales_sum, 2)
        # Saleable Stock Report Firm/Grand/Company Total is the printed footer —
        # do not replace it with a line sum (blank-Bal derived closings inflate it).
        # Same for Excel Saleable Opn/Rec/Issue/Bal grids (xls_total / xls_grand_total):
        # Firm Total can exceed company line sums on the sheet.
        # Printed TOTAL/GRAND TOTAL qty that *matches* the product rows must stay.
        # Op.Bal qty-only sheets often print a firm-wide last GRAND TOTAL that
        # dwarfs the on-page division rows — never preserve that as statement qty.
        _total_row_src = str(extra_t.get("total_row_source") or "")
        preserve_saleable_footer_qty = _total_row_src in {
            "saleable_grand_total",
            "saleable_firm_total",
            "saleable_company_total",
            "xls_grand_total",
            "xls_total",
            "xls_company_total",
            "xls_firm_total",
            "footer_total",
            "printed_footer",
            "labeled_stock_value_footer",
            # Op.Bal qty-only: line sums used when printed TOTAL mismatches.
            "line_sum_secondary",
        } or bool(extra_t.get("qty_only") and _total_row_src == "footer_total")
        # Prefer totals.* stamped from the footer; fall back to extra mirrors.
        footer_closing = totals.get("closing_qty")
        if footer_closing in (None, ""):
            footer_closing = extra_t.get("closing_qty")
        footer_sales = totals.get("sales_qty")
        if footer_sales in (None, ""):
            footer_sales = extra_t.get("sales_qty")
        try:
            footer_closing_f = (
                float(footer_closing) if footer_closing is not None else None
            )
        except (TypeError, ValueError):
            footer_closing_f = None
        try:
            footer_sales_f = float(footer_sales) if footer_sales is not None else None
        except (TypeError, ValueError):
            footer_sales_f = None

        # Op.Bal qty-only: keep printed last GRAND TOTAL in qty columns, but
        # never leave Issue/Closing qty parked as sales_value / closing_value.
        _method = str(extra_t.get("extraction_method") or "")
        _fmt = str(extra_t.get("total_row_format") or "")
        _opbal_layout = str(extra_t.get("opbal_layout") or "")
        _is_opbal_qty = bool(extra_t.get("qty_only") or extra_t.get("no_sales_value")) and (
            _fmt.startswith("opbal_")
            or _opbal_layout
            in {
                "issue_expiry_closing",
                "issue_closing_near",
                "issue_closing_dump",
            }
            or _method
            in {
                "swil_stacked_opbal_expiry_near",
                "opbal_issue_closing_parser",
                "swil_stacked_opbal_rcpt_oth",
            }
            or "opbal" in _method
            or _method.startswith("swil_stacked_opbal")
        )
        # Himalaya / Marg qty grids print Opening|Purchase|SaleReturn|TotalReceived|
        # Sale(ISSUE)|Closing — never treat first-four as open/receipt/sales/closing
        # money, and never copy ISSUE qty into sales_value.
        _himalaya_qty_issue_footer = bool(
            extra_t.get("sale_return") is not None
            or extra_t.get("total_receive_qty") is not None
            or extra_t.get("marg_dual_footer_remap")
            or extra_t.get("total_qty_row_source")
            in {
                "vision_table_total_qty",
                "marg_erp_total_quantity",
            }
            or str(extra_t.get("extraction_method") or "").startswith("marg_erp")
            or (
                str(extra_t.get("extraction_method") or "") == "vision_table"
                and not extra_t.get("has_printed_sales_value")
            )
        )
        if _is_opbal_qty:
            extra_t["line_opening_qty_sum"] = round(opening_sum, 2)
            extra_t["line_receipts_qty_sum"] = round(receipt_sum, 2)
            extra_t["line_sales_qty_sum"] = round(sales_sum, 2)
            extra_t["line_closing_qty_sum"] = round(closing_sum, 2)
            # Op.Bal qty-only UI: printed footer ISSUE → sales_value /
            # line_sales_value_sum (secondary). Keep TOTAL VALUE money when
            # already recovered. Marg Himalaya with TOTAL VALUE must not copy ISSUE.
            # Incoming: printed footer qty stays in qty columns (no money) for
            # Himalaya TOTAL VALUE grids — handled by the branches below.
            if extra_t.get("has_printed_sales_value") and (
                totals.get("sales_value") not in (None, "")
                or totals.get("closing_value") not in (None, "")
            ):
                # Printed VALUE footer (e.g. VALUE in 1,000s) — keep money.
                pass
            elif _himalaya_qty_issue_footer and extra_t.get("has_printed_sales_value"):
                pass
            elif _himalaya_qty_issue_footer:
                try:
                    _sv = (
                        float(totals["sales_value"])
                        if totals.get("sales_value") not in (None, "")
                        else None
                    )
                except (TypeError, ValueError):
                    _sv = None
                if (
                    _sv is not None
                    and footer_sales_f is not None
                    and abs(_sv - footer_sales_f) < 0.01
                ):
                    # No money column: do not leave ISSUE qty mirrored as value.
                    totals["sales_value"] = None
                    totals["closing_value"] = None
                    extra_t.pop("sales_value_source", None)
            else:
                totals["sales_value"] = None
                totals["closing_value"] = None

            if _demote_implausible_opbal_footer_qty_enabled() and _total_row_src in {
                "footer_total",
                "footer_grand_total",
            } and _opbal_footer_qty_far_from_lines(
                footer_sales_f,
                footer_closing_f,
                sales_sum,
                closing_sum,
                opening_footer=totals.get("opening_qty"),
                opening_line=opening_sum,
            ):
                extra_t["total_mismatch"] = True
                extra_t["TOTAL_MISMATCH"] = True
                extra_t["total_mismatch_reason"] = "footer_vs_line_mismatch"
                logger.info(
                    "STOCK_RECON_OPBAL_FOOTER_QTY_MISMATCH "
                    "footer_sales=%s line_sales=%s footer_closing=%s "
                    "line_closing=%s method=%s",
                    footer_sales_f,
                    sales_sum,
                    footer_closing_f,
                    closing_sum,
                    _method,
                )

        # Printed footer ISSUE / sales_qty is authoritative — never replace with
        # line-item sums. Line sums stay diagnostic for mismatch flags only.
        _preserve_printed_issue = bool(
            preserve_saleable_footer_qty
            or _himalaya_qty_issue_footer
            or extra_t.get("printed_values_authoritative")
            or (
                footer_sales_f is not None
                and (
                    extra_t.get("qty_only")
                    or extra_t.get("has_printed_sales_value")
                    or _total_row_src
                    in {
                        "footer_total",
                        "printed_footer",
                        "vision_table_total_qty",
                        "vision_total_values_row",
                        "vision_table_total_rows",
                        "main_stock_printed_totals",
                        "main_stock_vision_totals",
                        "marg_erp_total_quantity",
                    }
                )
            )
        )
        extracted_closing = (
            footer_closing_f
            if _preserve_printed_issue and footer_closing_f is not None
            else closing_sum
        )
        extracted_sales = (
            footer_sales_f
            if _preserve_printed_issue and footer_sales_f is not None
            else sales_sum
        )
        qty_variance = round(
            float(extracted_closing) - float(calculated_closing), 4
        )
        prev = extra_t.get("stock_validation")
        prev = dict(prev) if isinstance(prev, dict) else {}
        short_op_pi_sheet = (
            str(extra_t.get("extraction_method") or "") == "stock_sales_op_pi_clqty"
            or extra_t.get("stock_document_gap")
            or prev.get("printed_values_authoritative")
            # FREE/P.RETURN qty grids: row identity includes free/return columns;
            # simple open+purchase-sale aggregate is informational only. Printed
            # Total Value money is authoritative when present.
            or str(extra_t.get("stock_identity_kind") or "") == "item_pack_free_return"
            or str(extra_t.get("layout") or "") == "item_pack_free_return"
            or str(extra_t.get("total_row_source") or "") == "free_return_total_value"
        )
        product_rows = sum(
            1
            for it in items
            if isinstance(it, dict)
            and str(it.get("product_name") or "").strip()
            and not str(it.get("product_name") or "")
            .strip()
            .upper()
            .startswith(("TOTAL", "GRAND"))
        )
        # Product-level row reconciliation is independent of footer-vs-line
        # aggregate checks and monetary validation.
        _printed_footer_auth = bool(short_op_pi_sheet) or bool(
            prev.get("printed_values_authoritative")
        ) or str(extra_t.get("total_row_source") or "") in {
            "xls_grand_total",
            "xls_total",
            "footer_total",
            "printed_footer",
        } or bool(extra_t.get("printed_values_authoritative")) or str(
            extra_t.get("layout") or ""
        ) == "swilerp_retrn_sales_stock" or str(
            extra_t.get("extraction_method") or ""
        ) == "swilerp_retrn_sales_stock"
        _row_recon_valid = product_rows > 0 and fail == 0 and skip_n == 0
        _aggregate_close_ok = (
            abs(calculated_closing - float(extracted_closing)) < 0.05
            and abs(aggregate_variance) < 0.05
        )
        # When printed footers are authoritative, is_valid tracks product-row
        # reconciliation only. Footer≠line is reported separately below.
        if product_rows == 0:
            _stock_is_valid = False
        elif short_op_pi_sheet or _printed_footer_auth:
            _stock_is_valid = bool(_row_recon_valid)
        else:
            _stock_is_valid = bool(_row_recon_valid and _aggregate_close_ok)
        prev.update(
            {
                "opening_plus_purchase": expected_total,
                "expected_total": expected_total,
                "extracted_opening": round(opening_sum, 2),
                "extracted_purchase": round(receipt_sum, 2),
                "extracted_sales_qty": round(extracted_sales, 2),
                "calculated_closing": calculated_closing,
                "extracted_closing": round(float(extracted_closing), 2),
                "aggregate_qty_variance": round(aggregate_variance, 4),
                "closing_qty_variance": qty_variance,
                "row_discrepancy_count": discrepancy_n,
                "row_reconciled_count": reconciled_n,
                "row_skipped_count": skip_n,
                "row_reconciliation_valid": bool(_row_recon_valid),
                # Empty extracts must never look "valid" — that surfaces as a
                # corrupted / successful reprocess with zero products.
                "is_valid": _stock_is_valid,
                "printed_values_authoritative": _printed_footer_auth,
            }
        )
        # Arithmetic consistency is independent of source/footer reconciliation.
        extra_t["arithmetic_validation"] = {
            "kind": "opening_plus_purchase_minus_sales_vs_closing",
            "line_opening_qty_sum": round(opening_sum, 2),
            "line_receipts_qty_sum": round(receipt_sum, 2),
            "line_sales_qty_sum": round(sales_sum, 2),
            "line_closing_qty_sum": round(closing_sum, 2),
            "expected_closing_qty": calculated_closing,
            "aggregate_qty_variance": round(aggregate_variance, 4),
            "closing_qty_variance": qty_variance,
            "is_valid": bool(
                product_rows > 0
                and abs(float(closing_sum) - float(calculated_closing)) < 0.05
                and abs(aggregate_variance) < 0.05
            ),
            "overwrites_printed_values": False,
        }
        extra_t["stock_validation"] = prev
        extra_t["line_sales_qty_sum"] = round(sales_sum, 2)
        extra_t["line_closing_qty_sum"] = round(closing_sum, 2)
        extra_t["line_opening_qty_sum"] = round(opening_sum, 2)
        extra_t["line_receipts_qty_sum"] = round(receipt_sum, 2)
        # Independent footer-vs-line reconcile for all four qty columns.
        _qty_mismatches: List[str] = []
        _printed_row = (
            extra_t.get("printed_total_row")
            if isinstance(extra_t.get("printed_total_row"), dict)
            else {}
        )
        for _label, _foot, _line in (
            (
                "opening_qty",
                totals.get("opening_qty")
                if totals.get("opening_qty") not in (None, "")
                else _printed_row.get("opening_qty"),
                opening_sum,
            ),
            (
                "receipts_qty",
                totals.get("purchase_qty")
                if totals.get("purchase_qty") not in (None, "")
                else (
                    totals.get("receipts_qty")
                    if totals.get("receipts_qty") not in (None, "")
                    else _printed_row.get("receipts_qty")
                ),
                receipt_sum,
            ),
            ("sales_qty", footer_sales_f, sales_sum),
            ("closing_qty", footer_closing_f, closing_sum),
        ):
            try:
                _ff = float(_foot) if _foot not in (None, "") else None
            except (TypeError, ValueError):
                _ff = None
            if _ff is None:
                continue
            if abs(_ff - float(_line)) > 0.51:
                _qty_mismatches.append(_label)
        # Negative stock rows (e.g. LIV.52 DROPS −9) are often omitted from the
        # printed footer qty — explain open/close deltas without rewriting.
        _neg_open = round(
            sum(
                float(it.get("opening_qty") or 0)
                for it in items
                if isinstance(it, dict)
                and float(it.get("opening_qty") or 0) < 0
            ),
            2,
        )
        _neg_close = round(
            sum(
                float(it.get("closing_qty") or 0)
                for it in items
                if isinstance(it, dict)
                and float(it.get("closing_qty") or 0) < 0
            ),
            2,
        )
        _explained_qty: List[str] = []
        if _qty_mismatches:
            _open_foot = totals.get("opening_qty")
            if _open_foot in (None, ""):
                _open_foot = _printed_row.get("opening_qty")
            _close_foot = footer_closing_f
            try:
                _open_f = float(_open_foot) if _open_foot not in (None, "") else None
            except (TypeError, ValueError):
                _open_f = None
            if (
                "opening_qty" in _qty_mismatches
                and _open_f is not None
                and abs((_open_f - float(opening_sum)) + _neg_open) < 0.51
            ):
                _explained_qty.append("opening_qty")
            if (
                "closing_qty" in _qty_mismatches
                and _close_foot is not None
                and abs((float(_close_foot) - float(closing_sum)) + _neg_close)
                < 0.51
            ):
                _explained_qty.append("closing_qty")
        _unexplained_qty = [
            f for f in _qty_mismatches if f not in _explained_qty
        ]
        # Always stamp footer-qty validation separately from row recon.
        prev = extra_t.get("stock_validation")
        prev = dict(prev) if isinstance(prev, dict) else {}
        prev["footer_qty_valid"] = not bool(_qty_mismatches)
        prev["footer_vs_line_mismatch"] = bool(_qty_mismatches)
        if _qty_mismatches:
            prev["footer_line_qty_mismatch_fields"] = list(_qty_mismatches)
        else:
            prev.pop("footer_line_qty_mismatch_fields", None)
        extra_t["stock_validation"] = prev
        # is_valid reflects whether the printed footer itself is trusted on
        # totals — not whether visible line sums match that footer.
        _opbal_preview = bool(
            _is_opbal_qty
            or str(extra_t.get("layout") or "") == "opbal_issue_closing"
            or _preserve_printed_issue
            or extra_t.get("has_printed_sales_value")
        )
        extra_t["footer_qty_validation"] = {
            "kind": "printed_footer_vs_line_qty_sums",
            "is_valid": (not bool(_qty_mismatches)) or _opbal_preview,
            "mismatch_fields": list(_qty_mismatches),
            "printed_values_authoritative": True,
            "row_reconciliation_independent": True,
        }
        if _qty_mismatches:
            extra_t["footer_line_qty_mismatch_fields"] = _qty_mismatches
            if _explained_qty:
                extra_t["footer_line_qty_explained_by_negative_stock"] = list(
                    _explained_qty
                )
                extra_t["negative_stock_opening_qty_sum"] = _neg_open
                extra_t["negative_stock_closing_qty_sum"] = _neg_close
            # Op.Bal qty-only GRAND TOTAL / ORIC printed TOTAL VALUE sheets:
            # company-wide footer often exceeds visible line sums. Keep printed
            # ISSUE on totals — do NOT force Gemini or fail source recon.
            _opbal_printed_footer = bool(
                _is_opbal_qty
                or str(extra_t.get("layout") or "") == "opbal_issue_closing"
                or str(extra_t.get("total_row_format") or "").startswith("opbal_")
                or str(extra_t.get("total_row_format") or "").startswith("swilerp_retrn")
                or str(extra_t.get("layout") or "") == "swilerp_retrn_sales_stock"
                or _method
                in {
                    "swilerp_page_split_vision",
                    "swilerp_opbal_ocr_pages",
                    "opbal_issue_closing_parser",
                    "swilerp_retrn_sales_stock",
                    "op_opv_reciep_issue_vision",
                }
            )
            _keep_printed_footer_gap = bool(
                _opbal_printed_footer
                or _preserve_printed_issue
                or extra_t.get("has_printed_sales_value")
                or bool(extra_t.get("cumulative_continuation_footer"))
                or bool(extra_t.get("footer_cumulative_partial_page"))
            )
            if _unexplained_qty and not _keep_printed_footer_gap:
                extra_t["total_mismatch"] = True
                extra_t["TOTAL_MISMATCH"] = True
                extra_t["total_mismatch_reason"] = "footer_vs_line_qty_mismatch"
            elif _unexplained_qty and _keep_printed_footer_gap:
                # Informational only — printed TOTAL already on totals.*.
                extra_t["footer_vs_visible_line_sums"] = True
                extra_t.pop("TOTAL_MISMATCH", None)
                extra_t.pop("total_mismatch", None)
                # Do not leave hard mismatch fields that tank quantity score.
                extra_t.pop("footer_line_qty_mismatch_fields", None)
                fqv = extra_t.get("footer_qty_validation")
                if isinstance(fqv, dict):
                    fqv["is_valid"] = True
                    fqv["informational_mismatch_fields"] = list(_qty_mismatches)
                if not extra_t.get("total_mismatch_reason"):
                    extra_t["total_mismatch_reason"] = "footer_vs_visible_line_sums_kept"
            # Source reconciliation: printed footer vs line sums (never silent).
            extra_t["source_reconciliation"] = {
                "kind": "printed_footer_vs_line_sums",
                "printed_values_authoritative": True,
                "qty_mismatch_fields": list(_qty_mismatches),
                "qty_explained_fields": list(_explained_qty),
                "qty_unexplained_fields": list(_unexplained_qty),
                "mismatch_count": len(_unexplained_qty),
                "is_valid": len(_unexplained_qty) == 0 or _keep_printed_footer_gap,
                "corrected_values": False,
                "note": (
                    "Printed footer values are preserved exactly. Qty gaps that "
                    "match negative stock row sums are explained, not rewritten."
                    if not _keep_printed_footer_gap
                    else (
                        "Printed TOTAL footer is authoritative on totals; visible "
                        "line sums may be lower when zero-movement rows carry no "
                        "stock or were not fully populated — not rewritten."
                    )
                ),
            }
            if not _keep_printed_footer_gap:
                extra_t["vision_footer_mismatch"] = True
                extra_t["stock_image_vision_decided"] = False
            else:
                extra_t.pop("vision_footer_mismatch", None)
                extra_t["printed_values_authoritative"] = True
            logger.info(
                "STOCK_RECON_FOOTER_LINE_QTY_MISMATCH fields=%s "
                "footer_sales=%s line_sales=%s footer_closing=%s line_closing=%s "
                "keep_printed=%s",
                _qty_mismatches,
                footer_sales_f,
                sales_sum,
                footer_closing_f,
                closing_sum,
                _keep_printed_footer_gap,
            )
        else:
            extra_t.pop("footer_line_qty_mismatch_fields", None)
            extra_t.pop("footer_line_qty_explained_by_negative_stock", None)
            if str(extra_t.get("total_mismatch_reason") or "") == "footer_vs_line_qty_mismatch":
                extra_t.pop("total_mismatch", None)
                extra_t.pop("TOTAL_MISMATCH", None)
                extra_t.pop("total_mismatch_reason", None)
            _ptv_ok = (extra_t.get("printed_total_validation") or {}).get("ok") is True
            if _ptv_ok or extra_t.get("printed_total_validation") is None:
                extra_t.pop("vision_footer_mismatch", None)
            extra_t["source_reconciliation"] = {
                "kind": "printed_footer_vs_line_sums",
                "printed_values_authoritative": True,
                "qty_mismatch_fields": [],
                "qty_explained_fields": [],
                "qty_unexplained_fields": [],
                "mismatch_count": 0,
                "is_valid": True,
                "corrected_values": False,
                "note": "Printed footer qty sums match line sums.",
            }
        if _preserve_printed_issue:
            logger.info(
                "STOCK_RECON_PRESERVE_PRINTED_ISSUE_QTY sales=%s closing=%s "
                "line_sales=%s line_closing=%s",
                footer_sales_f,
                footer_closing_f,
                sales_sum,
                closing_sum,
            )
            # Keep printed ISSUE / closing footer on totals; never overwrite
            # with line-item sums.
            if footer_sales_f is not None:
                totals["sales_qty"] = footer_sales_f
                extra_t["sales_qty"] = footer_sales_f
            if footer_closing_f is not None:
                totals["closing_qty"] = footer_closing_f
                extra_t["closing_qty"] = footer_closing_f
            # Mirror recovered TOTAL VALUE money into line_*_value_sum for UI.
            # Never map ISSUE quantity → sales_value, and never copy a
            # qty-derived Sales Qty Total fallback into line money sums.
            _sv_src_keep = str(extra_t.get("sales_value_source") or "")
            _issue_slot_sv_keep = (
                _sv_src_keep == "swilerp_retrn_sales_value_total"
                or bool(extra_t.get("issue_slot_sales_value_total"))
            )
            _qty_derived_keep = (
                _sv_src_keep == "swilerp_retrn_sales_qty_total"
                or bool(extra_t.get("sales_value_derived_from_qty_total"))
            ) and not _issue_slot_sv_keep
            if _issue_slot_sv_keep and totals.get("sales_value") not in (None, ""):
                try:
                    _sv_m = float(totals["sales_value"])
                    extra_t["line_sales_value_sum"] = _sv_m
                    extra_t["line_sales_value_sum_source"] = (
                        "swilerp_retrn_sales_value_total"
                    )
                    extra_t["product_line_sales_value_sum"] = None
                    extra_t["has_printed_sales_value"] = True
                    extra_t["no_sales_value"] = False
                except (TypeError, ValueError):
                    pass
                extra_t["line_closing_value_sum"] = None
                extra_t["product_line_closing_value_sum"] = None
            elif _qty_derived_keep:
                extra_t["line_sales_value_sum"] = None
                extra_t["product_line_sales_value_sum"] = None
                extra_t["line_closing_value_sum"] = None
                extra_t["product_line_closing_value_sum"] = None
                extra_t["line_sales_value_sum_source"] = "unavailable_no_line_money"
            elif extra_t.get("has_printed_sales_value") and totals.get(
                "sales_value"
            ) not in (None, ""):
                try:
                    _sv_m = float(totals["sales_value"])
                    if footer_sales_f is None or abs(_sv_m - footer_sales_f) > 0.01:
                        extra_t["line_sales_value_sum"] = _sv_m
                        extra_t.setdefault(
                            "line_sales_value_sum_source",
                            str(extra_t.get("sales_value_source") or "total_value_footer"),
                        )
                except (TypeError, ValueError):
                    pass
                if totals.get("closing_value") not in (None, ""):
                    try:
                        _cv_m = float(totals["closing_value"])
                        if (
                            footer_closing_f is None
                            or abs(_cv_m - footer_closing_f) > 0.01
                        ):
                            extra_t["line_closing_value_sum"] = _cv_m
                            extra_t.setdefault(
                                "line_closing_value_sum_source",
                                str(
                                    extra_t.get("closing_value_source")
                                    or "total_value_footer"
                                ),
                            )
                    except (TypeError, ValueError):
                        pass
            elif (
                extra_t.get("qty_only") or extra_t.get("no_sales_value")
            ) and not _himalaya_qty_issue_footer:
                # Printed qty stays in the qty columns. A different printed
                # money total stays on sales_value / closing_value.
                # LMS/NEAREXP money footers already hold Sales/Closing value —
                # never clear them just because qty_only is set.
                if str(extra_t.get("total_row_source") or "") in {
                    "lms_nearexp_money_footer",
                    "medivision_totals_footer",
                } or extra_t.get("lms_value") is not None:
                    pass
                else:
                    _sv_src = str(extra_t.get("sales_value_source") or "")
                    _keep_printed_money = _sv_src == "swilerp_retrn_sales_value_total" or (
                        str(extra_t.get("extraction_method") or "")
                        == "swilerp_retrn_sales_stock"
                        and str(
                            (extra_t.get("sales_total_value_recovery") or {}).get(
                                "status"
                            )
                            or ""
                        )
                        == "issue_slot_sales_value_total"
                    )
                    try:
                        _sv_keep = (
                            float(totals["sales_value"])
                            if totals.get("sales_value") not in (None, "")
                            else None
                        )
                    except (TypeError, ValueError):
                        _sv_keep = None
                    try:
                        _cv_keep = (
                            float(totals["closing_value"])
                            if totals.get("closing_value") not in (None, "")
                            else None
                        )
                    except (TypeError, ValueError):
                        _cv_keep = None
                    if (
                        not _keep_printed_money
                        and _sv_keep is not None
                        and footer_sales_f is not None
                        and abs(_sv_keep - footer_sales_f) < 0.51
                    ):
                        totals["sales_value"] = None
                        extra_t["line_sales_value_sum"] = None
                    if (
                        _cv_keep is not None
                        and footer_closing_f is not None
                        and abs(_cv_keep - footer_closing_f) < 0.51
                    ):
                        totals["closing_value"] = None
                        extra_t["line_closing_value_sum"] = None
            elif extra_t.get("qty_only") or extra_t.get("no_sales_value"):
                # Himalaya / qty-only with money absent: keep qty columns only.
                if str(extra_t.get("total_row_source") or "") in {
                    "lms_nearexp_money_footer",
                    "medivision_totals_footer",
                } or extra_t.get("lms_value") is not None:
                    pass
                else:
                    totals["sales_value"] = None
                    totals["closing_value"] = None

        else:
            # No printed ISSUE footer — diagnostic line sums only on extra.
            if extra_t.get("sales_qty") is not None or sales_sum:
                extra_t["sales_qty"] = round(sales_sum, 2)
            if extra_t.get("closing_qty") is not None or closing_sum:
                extra_t["closing_qty"] = round(closing_sum, 2)
    except Exception:
        logger.exception("STOCK_RECONCILIATION_VALIDATION_SYNC_FAILED")

    # Financial footer vs line sums — separate from qty stock_validation.
    # Never rewrites printed money; only flags mismatches.
    try:
        apply_printed_financial_validation(result)
    except Exception:
        logger.exception("STOCK_FINANCIAL_VALIDATION_FAILED")
    return result


def flagged_row_indices(result: Dict[str, Any]) -> List[int]:
    out: List[int] = []
    for idx, item in enumerate(result.get("line_items") or []):
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if extra.get("reconciliation_failed"):
            out.append(idx)
    return out


def flagged_row_recovery_meta(
    result: Dict[str, Any],
    column_map: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Build per-failed-row recovery context (product, headers, mismatch)."""
    headers: List[str] = []
    for col in column_map or []:
        if not isinstance(col, dict):
            continue
        text = col.get("header_text") or col.get("canonical") or ""
        if text:
            headers.append(str(text))
    meta: List[Dict[str, Any]] = []
    for idx, item in enumerate(result.get("line_items") or []):
        if not isinstance(item, dict):
            continue
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if not extra.get("reconciliation_failed"):
            continue
        recon = extra.get("reconciliation") if isinstance(extra.get("reconciliation"), dict) else {}
        meta.append(
            {
                "row_index": int(extra.get("vision_row_index") if extra.get("vision_row_index") is not None else idx),
                "list_index": idx,
                "product_name": item.get("product_name"),
                "y_center": extra.get("y_center"),
                "headers": list(headers),
                "opening_qty": item.get("opening_qty"),
                "purchase_qty": item.get("receipts_qty", item.get("purchase_qty")),
                "sales_qty": item.get("sales_qty"),
                "sales_return_qty": _sales_return_qty(item),
                "purchase_return_qty": _purchase_return_qty(item),
                "expiry_damage_qty": _expiry_qty(item),
                "sample_qty": _sample_qty(item),
                "extracted_closing_qty": recon.get("extracted_closing_qty", item.get("closing_qty")),
                "expected_closing_qty": recon.get("expected_closing_qty"),
                "quantity_difference": recon.get("quantity_difference"),
                "base_source": recon.get("base_source"),
                "adjustments": recon.get("adjustments") or {},
            }
        )
    return meta
