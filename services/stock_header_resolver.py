"""Shared header-to-canonical-field resolver (Phase 2a).

Pure module: no I/O, not wired into existing readers yet.
Alias tables are copied/merged from existing parsers; those tables are untouched.
"""

from __future__ import annotations

import logging
import os
import re
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

CANONICAL_FIELDS = (
    "product_name",
    "product_code",
    "pack",
    "batch",
    "rate",
    "lms",
    "opening_qty",
    "opening_value",
    "purchase_qty",
    "purchase_value",
    "free_in_qty",
    "sales_qty",
    "sales_value",
    "free_out_qty",
    "sales_return_qty",
    "purchase_return_qty",
    "expiry_damage_qty",
    "other_outward_qty",
    "total_qty",
    "closing_qty",
    "closing_value",
    "dump_qty",
    "order_qty",
    "ignore",
)

# Short aliases must match a whole token, never a substring.
_SHORT_TOKEN_ALIASES = frozenset(
    {
        "op",
        "in",
        "out",
        "sr",
        "cb",
        "rec",
        "sl",
        "pi",
        "dn",
        "cn",
        "tot",
        "code",
        "sku",
        "pq",
        "sq",
        "stk",
        "jan",
        "feb",
        "mar",
        "apr",
        "may",
        "jun",
        "jul",
        "aug",
        "sep",
        "oct",
        "nov",
        "dec",
        "she",
    }
)

# Group aliases (normalised phrases). Mapping is to a group, then qty/value
# and free direction are resolved with context.
ALIASES: Dict[str, List[str]] = {
    "product_name": [
        "product name",
        "product",
        "item",
        "item name",
        "tem name",  # OCR of "Item Name" with leading I dropped
        "item description",
        "product description",
        "product desc",
        "particulars",
        "particular",
        "medicine name",
        "drug name",
        "mat name",
        "material name",
        "material",
        "sku description",
        "sku desc",
        "description",
        "desc",
        "name",
    ],
    "product_code": [
        "code",
        "item code",
        "product code",
        "prod code",
        "sku",
        "itemcode",
        "sku code",
        "mat code",
        "material code",
        "pcode",
        "p code",
    ],
    "pack": [
        "pack",
        "packing",
        "packg",
        "packin",  # OCR split PACKIN before G joins to PACKING
        "pack size",
        "packing size",
        "size",
        "unit",
        "strength",  # Group Wise Sales Strength column
    ],
    "batch": [
        "batch",
        "batch no",
        "batch number",
        "batchno",
        "b no",
        "lot",
        "lot no",
    ],
    "rate": [
        "rate",
        "ptr",
        "pts",
        "mrp",
        "unit rate",
        "sales rate",
        "price",
        "purchase cost",
        "stock cost",
        # Secondary Rate (and OCR truncations) beat bare Mrp when both print.
        "secondary rate",
        "secondary ra",
        "secondary rat",
        "sec rate",
        "sec. rate",
    ],
    # Last-month-sale (LMS) is its own column — never opening/receipts.
    "lms": [
        "lms",
        "l m s",  # L.M.S. after dots → spaces
        "lms1",  # LMS1 | LMS pair left of OP.STK
        "lms 1",
        "lm sale",
        "lm sales",
        "last month sale",
        "last month sales",
        "last month sale qty",
        # LASTMON SALE (Receipts/Issues band sheets) — never purchase/receipts.
        "lastmon",
        "lastmon sale",
        "lastmon sales",
        "last mon",
        "last mon sale",
        "last mon sales",
        "lstsl",
        "lst sl",
        "lst sale",
        "last sl",
        # STOCK & SALES STATEMENT: AVG / LST MN / FOR MN under SALES (history).
        "lst mn",
        "lstmn",
        "for mn",
        "formn",
        "avg",
        "avg.",
        # Printed "Prev Sale" / "Previous Sale" is last-month sale, not this period.
        "prev sale",
        "prev sales",
        "prev. sale",
        "prev sls",
        "prev. sls",
        "previous sale",
        "previous sales",
        # Pack|Rate grids: Previous Last Sale | Previous Sale (both history).
        "previous last sale",
        "prev last sale",
        "previous last",
        "prev last",
        "prev. last sale",
        # Truncated OCR of Previous Last / Previous Sale (Previous La / Si / Sa).
        "previous la",
        "previous si",
        "previous sa",
        "prev la",
        "prev si",
        "prev sa",
        "previousla",
        "previoussi",
        "previoussa",
        # Previous Lz / Previous Sz history qty bands (not period opening).
        "previous lz",
        "previous sz",
        "prev lz",
        "prev sz",
        "previouslz",
        "previoussz",

        # STOCK & SALES STATEMENT: SALES band subheader LAST (history, not period sales).
        "sales last",
        "sale last",
        "last",
        # L.Sales is remapped to lms only when Cur.Sls also prints
        # (see _apply_l_sales_cur_sls_pair) so a lone L.Sales column can
        # still mean period sales via the sales alias.
        # Calendar-month history bands (Aug|Sep beside Sale) — never Op/Pur/Sale.
        "jan",
        "feb",
        "mar",
        "apr",
        "may",
        "jun",
        "jul",
        "aug",
        "sep",
        "oct",
        "nov",
        "dec",
        # MediVision Stock and Sales: WSale + prior-month Sa beside Sale.
        "wsale",
        "w sale",
        "sale w",
        "salew",
        "aug sa",
        "jul sa",
        "jun sa",
        "sep sa",
        "oct sa",
        "nov sa",
        "dec sa",
        "jan sa",
        "feb sa",
        "mar sa",
        "apr sa",
        "may sa",
        # Near-month / aged qty bands after Cl qty (never closing).
        "nm60d",
        "nm90d",
        "nm60",
        "nm90",
        "nm val",
        "nmvalue",
        "d30d",
        "d60d",
        "d90d",
        "d120d",
        "ne",
    ],
    # Descriptive / commercial columns that can sit before Opening in stock
    # statements. They must never claim movement qty semantics.
    "non_stock_qty": [
        "nrv",
        "net realisable value",
        "net realizable value",
        "age",
        "pro age",
        "product age",
        "days age",
        "stock age",
        "nonmoover",
        "non mover",
        "nonmoving",
        "non moving",
        "non-moving",
        "nonmove",
        "nonmove qty",
        "non move qty",
        "nonmoveqty",
        "flag",
        "margin",
        "margin percent",
        "margin %",
        "tax",
        "gst",
        "hsn",
        "dump",
        "dump qty",
        "dump stock",
        "dump stk",
        "dumpstk",
        "scrap",
        "scrap qty",
        "box",  # case size beside Pack / before OPSTK
        # Stock and Sales Detail: P.Sch / S.Sch are scheme markers, not free qty.
        "p sch",
        "s sch",
        "psch",
        "ssch",
        # Institutional Sale/Free (Ins Sale / Ins Free) — never period sales/free.
        "ins sale",
        "ins. sale",
        "ins sales",
        "institution sale",
        "institution sales",
        "instution sale",  # printed misspelling on some footers
        "inst sale",
        "inst sales",
        "ins free",
        "ins. free",
        "institution free",
        "inst free",
        # Shelf expiry / Sh.E beside Rate — never closing qty/value or Exp/Dmg.
        "sh e",
        "sh.e",
        "she",
        "sh exp",
        "shexp",
        "shelf exp",
        "shelf expiry",
    ],
    "opening": [
        "op",
        "opn",
        "opg",
        "opng",  # OPNG qty band (PRODUCT NAME & PACKING | RATE | OPNG …)
        # Common print typo: Opeing / Opeing Stock (missing 'n').
        "opeing",
        "opeing stock",
        "opeing stk",
        "opeing qty",
        "open",  # LstSL / Open / Recd / Sales / Close sheets
        "opening",
        "opstk",
        "op stk",
        # Period Stock and Sale Report: Op S (two printed words).
        "op s",
        # Op-St. / Op-St (qty beside its amount). "op" alone is dropped when
        # the extra token is "st", which is not in the short-alias keep set.
        "op st",
        "opst",
        "ostk",
        "o stk",  # O.Stk / O Stk (Profitmaker Stock & Sales)
        "ob",
        # O/B normalises to "o b", so the compact alias "ob" does not match.
        "o/b",
        "opbal",
        "op bal",
        "op bal qty",
        "opbal qty",
        "op.bal. qty",
        "op. bal. qty",
        "op bal. qty",
        # OpenBalQty — must beat closing "bal qty" infix inside openbalqty.
        "openbalqty",
        "open bal qty",
        "opening bal qty",
        "openbal qty",
        "opening stock",
        # HSN/SAC CODE WISE STOCK REPORT: OPENING STOCK-1 (series suffix).
        "opening stock 1",
        # Bare "STOCK-1" word box when "OPENING STOCK-1" header splits into
        # two cells — prevents the closing alias "stock" from capturing it.
        "stock 1",
        # Vision/OCR often truncates the final letter(s) of "Opening stock".
        "opening stoc",
        # MR Report: OPENING STK QTY (two-line header).
        "opening stk qty",
        "opening stk",
        "opening stock qty",
        "opening qty",
        "opening quantity",
        "op qty",
        "op.qty",
        # COMPANY STOCK STATEMENT (SR): OP_QNTY / OP-QNT.
        "op qnty",
        "op qnt",
        "op stock",
        "op.",
        "op.bal",
        "op.bal.",
        "opening bal",
        "opening balance",
        "qty opening",
        "stock opening",
        # Saleable Stock Report: Opn (Q+F).
        "opn",
        "opn q f",
        "opn (q+f)",
    ],
    "purchase": [
        "pur",
        "pq",  # Purchase Qty (whole token; must not match inside other words)
        "purc",
        "purch",
        "purchase",
        "purchases",
        # PurTot / Pur Tot — purchase total qty (OStk / PurTot / SaleTot / Qoh).
        "purtot",
        "pur tot",
        "purchase tot",
        "purchase total",
        "recd",
        "rec",
        "rec qty",
        "rec.qty",
        "recd qty",
        "rec'd qty",
        "receipt qty",
        "rcpt qty",
        "rcpt",
        "rcpts",  # OP.STK | RCPTS | SALES grids
        "recpt",
        "receipt",
        "receipts",
        # OCR cut off the end of RECEIPT (RECEI / RECEIP).
        "recei",
        "receip",
        "receive",
        "received",
        "in",
        "inward",
        "inwards",  # Tally Stock Category Summary
        "pi",
        "primary",
        "primary purchase",
        "receipt pur",
        "receipt/pur",
        "receive quantity",
        "receive quant",  # wrapped RECEIVE QUANT(ITY)
        "purchase qty",
        "purchased",
        "purchased qty",
        "rcvd",
        "rcvd qty",
        # COMPANY STOCK STATEMENT (SR): RCV-QNT / RCV-AMT pair.
        "rcv",
        "rcv qnt",
        "rcv qnty",
        "rcv qty",
        "purchbillqty",
        "purch bill qty",
        "purchase bill qty",
        # Stock and Sales Detail Report: P.Qty.
        "p qty",
        "pqty",
        # LASTMON|OPEN|COMP Receipts band: COMP = Co. Receipt.
        "comp",
        "co receipt",
        "co. receipt",
        "company receipt",
        # Saleable Stock Report: N.T.Pur Qnty (net purchase qty).
        "n t pur",
        "n t pur qnty",
        "n t pur qty",
        "nt pur",
        "nt pur qnty",
        "nt pur qty",
    ],
    "sales": [
        "sale",
        "sales",
        "sal",  # Sal. Val / Sal. Amt
        "sq",  # Sales Qty (whole token)
        "sl",
        "issue",
        "issued",
        "iss",
        "issu",  # OCR truncate of ISSUE
        "issur",
        "isue",
        "issues",
        "out",
        "outward",
        "outwards",  # Tally Stock Category Summary
        "sold",
        "issue quantity",
        "issue quant",  # wrapped ISSUE QUANT(ITY)
        "issue/sales",
        "issue q",
        "issue qty",
        # Printed typo ISUUE-Q on COMPANY STOCK STATEMENT (SR).
        "isuue",
        "isuue q",
        "isuue qty",
        "sales qty",
        "sale qty",
        "sale quantity",
        "sales quantity",
        # Combined period sales including free (SALE+FREE), not free-out alone.
        "sale plus free",
        "sales plus free",
        "sale+free",
        "sales+free",
        # Stock and Sales Detail Report: S.Qty.
        "s qty",
        "sqty",
        # SaleTot / Sale Tot — sale total qty beside Qoh.
        "saletot",
        "sale tot",
        "sale total",
        "sales tot",
        "sales total",
        # TOTAL SALES / TOTAL SALE — reversed word order (Lucky Pharma style).
        "total sale",
        "total sales",
        "totalsale",
        "totalsales",
        "sales bill qty",
        "sale bill qty",
        "salesbillqty",
        # Saleable Stock Report: N.T.Sale Qnty (net sale qty).
        "n t sale",
        "n t sale qnty",
        "n t sale qty",
        "nt sale",
        "nt sale qnty",
        "nt sale qty",
        # HSN/SAC CODE WISE STOCK REPORT: NET SALE-1.
        "net sale",
        "net sale 1",
        "net sales",
        "net sale qty",
        "net sale value",
        "net sale value 1",

        # Secondary Qty Total (customer secondary-sale grids).
        "secondary qty total",
        "secondary qty tota",
        "secondary qty",
        "secondary quantity total",
        "secondary quantity",
        "sec qty total",
        "sec qty",
        # Stock Report grids: Cur.Sls / Current Sales (period sales, not L.Sales).
        "cur sls",
        "cur.sls",
        "cursls",
        "cur sales",
        "cur.sales",
        "current sls",
        "current sales",
        # SALE AND STOCK ANALYSIS: Sale * App / Sale * Ap (approx sale qty).
        "sale *",
        "sale * app",
        "sale * ap",
        "sale*app",
        "sale*ap",
        "sale app",
        "sale ap",
    ],
    "sales_return": [
        "saleret",
        "saleref",  # common OCR of SaleRet
        "sale ret",
        "sale retu",  # truncated Sale Retu header
        "sale ref",
        "s ret",
        "s return",
        "sreturn",
        "sret",
        "sr",
        "sales return",
        "sale return",
        "sale rtn",
        "sales rtn",
        "sales rtn qty",
        "retu",  # truncated Return beside Sale
        # COMPANY STOCK STATEMENT (SR): RQNTY / RTN-AMT return pair.
        "rqnty",
        "r qnty",
        "rtn",  # bare Rtn between PURCHASE and L.M.S.
        "rtn qty",
        "rtn qnt",
        "rtn qnty",
        # Stock Report: Sls.Rtn beside Cur.Sls / Pur.Rtn.
        "sls rtn",
        "sls.rtn",
        "slsrtn",
        "free retn",
        "free/retn",
        "retn",
        "goods ret",
        "goods return",
        "goods ret qty",
        "goods return qty",
        "cn",
        "return",
        "retrn",
        "sale ret.",
        # Stock and Sales Detail Report: Cr.Qty / Cr.Sch.Qty.
        "cr qty",
        "crqty",
        "cr s qty",
        "cr sch qty",
        "cr.sch qty",
    ],
    "purchase_return": [
        "pret",
        "p return",
        "preturn",
        "p r",
        "p r qty",
        "p r quantity",
        "pr qty",
        "pr quantity",
        "pur ret",
        "pur.ret",
        "pur. ret",
        "purc ret",
        "purc. ret",
        "purret",
        "pu ret",
        "pu.ret",
        "puret",
        "purchase return",
        "purchase ret",
        "purchase rtn",
        "purchase r",
        "prch rtn",
        "prch ret",
        "pur rtn",
        "purc rtn",  # PURC Rtn (must beat purchase alias "purc")
        "purc rtn qty",
        "purchase rtn qty",
        "purc ret qty",
        # Printed typo Purc. Retrun / Purchase Retrun.
        "purc retrun",
        "purchase retrun",
        "purc. retrun",
        "retrun",
        "dn",
        # Stock and Sales Detail Report: Db.Qty / Db.Sch.Qty.
        "db qty",
        "dbqty",
        "db sch qty",
        "db.sch qty",
    ],
    "expiry_damage": [
        "exp",
        "expiry",
        "dmg",
        "damage",
        "exp dmg",
        "exp/dmg",
        "expqty",
        "exp qty",
        "brk",
        "breakage",
        "shortage",
        "expdmg",
        "exp damage",
        "expiry damage",
        "expired",
        "expired qty",
        # Stock and Sales Detail Report: Br.S.Qty (breakage sales).
        "br s qty",
        "brs qty",
        "br qty",
        "brs.qty",
        # STOCK & SALES STATEMENT near-expiry band under STOCK.
        # StockHDZ / Himalaya Zeal movement grids print a bare NEAREXP qty col.
        "nr exp",
        "nr. exp",
        "nr.exp",
        "nrexp",
        "nearexp",
        "nearexpiry",
        "near exp",
        "near expiry",
        # Breakage / expiry / purchase-return combined movement column.
        "b/e/pr",
        "bepr",
        "b e pr",
        # Particulars / Open / Purch / Sales Ret / Sales & DC / Misc. Out /
        # Cls. Stock family: Misc. Out is miscellaneous outward qty.
        "misc",
        "misc out",
        "misc. out",
        "miscout",
    ],
    "closing": [
        "cls",
        "clos",
        "close",  # LstSL Close column (exact; "clos" alone also hits via compact)
        "closin",  # OCR truncate of CLOSING
        "closi",
        "clacing",  # OCR of Closing (c/o swap)
        "clsoing",
        "closing",
        "clos stock",
        "closstock",
        "bal",
        "balance",
        "balance qty",
        "bal qty",
        # COMPANY STOCK STATEMENT (SR): BAL-QNT.
        "bal qnt",
        "bal qnty",
        "clstk",
        "cl stk",
        "cl stck",  # CL STCK / CL. STCK
        "cl.stck",
        "clstck",
        "cl st",  # Cl.St abbreviated closing stock
        "cl.stk",
        "clstkqty",  # Vision glue of Cl.Stk + Qty
        "cl stk qty",
        "cl stck qty",
        "cl.stk qty",
        "cl.stkqty",
        "cistk",  # OCR of Cl.Stk → CI.Stk
        "ci stk",
        "cb",
        "closing stock",
        # HSN/SAC CODE WISE STOCK REPORT: CLOSING STOCK-1.
        "closing stock 1",
        "closing stoc",  # wrapped CLOSING STOC(K)
        "closing qty",
        "closing balance",
        "closing bal",
        # CloseBalQty — distinct from OpenBalQty / ClosingBalAmt.
        "closebalqty",
        "close bal qty",
        "closing bal qty",
        "closebal qty",
        "cl bal",
        "cl balance",
        "cl qty",
        "cls qty",  # Cls Qty — must beat sales infix "s qty" inside "clsqty"
        "clsqty",
        "cls qnt",
        "cls qnty",
        "cl qnt",
        "cl qnty",
        "cl quantity",
        "clq",
        # Stock and Sales Detail Report prints C.Qty (not Cl.Qty).
        "c qty",
        "cqty",
        # Stock and Sales report: C Stk beside C Val (Issue Sale/SVal grid).
        "c stk",
        "c.stk",
        "cstk",
        "c stock",
        "qoh",  # Qty on hand (Profitmaker / Daxinsoft)
        "qo h",
        "qty on hand",
        "quantity on hand",
        "stock",  # Medica STOCK when paired with STK VAL; disambiguated below
        # Bare Stk on Op|Pur|Sale|Stk|Rate grids (not Stk Val / Op Stk).
        "stk",
        "bal.",
        "clstock",
        "cl.stock",
        # STOCK & SALES STATEMENT: EXCESS under STOCK = closing on hand.
        "excess",
    ],
    "free": [
        "free",
        "scheme",
        "sch",
        "bonus",
        "sp",
        "ss",
        # P.Sch / S.Sch on Stock and Sales Detail are scheme markers → ignore
        # (not free_in/free_out). Keep longer "pur free" / "sale free" below.
        "receipt free",
        "rec free",
        "rec.free",
        "issue free",
        "iss free",
        "iss.free",
        "free replace",
        "free repl",
        "free receipt",
        # Stock and Sale: Gd.In sits between Pur and Tot In (free inward).
        "gd in",
        "gd.in",
        "gdin",
        "goods in",
        "goods inward",
        # MR Report / Stock and Sales: PUR FREE QTY | SALE FREE QTY.
        # Phone OCR often truncates FREE → Fre.
        "pur free",
        "pur free qty",
        "pur fre",
        "purchase free",
        "purchase free qty",
        "purchase fre",
        "sale free",
        "sale free qty",
        "sale fre",
        "sales free",
        "sales free qty",
        "sales fre",
        # Compact SFree beside Sale on Op|Pur|Sale|Stk|Rate grids.
        "sfree",
        "s free",
        "s.free",
        # Saleable Stock Report: N.T.Pur / N.T.Sale FQnty (free qty bands).
        "fqty",
        "f qnty",
        "f qty",
        "n t pur fqty",
        "n t sale fqty",
        "nt pur fqty",
        "nt sale fqty",
    ],
    "sample": [
        "sample",
        "smpl",
    ],
    # Signed adjustment between sales and closing (outward when negative).
    "others": [
        "others",
        "other",  # Opening|Inward|Sales|Other|Closing qty grids
        "others qty",
        "other qty",
        "adj",
        "adj qty",
        "adjmt",
        "adjmt stock",
        "adjustment",
        "adjustment stock",
        "repl other",
        "repl/other",
        "repl / other",
        "replace",
        "replace others",
        "replace+",
    ],
    "total": [
        "total",
        "tot",
        "total qty",
        "total stock",
        "total stk",
        "tot stock",
        "tot stk",
        "total in",
        "total in qty",
        "tot in",
        "tot in qty",
        "in qty",
        "total receipt",
        "total receipts",
        "total receive",
        "total received",
        "op+rec",
        "op + rec",
        "op rec",
    ],
    "order": [
        "order",
        "ord qty",
        "order qty",
        "order quantity",
        "ord quantity",
        "orderqty",
        "ordqty",
        "reorder",
        "re order",
        "re-order",
        "re-order qty",
        "reorder qty",
        "re order qty",
    ],
    "value_marker": [
        "value",
        "val",
        "amt",
        "amount",
        "rs",
        "rupees",
        "₹",
        "stk val",
        "stkval",
        "stock value",
        "stock-value",
        "cls amt",
        "clsamt",
        "cls val",
        "clsval",
        "cls value",
        "closing value",
        "closing val",
        "cl val",
        "clval",
        "cl.stk value",
        "cl stk value",
        "clstk value",
        "cl.stkvalue",
        "clstkvalue",
        "bval",
        "bal val",
        "sale val",
        "sales value",
        "sale value",
        "sl value",  # SL.VALUE on Op.Stk|Rcpts grids
        "sl val",
        "slvalue",
        "sval",
        "s val",
        "s.val",
        "sa val",
        "pur val",
        "purchase value",
        "opening value",
        "op val",
        "opval",
        "opv",  # OPSTK / OPV paired sheets
        "purcv",
        "purc val",
        "salev",
        "stockv",
        "receive value",
        "issue value",
        "amount-i",
        "amount i",
    ],
}

_GROUP_TO_QTY = {
    "opening": "opening_qty",
    "purchase": "purchase_qty",
    "sales": "sales_qty",
    "sales_return": "sales_return_qty",
    "purchase_return": "purchase_return_qty",
    "expiry_damage": "expiry_damage_qty",
    "others": "other_outward_qty",
    "closing": "closing_qty",
    "total": "total_qty",
    "order": "order_qty",
    "free": "free",  # resolved later
    "sample": "free_out_qty",
}

_GROUP_TO_VALUE = {
    "opening": "opening_value",
    "purchase": "purchase_value",
    "sales": "sales_value",
    "closing": "closing_value",
}

_VALUE_MARKERS = frozenset(ALIASES["value_marker"])
_RATE_ALIASES = frozenset(ALIASES["rate"])


_NORM_HDR_LEAD_RE = re.compile(r"^[\s\|§~•·\-–—_/=*<>]+")
_NORM_HDR_TRAIL_RE = re.compile(r"[\s\|§~•·\-–—_/=*<>]+$")
_NORM_HDR_SEP_RE = re.compile(r"[._/\-–—]+")
_WS_RE = re.compile(r"\s+")
_ALNUM_ONLY_RE = re.compile(r"[^a-z0-9]+")
_AMT_QF_RE = re.compile(r"amt\(\s*q\s*(?:\+|plus)?\s*f\s*\)")
_AMT_QF_COMPACT_RE = re.compile(r"amt\(?q(?:\+|plus)?f\)?")


def normalize_header(text: Any) -> str:
    """Lowercase; replace . _ / - with space; keep + as 'plus'; strip chrome."""
    s = str(text or "").lower()
    s = s.replace("₹", " ₹ ")
    # SALE+FREE is combined period sales — preserve '+' as the word "plus"
    # so it does not collapse into the free-out alias "sale free".
    s = s.replace("+", " plus ")
    # Grid/OCR chrome often prefixes headers (|, —, ~, §, *, <==OPENING==> bands).
    # Grid/OCR chrome often prefixes headers (|, —, ~, §, *, <==OPENING==>).
    # Lead/trail compiled patterns already include < / > for banner chrome.
    s = _NORM_HDR_LEAD_RE.sub("", s)
    s = _NORM_HDR_TRAIL_RE.sub("", s)
    s = _NORM_HDR_SEP_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def _tokens(norm: str) -> List[str]:
    return [t for t in norm.split() if t]


def _build_precomputed_alias_rows() -> Tuple[Tuple[str, str, str, bool, Any], ...]:
    rows: List[Tuple[str, str, str, bool, Any]] = []
    for group, aliases in ALIASES.items():
        if group == "value_marker":
            continue
        for alias in aliases:
            a_norm = normalize_header(alias)
            if not a_norm:
                continue
            a_compact = re.sub(r"\s+", "", a_norm)
            is_short = len(a_norm) <= 3 or a_norm in _SHORT_TOKEN_ALIASES
            word_re = (
                None
                if is_short
                else re.compile(rf"(?:^|\s){re.escape(a_norm)}(?:\s|$)")
            )
            rows.append((group, a_norm, a_compact, is_short, word_re))
    return tuple(rows)


_PRECOMPUTED_ALIAS_ROWS = _build_precomputed_alias_rows()


# Pre-normalized (group, a_norm, a_compact) — avoid re-normalizing 682 aliases
# on every _pick_group / header-unglue call (pathological on text-rich PDFs).
_NORMALIZED_ALIASES_CACHE: Optional[List[Tuple[str, str, str]]] = None
_ALIAS_HITS_FAST_LOGGED = False


def _alias_hits_fast_enabled() -> bool:
    """STOCK_HEADER_ALIAS_HITS_FAST — skip per-call regex compile in _alias_hits.

    Default ON. Kill switch STOCK_HEADER_ALIAS_HITS_FAST=false restores the
    legacy re.search path. Matching semantics are unchanged for normalised
    headers (space-padded whole-alias containment == ^|\\s alias \\s|$).
    """
    return os.getenv("STOCK_HEADER_ALIAS_HITS_FAST", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _normalized_aliases() -> List[Tuple[str, str, str]]:
    """Cached (group, normalised_alias, compact_alias) for non-value_marker groups."""
    global _NORMALIZED_ALIASES_CACHE
    if _NORMALIZED_ALIASES_CACHE is None:
        out: List[Tuple[str, str, str]] = []
        for group, aliases in ALIASES.items():
            if group == "value_marker":
                continue
            for alias in aliases:
                a_norm = normalize_header(alias)
                if not a_norm:
                    continue
                a_compact = re.sub(r"\s+", "", a_norm)
                out.append((group, a_norm, a_compact))
        _NORMALIZED_ALIASES_CACHE = out
        logger.info(
            "STOCK_HEADER_ALIAS_HITS_CACHE built entries=%s",
            len(out),
        )
    return _NORMALIZED_ALIASES_CACHE


def _alias_hits(norm: str) -> List[Tuple[str, str, float]]:
    """Return (group, matched_alias, confidence) sorted by alias length desc.

    Uses precomputed alias rows (L.M.S. dotted-initial support). When
    STOCK_HEADER_ALIAS_HITS_FAST is off, falls back to prerana's on-the-fly
    ALIASES walk for kill-switch parity.
    """
    global _ALIAS_HITS_FAST_LOGGED
    hits: List[Tuple[str, str, float]] = []
    tokens = set(_tokens(norm))
    compact = re.sub(r"\s+", "", norm)
    ignore_non_qty_on = _ignore_non_qty_headers_enabled()

    if _alias_hits_fast_enabled():
        if not _ALIAS_HITS_FAST_LOGGED:
            _ALIAS_HITS_FAST_LOGGED = True
            logger.info("STOCK_HEADER_ALIAS_HITS_FAST enabled=true")
        # Prefer precomputed rows (includes L.M.S. compact match).
        for group, a_norm, a_compact, is_short, word_re in _PRECOMPUTED_ALIAS_ROWS:
            if group == "non_stock_qty" and not ignore_non_qty_on:
                continue
            if is_short:
                # Whole-token only for short aliases. Also allow dotted
                # initials whose compact form equals the alias (L.M.S. → lms).
                if (
                    a_norm not in tokens
                    and a_norm != norm
                    and not (a_compact == compact and len(a_compact) >= 3)
                ):
                    continue
                conf = 0.85
            else:
                if a_norm == norm or a_compact == compact:
                    conf = 1.0
                elif a_norm in tokens:
                    conf = 0.9
                elif a_norm in norm and word_re is not None and word_re.search(norm):
                    conf = 0.9
                elif a_compact and a_compact in compact and len(a_compact) >= 4:
                    conf = 0.75
                else:
                    continue
            hits.append((group, a_norm, conf))
    else:
        # Kill-switch: prerana legacy walk over ALIASES.
        ignore_non_qty = not ignore_non_qty_on
        for group, aliases in ALIASES.items():
            if group == "value_marker":
                continue
            if group == "non_stock_qty" and ignore_non_qty:
                continue
            for alias in aliases:
                a_norm = normalize_header(alias)
                if not a_norm:
                    continue
                conf = 0.95
                if len(a_norm) <= 3 or a_norm in _SHORT_TOKEN_ALIASES:
                    if a_norm not in tokens and a_norm != norm:
                        continue
                    conf = 0.85
                else:
                    a_compact = re.sub(r"\s+", "", a_norm)
                    if a_norm == norm or a_compact == compact:
                        conf = 1.0
                    elif a_norm in tokens:
                        conf = 0.9
                    elif re.search(
                        rf"(?:^|\s){re.escape(a_norm)}(?:\s|$)", norm
                    ):
                        conf = 0.9
                    elif a_compact and a_compact in compact and len(a_compact) >= 4:
                        conf = 0.75
                    else:
                        continue
                hits.append((group, a_norm, conf))
    hits.sort(key=lambda h: (-len(h[1]), -h[2]))
    return hits


_PRECOMPUTED_VALUE_MARKERS: Tuple[Tuple[str, str], ...] = tuple(
    (m, _WS_RE.sub("", m))
    for m in (normalize_header(marker) for marker in _VALUE_MARKERS)
    if m
)
_PRECOMPUTED_RATE_ALIASES: Tuple[str, ...] = tuple(
    a for a in (normalize_header(alias) for alias in _RATE_ALIASES) if a
)


def _has_value_marker(norm: str) -> bool:
    tokens = _tokens(norm)
    compact = _WS_RE.sub("", norm)
    # Saleable Stock Report sub-header Amt(Q+F): normalize may keep parens and
    # spell "+" as "plus" → "amt(q plus f)" / compact "amt(qplusf)". Still value.
    if _AMT_QF_RE.fullmatch(norm) or _AMT_QF_COMPACT_RE.fullmatch(compact):
        return True
    for m, m_compact in _PRECOMPUTED_VALUE_MARKERS:
        if len(m) <= 3:
            # Token match, or camelCase / glued BillAmt-style suffix.
            # Only amt/rs for endswith — bare "val" would false-hit *val words.
            if m in tokens:
                return True
            # "ClsAmt" / "Stk Rs" suffix only. "others" ends in "rs" and is not money.
            if m_compact in {"amt", "rs"} and compact.endswith(m_compact):
                if compact == m_compact:
                    return True
                prev = compact[-len(m_compact) - 1]
                if not prev.isalpha():
                    return True
        else:
            if m in norm or m_compact in compact:
                return True
    return False


def _is_rate(norm: str) -> bool:
    tokens = _tokens(norm)
    for a in _PRECOMPUTED_RATE_ALIASES:
        if len(a) <= 3:
            if a in tokens or a == norm:
                return True
        elif a in norm or a == norm:
            return True
    return False


_DIRECT_VALUE_FIELDS = {
    "bval": "closing_value",
    "bal val": "closing_value",
    "balval": "closing_value",
    "cls amt": "closing_value",
    "clsamt": "closing_value",
    "cls val": "closing_value",
    "clsval": "closing_value",
    "cls value": "closing_value",
    "closing value": "closing_value",
    "closing val": "closing_value",
    "cl val": "closing_value",
    "cl value": "closing_value",
    "clvalue": "closing_value",
    "clval": "closing_value",
    # Stock and Sales Detail Report prints C.Val (not Cl.Val).
    "c val": "closing_value",
    "c value": "closing_value",
    "cval": "closing_value",
    # Stock and Sales report: C Stk qty beside C Val money.
    "c stk": "closing_qty",
    "c.stk": "closing_qty",
    "cstk": "closing_qty",
    "c stock": "closing_qty",
    "ci val": "closing_value",  # OCR of Cl.Val → Ci.Val
    "ci value": "closing_value",  # OCR of Cl Value → CI Value
    "civalue": "closing_value",
    "cival": "closing_value",
    "closing bal amt": "closing_value",
    "closingbalamt": "closing_value",
    "close bal amt": "closing_value",
    "closebalamt": "closing_value",
    # OCR of ClosingBalAmt → "ClosingBal tQty" / "ClosingBal aqty".
    "closingbal tqty": "closing_value",
    "closing baltqty": "closing_value",
    "closingbal aqty": "closing_value",
    # MR Report: CLOSING VALUE (PUR RATE) — money, not a rate column.
    "closing value (pur rate)": "closing_value",
    "closing value pur rate": "closing_value",
    "closing value (purchase rate)": "closing_value",
    # Months SS Report: Closing Amt (PTR) / Closing (PTR) — money, not qty/rate.
    "closing (ptr)": "closing_value",
    "closing ptr": "closing_value",
    "closing amt": "closing_value",
    "closing amount": "closing_value",
    "closing amt (ptr)": "closing_value",
    "closing amount (ptr)": "closing_value",
    "cls amt (ptr)": "closing_value",
    "stk val": "closing_value",
    "stkval": "closing_value",
    "stk value": "closing_value",
    "stk. value": "closing_value",
    # Truncated Stk.Valu / Stk.Value printed headers (Period Report).
    "stk valu": "closing_value",
    "stk.valu": "closing_value",
    "stkvalue": "closing_value",
    "stock value": "closing_value",
    "stock-value": "closing_value",
    # QohValue — closing money beside Qoh qty (Profitmaker / Daxinsoft).
    "qoh value": "closing_value",
    "qohvalue": "closing_value",
    "qoh val": "closing_value",
    "qohval": "closing_value",
    "sval": "sales_value",
    "s val": "sales_value",
    "s.val": "sales_value",
    "sale val": "sales_value",
    "sa val": "sales_value",
    "sal val": "sales_value",
    "sal. val": "sales_value",
    "sales value": "sales_value",
    "sale value": "sales_value",
    "sales amount": "sales_value",
    "sale amount": "sales_value",
    "sales amt": "sales_value",
    "sale amt": "sales_value",
    # STOCK REGISTER: SALE | AMOUNT-I | CL.STOCK | AMOUNT-II
    "amount i": "sales_value",
    "amount-i": "sales_value",
    "amounti": "sales_value",
    "amount ii": "closing_value",
    "amount-ii": "closing_value",
    "amountii": "closing_value",
    "amount 2": "closing_value",
    "amount2": "closing_value",
    "secondary value": "sales_value",
    "secondary val": "sales_value",
    "secondary valu": "sales_value",
    "sec value": "sales_value",
    "sec val": "sales_value",
    "sales bill amt": "sales_value",
    "sale bill amt": "sales_value",
    "salesbillamt": "sales_value",
    "op val": "opening_value",
    "opval": "opening_value",
    # Op.Value normalises to "op value" (dot → space); must beat unglue Op|.Value.
    "op value": "opening_value",
    "opv": "opening_value",
    "op amt": "opening_value",
    "opamt": "opening_value",
    "open value": "opening_value",
    "open. value": "opening_value",
    "opening value": "opening_value",
    # Saleable Stock Report: Opn Amt(Q+F).
    "opn amt": "opening_value",
    "opn amt q f": "opening_value",
    "opn amt(q+f)": "opening_value",
    "opn amt(q f)": "opening_value",
    "opening amount": "opening_value",
    "opening amt": "opening_value",
    "pur val": "purchase_value",
    "pur. value": "purchase_value",
    "pur.value": "purchase_value",
    # Pur.Value → "pur value"; keep whole token (do not unglue Pur|.Value).
    "pur value": "purchase_value",
    "purcv": "purchase_value",
    "purc val": "purchase_value",
    "purchase value": "purchase_value",
    # Stock and Sales Detail Report: P.Val.
    "p val": "purchase_value",
    "pval": "purchase_value",
    "purch bill amt": "purchase_value",
    "purchbillamt": "purchase_value",
    "purchase bill amt": "purchase_value",
    "receive value": "purchase_value",
    # Semantic export headers: rec_value / recvalue beside rec_qty.
    "rec value": "purchase_value",
    "recvalue": "purchase_value",
    "rec val": "purchase_value",
    # Saleable Stock Report: Rec Amt(Q+F).
    "rec amt": "purchase_value",
    "rec amt q f": "purchase_value",
    "rec amt(q+f)": "purchase_value",
    "receipt amount": "purchase_value",
    "receipt amt": "purchase_value",
    "receipt value": "purchase_value",
    "receipts value": "purchase_value",
    # COMPANY STOCK STATEMENT (SR): RCV-AMT / ISSUE-AMT / BAL-AMT / RTN-AMT.
    "rcv amt": "purchase_value",
    "rcvamt": "purchase_value",
    "rcv value": "purchase_value",
    # Saleable Stock Report: N.T.Pur Amt.
    "n t pur amt": "purchase_value",
    "nt pur amt": "purchase_value",
    "n t pur amount": "purchase_value",
    "salev": "sales_value",
    "sale v": "sales_value",
    "issue value": "sales_value",
    "issue amt": "sales_value",
    "issueamt": "sales_value",
    # Saleable Stock Report: Issue Amt(Q+F).
    "issue amt q f": "sales_value",
    "issue amt(q+f)": "sales_value",
    "issue amount": "sales_value",
    # Semantic export headers: iss_value / issvalue beside iss_qty.
    "iss value": "sales_value",
    "issvalue": "sales_value",
    "iss val": "sales_value",
    # Saleable Stock Report: N.T.Sale Amt.
    "n t sale amt": "sales_value",
    "nt sale amt": "sales_value",
    "n t sale amount": "sales_value",
    "stockv": "closing_value",
    "stock v": "closing_value",
    "stk v": "closing_value",
    "bal amt": "closing_value",
    "balamt": "closing_value",
    "bal value": "closing_value",
    # Saleable Stock Report: Bal Amt(Q+F).
    "bal amt q f": "closing_value",
    "bal amt(q+f)": "closing_value",
    "balance amount": "closing_value",
    "balance amt": "closing_value",
    # Semantic export headers: clos_value / closvalue beside clos_qty.
    "clos value": "closing_value",
    "closvalue": "closing_value",
    "clos val": "closing_value",
}


def _build_direct_value_compact_fields() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, field in _DIRECT_VALUE_FIELDS.items():
        ck = _ALNUM_ONLY_RE.sub("", key)
        if ck:
            out.setdefault(ck, field)
    return out


_DIRECT_VALUE_COMPACT_FIELDS = _build_direct_value_compact_fields()


def _direct_value_field(norm: str) -> Optional[str]:
    if norm in _DIRECT_VALUE_FIELDS:
        return _DIRECT_VALUE_FIELDS[norm]
    compact = _ALNUM_ONLY_RE.sub("", norm)
    return _DIRECT_VALUE_COMPACT_FIELDS.get(compact)


def _pick_group(norm: str) -> Tuple[Optional[str], float, str]:
    """Choose the best semantic group for a normalised header."""
    if not norm:
        return None, 0.0, "empty"

    # "Last P.Bill Date" is a purchase-bill date, not last-month sales.
    # The bare alias "last" must not claim it. "Last" / "Last Month Sales" stay LMS.
    bill_date_tokens = set(_tokens(norm))
    if (
        "last" in bill_date_tokens
        and "date" in bill_date_tokens
        and "bill" in bill_date_tokens
    ):
        logger.info(
            "STOCK_HEADER_LAST_PURCHASE_BILL_DATE header=%r",
            norm,
        )
        return "non_stock_qty", 0.99, "last_purchase_bill_date"

    compact_early = re.sub(r"\s+", "", norm)
    # Customer / party name is never the product column (alias "name" alone).
    if compact_early in {
        "customername",
        "customer",
        "custname",
        "partyname",
        "party",
        "clientname",
        "buyername",
    } or (
        set(_tokens(norm)) & {"customer", "party", "cust", "client", "buyer"}
        and "name" in set(_tokens(norm))
    ):
        return "non_stock_qty", 0.95, "customer_party_name"
    # Cust Code / customer code — ignore (not Mat Code / product_code).
    if compact_early in {
        "custcode",
        "customercode",
        "partycode",
        "clientcode",
    } or norm in {"cust code", "customer code", "party code"}:
        return "non_stock_qty", 0.95, "customer_code"
    # Mat Code / product code — catalogue key, not product_name.
    if compact_early in {
        "matcode",
        "materialcode",
        "productcode",
        "skucode",
        "pcode",
    } or norm in {
        "mat code",
        "material code",
        "product code",
        "sku code",
        "p code",
    }:
        return "product_code", 0.95, "product_code"
    # ITEMCODE is a catalogue key, never product_name (alias "item") or value.
    # Kept as ignore for legacy sheets that park ITEMCODE after CLOSING.
    if compact_early in {"itemcode", "itemcd"} or norm == "item code":
        return "non_stock_qty", 0.95, "item_code"
    # BOX / Box is case-size between Pack and OPSTK — never opening_qty.
    if compact_early == "box" or norm == "box":
        return "non_stock_qty", 0.95, "box_case_size"
    # BLM / LM qty are last-month history, never opening or sales.
    _blm_lm_tokens = _tokens(norm)
    if compact_early in {
        "blm",
        "blmqty",
        "blmq",
        "lmqty",
        "lmq",
        "qtylm",
        "qtyblm",
    } or (
        set(_blm_lm_tokens) <= {"blm", "lm", "qty", "q", "qnty", "quantity"}
        and set(_blm_lm_tokens) & {"blm", "lm"}
    ):
        return "non_stock_qty", 0.95, "blm_lm"

    direct = _direct_value_field(norm)
    if direct:
        return f"direct:{direct}", 0.95, f"direct_value:{direct}"

    if _is_rate(norm) and not _has_value_marker(norm):
        # Secondary Rate / PTR beat bare Mrp when both print as rate columns.
        rate_conf = 0.95
        if "secondary" in set(_tokens(norm)) or compact_early.startswith("sec"):
            rate_conf = 0.99
        elif compact_early in {"mrp", "tomrp", "maxretailprice"}:
            rate_conf = 0.9
        return "rate", rate_conf, "rate_alias"

    # "Cl Panaji" / "Cl Mapusa" are branch closing splits, not statement closing.
    # Keep real closing aliases (Cl Qty / Cl.Qnt / Cl Stock / Cl Val / Cl.St).
    cl_tokens = _tokens(norm)
    if (
        len(cl_tokens) == 2
        and cl_tokens[0] == "cl"
        and cl_tokens[1]
        not in {
            "qty",
            "qnt",
            "qnty",
            "quantity",
            "qoh",
            "stock",
            "stk",
            "stck",  # CL STCK / CL. STCK
            "st",  # Cl.St abbreviated closing stock
            "bal",
            "balance",
            "val",
            "value",
            "amt",
            "q",
        }
    ):
        return "non_stock_qty", 0.9, "branch_split_header"

    # AgeStock / AgeStockValue is aged-stock history, never closing qty/value.
    if _ignore_age_stock_header_enabled():
        compact_age = re.sub(r"\s+", "", norm)
        if compact_age.startswith("age") and (
            "stock" in compact_age or "stk" in compact_age
        ):
            logger.info(
                "STOCK_HEADER_IGNORE_AGE_STOCK ignored header text=%r",
                norm,
            )
            return "non_stock_qty", 0.99, "age_stock_header"

    # Stock in Tran / Transit qty|value — never closing via bare "stock" / "in".
    # Otherwise "Stock in Tran Value" beats Cl Stk|Value (DUPLICATE_CANONICAL)
    # and transit qty spills into the identity (e.g. Op 217 vs Tran 37 → diff 180).
    _tran_tokens = set(_tokens(norm))
    if (
        "transit" in compact_early
        or compact_early
        in {
            "tran",
            "tranqty",
            "tranq",
            "tranval",
            "tranvalue",
            "stockintran",
            "stockintranqty",
            "stockintranvalue",
            "stockintransit",
            "stockintransitqty",
            "stockintransitvalue",
        }
        or (
            "tran" in _tran_tokens
            and _tran_tokens
            & {"stock", "stk", "qty", "quantity", "qnty", "value", "val", "in"}
        )
    ):
        logger.info(
            "STOCK_HEADER_IGNORE_TRANSIT ignored header text=%r",
            norm,
        )
        return "non_stock_qty", 0.99, "stock_in_transit"

    # Vision sometimes glues Sales+Close into one header; keep sales_qty and
    # recover Close from the following Order column in the Vision table path.
    if norm in {"sales close", "sale close", "sales/close", "sale/close"}:
        return "sales", 0.75, "sales_close_merged"

    # Prefer sales_return over sales when both could match ("sale ret").
    # Prefer purchase_return over purchase when "pur" + "ret".
    hits = _alias_hits(norm)
    if not hits:
        # Bare value markers handled by caller.
        if _has_value_marker(norm):
            return "value_marker", 0.8, "value_marker"
        return None, 0.0, "unknown"

    # Special: "return" alone is sales_return only when no pur token.
    tokens = _tokens(norm)
    filtered: List[Tuple[str, str, float]] = []
    compact_norm = re.sub(r"\s+", "", norm)
    for group, alias, conf in hits:
        if group == "sales_return" and alias == "return":
            if any(t.startswith("pur") for t in tokens) or "purchase" in norm:
                continue
            # P.RETURN is purchase return; bare "return" must not claim it.
            if "p" in tokens:
                continue
        if group == "purchase" and (
            "return" in tokens
            or "ret" in tokens
            or "rtn" in tokens
            or compact_norm.endswith("rtn")
        ):
            # Let purchase_return win.
            continue
        if group == "sales" and (
            "ret" in tokens
            or "return" in tokens
            or "rtn" in tokens
            or compact_norm.endswith("rtn")
            or "salertn" in compact_norm
        ):
            continue
        # "Total Sold" / "Total Rcvd" is a movement subtotal, not stock total.
        # "Total Receipt" is opening + purchase (available stock), not a second purchase.
        if group == "total" and any(
            k in compact_norm for k in ("sold", "sale", "rcvd", "receipt", "recv")
        ):
            if norm not in {
                "total receipt",
                "total receipts",
                "total receive",
                "total received",
            }:
                continue
        # "Secondary Qty Total" is sales qty, never the stock-total band.
        if group == "total" and "secondary" in tokens:
            continue
        # Bare "name" must not claim Customer Name / Party Name.
        if group == "product_name" and alias in {"name", "desc", "description"}:
            if set(tokens) & {"customer", "party", "cust", "client", "buyer"}:
                continue
        # Short "op" must not beat a multi-token total alias like "op rec".
        # Keep Op.Value / Op.Qnt / Op.Value Expiry (qty-value or glued date label).
        if group == "opening" and alias in {"op", "opn"} and len(tokens) > 1:
            rest = set(tokens) - {"op", "opn"}
            _op_keep = {
                "value",
                "val",
                "amt",
                "amount",
                "qty",
                "qnt",
                "qnty",
                "quantity",
                "stk",
                "stock",
                "st",  # Op St
                "s",  # Op S (Period Stock and Sale Report)
                "bal",
                "expiry",
                "exp",
                "date",
            }
            if not rest or not rest <= _op_keep:
                continue
        # "Op.Value Expiry" / "Pur.Value Expiry" — date label glued onto movement,
        # not an Exp/Dmg quantity column.
        if group == "expiry_damage" and alias in {"expiry", "exp"} and len(tokens) > 1:
            if any(
                t
                in {
                    "op",
                    "opening",
                    "opn",
                    "pur",
                    "purc",
                    "purch",
                    "purchase",
                    "sl",
                    "sale",
                    "sales",
                    "cl",
                    "cls",
                    "closing",
                }
                for t in tokens
            ):
                continue
        # OpenBalQty must not match closing via infix "bal qty" inside openbalqty.
        if group == "closing" and alias in {
            "bal qty",
            "bal",
            "balance",
            "balance qty",
            "bal.",
        }:
            if (
                compact_norm.startswith("open")
                or "openbal" in compact_norm
                or "opening" in compact_norm
            ):
                continue
        # "Receipt Free" / "Purchase Free" / truncated "Purchase Fre" is free-in.
        if group == "purchase" and (set(tokens) & {"free", "fre"}):
            continue
        # "Sales Free" / truncated "Sale Fre" is free-out, not sales qty.
        # SALE+FREE / "sale plus free" is combined period sales — keep sales.
        if group == "sales" and (set(tokens) & {"free", "fre"}):
            if "plus" not in tokens:
                continue
        # Combined SALE+FREE must not fall through to free-out aliases.
        if group == "free" and "plus" in tokens and (
            "sale" in tokens or "sales" in tokens
        ):
            continue
        # "Ins Sale" / institution sale is not period sales_qty.
        if group == "sales" and set(tokens) & {
            "ins",
            "institution",
            "instution",
            "inst",
        }:
            continue
        # "Ins Free" is institutional free, not scheme free_out.
        if group == "free" and set(tokens) & {
            "ins",
            "institution",
            "instution",
            "inst",
        }:
            continue
        # Bare "stk" must not claim Op Stk / Stk Val / Opening Stk headers.
        if group == "closing" and alias == "stk" and len(tokens) > 1:
            continue
        # "Opeing Stock" typo must not become closing via bare "stock".
        if group == "closing" and alias in {"stock", "stk"} and (
            "opeing" in tokens or "opening" in tokens or "opng" in tokens
        ):
            continue
        # "Cls Qty" compact is clsqty — must not match sales via infix "sqty".
        if group == "sales" and alias in {"s qty", "sqty"}:
            if set(tokens) & {"cls", "cl", "closing", "close"} or compact_norm.startswith(
                ("cls", "clq", "closing", "close")
            ):
                continue
        filtered.append((group, alias, conf))
    if not filtered:
        # Prefer unknown over restoring intentionally filtered purchase/sales
        # hits (e.g. "Purc. Ret" must not fall back to purchase_qty).
        non_movement = [
            h
            for h in hits
            if h[0]
            not in {
                "purchase",
                "sales",
                "opening",
                "closing",
                "total",
            }
        ]
        filtered = non_movement or hits

    # Priority when multiple groups: product/pack/batch/rate first, then
    # returns before sales/purchase, then movement groups. Prefer longer
    # aliases within the same priority band so "op rec" (total) beats "op".
    priority = {
        "product_name": 100,
        "product_code": 98,
        "pack": 95,
        "batch": 94,
        "rate": 93,
        "lms": 92,
        "order": 90,
        "sales_return": 85,
        "purchase_return": 84,
        "expiry_damage": 80,
        "sample": 75,
        "free": 70,
        "opening": 65,
        "purchase": 60,
        "others": 58,
        "sales": 55,
        "closing": 50,
        "total": 45,
        "value_marker": 10,
    }
    filtered.sort(key=lambda h: (-len(h[1]), -priority.get(h[0], 0), -h[2]))
    group, alias, conf = filtered[0]
    # Prefer Secondary Rate over bare Mrp when both print as rate columns.
    if group == "rate" and (
        "secondary" in set(_tokens(norm)) or alias.startswith("secondary")
    ):
        conf = max(float(conf), 0.99)
    return group, conf, f"alias:{alias}"


def _cells_sorted(header_cells: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cells = [dict(c) for c in header_cells if isinstance(c, dict)]
    cells.sort(key=lambda c: int(c.get("col_index") or 0))
    return cells


def _qty_value_sequence_enabled() -> bool:
    return os.getenv("STOCK_HEADER_QTY_VALUE_SEQUENCE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _adjacent_qty_value_pair_enabled() -> bool:
    """Op.+Opening Bal / Receipt+Receipt/Pur / Closing+Closing Bala → qty|value.

    Default ON. The right column of a same-group qty pair is that group's
    value, not a DUPLICATE_CANONICAL ignore. Qty-only Receipt/Pur (no qty
    column to the left) stays purchase_qty.
    """
    return os.getenv(
        "STOCK_HEADER_ADJACENT_QTY_VALUE_PAIR", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _trailing_purchase_sale_stock_values_enabled() -> bool:
    """Closing|Purchase|Sale|Stock money triad after qty columns.

    Default ON. Stock and Sale sheets print Op/Pur/Sale/Closing qtys then
    Purchase/Sale/Stock amounts. Without promotion, Purchase steals
    purchase_qty from Pur and Sale/Stock drop as DUPLICATE_CANONICAL — values
    never extract.
    """
    return os.getenv(
        "STOCK_HEADER_TRAILING_PURCHASE_SALE_STOCK_VALUES", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _promote_trailing_purchase_sale_stock_values(
    prelim: List[Dict[str, Any]],
) -> bool:
    """Map trailing Purchase|Sale|Stock after Closing qty onto value fields."""
    if not _trailing_purchase_sale_stock_values_enabled() or len(prelim) < 4:
        return False
    closing_idxs = [
        i
        for i, col in enumerate(prelim)
        if isinstance(col, dict) and col.get("canonical") == "closing_qty"
    ]
    if not closing_idxs:
        return False
    closing_i = closing_idxs[0]
    # Need a qty Purchase/Pur/Sale already to the left of Closing.
    left_blob = " ".join(
        normalize_header(c.get("header_text"))
        for c in prelim[:closing_i]
        if isinstance(c, dict)
    )
    if not re.search(r"\b(?:pur|purch|purchase|sale|sales|op)\b", left_blob):
        return False
    trio: List[Dict[str, Any]] = []
    for col in prelim[closing_i + 1 :]:
        if not isinstance(col, dict):
            continue
        if col.get("reason") == "date_or_near_expiry":
            continue
        hdr = normalize_header(col.get("header_text"))
        if re.search(r"(?i)\bnear\s*exp|\bexpir", hdr):
            continue
        trio.append(col)
        if len(trio) >= 3:
            break
    if len(trio) < 3:
        return False
    norms = [
        re.sub(r"\s+", "", normalize_header(c.get("header_text"))) for c in trio[:3]
    ]
    if norms[0] not in {"purchase", "purchases", "purch", "purc"}:
        return False
    if norms[1] not in {"sale", "sales"}:
        return False
    if norms[2] not in {"stock", "stk", "closingstock", "clstock", "stockvalue"}:
        return False
    mapping = (
        ("purchase_value", "purchase"),
        ("sales_value", "sales"),
        ("closing_value", "closing"),
    )
    for col, (canon, group) in zip(trio[:3], mapping):
        col["canonical"] = canon
        col["group"] = group
        col["is_value"] = True
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.92)
        col["reason"] = "trailing_purchase_sale_stock_values"
        logger.info(
            "STOCK_HEADER_TRAILING_PURCHASE_SALE_STOCK col=%s %r -> %s",
            col.get("col_index"),
            col.get("header_text"),
            canon,
        )
    return True


def _coalesce_sl_iss_qty_headers(prelim: List[Dict[str, Any]]) -> bool:
    """Merge adjacent SL + /Iss (or Iss) into one sales_qty header.

    Op.Stk|Pr/Rec|Total|SL/Iss|CL.Stk|Rate|CL.Val sheets print SL/Iss as two
    word tokens. Treating /Iss as sales_value shifts every later column and
    drops negative Closing rows. Never invents digits — header geometry only.
    """
    if len(prelim) < 2:
        return False
    changed = False
    i = 0
    while i < len(prelim) - 1:
        left = prelim[i]
        right = prelim[i + 1]
        if not isinstance(left, dict) or not isinstance(right, dict):
            i += 1
            continue
        left_norm = normalize_header(left.get("header_text"))
        right_raw = str(right.get("header_text") or "").strip()
        right_norm = normalize_header(right_raw)
        left_is_sl = left_norm in {"sl", "sale", "sales"} or (
            left.get("canonical") == "sales_qty" and left_norm in {"sl", "sale", "sales"}
        )
        right_is_iss = bool(
            re.fullmatch(r"(?i)/?\s*iss(?:ue|ued|ues)?s?", right_raw)
            or right_norm in {"iss", "issue", "issued", "issues"}
        )
        if not (left_is_sl and right_is_iss):
            i += 1
            continue
        left_text = str(left.get("header_text") or "SL").strip()
        right_text = right_raw.lstrip("/")
        left["header_text"] = (
            f"{left_text}/Iss"
            if right_text.lower().startswith("iss")
            else f"{left_text}/{right_text}"
        )
        left["canonical"] = "sales_qty"
        left["group"] = "sales"
        left["is_value"] = False
        left["confidence"] = max(float(left.get("confidence") or 0.0), 0.95)
        left["reason"] = "coalesce_sl_iss"
        # Span both word boxes so x-alignment still hits the SL/Iss qty.
        try:
            lx0 = float(left.get("x0")) if left.get("x0") is not None else None
            lx1 = float(left.get("x1")) if left.get("x1") is not None else None
            rx0 = float(right.get("x0")) if right.get("x0") is not None else None
            rx1 = float(right.get("x1")) if right.get("x1") is not None else None
            if lx0 is not None and rx0 is not None:
                left["x0"] = min(lx0, rx0)
            if lx1 is not None and rx1 is not None:
                left["x1"] = max(lx1, rx1)
            if left.get("x0") is not None and left.get("x1") is not None:
                left["x_center"] = (float(left["x0"]) + float(left["x1"])) / 2.0
            elif left.get("x_center") is not None and right.get("x_center") is not None:
                left["x_center"] = (
                    float(left["x_center"]) + float(right["x_center"])
                ) / 2.0
        except (TypeError, ValueError):
            pass
        # Drop the orphan /Iss column so Rate/CL.Val keep their x centres.
        prelim.pop(i + 1)
        logger.info(
            "STOCK_HEADER_COALESCE_SL_ISS col=%s %r",
            left.get("col_index"),
            left.get("header_text"),
        )
        changed = True
        i += 1
    return changed


def _promote_adjacent_same_group_qty_to_value(
    prelim: List[Dict[str, Any]],
) -> bool:
    """When two consecutive columns share a movement group and both are qty.

    Sales & Stock: Receipt | Receipt/Pur, Closing | Closing Bala, Op. | Opening Bal.
    Promotes the right column to the group's value field. Never invents digits.
    """
    if not _adjacent_qty_value_pair_enabled() or len(prelim) < 2:
        return False
    changed = False
    for i in range(1, len(prelim)):
        left = prelim[i - 1]
        right = prelim[i]
        if not isinstance(left, dict) or not isinstance(right, dict):
            continue
        group = left.get("group")
        if not group or group != right.get("group") or group not in _GROUP_TO_VALUE:
            continue
        qty_field = _GROUP_TO_QTY.get(group)
        val_field = _GROUP_TO_VALUE.get(group)
        if not qty_field or not val_field:
            continue
        if left.get("canonical") != qty_field:
            continue
        if right.get("canonical") != qty_field:
            continue
        if left.get("is_value") or right.get("is_value"):
            continue
        raw_left = str(left.get("header_text") or "")
        raw_right = str(right.get("header_text") or "")
        norm_left = normalize_header(raw_left)
        norm_right = normalize_header(raw_right)
        # A header that already says Qty stays a quantity. Issue/Sales Qty
        # next to Issue Qty is a second qty, not the value column.
        if re.search(r"(?i)\b(?:qty|quantity|qnty)\b", norm_right):
            continue
        # SL|/Iss is one sales qty band — never promote /Iss to sales_value.
        # Identical bare Issue|Issue (Saleable Opn|Rec|Issue|Bal) must still
        # promote the second Issue to sales_value via bare_same_band below.
        if group == "sales" and (
            re.fullmatch(r"(?i)/?\s*iss(?:ue|ued|ues)?s?", raw_right.strip())
            or norm_right in {"iss", "issue", "issued", "issues"}
        ):
            left_norm = normalize_header(raw_left)
            identical_issue_pair = (
                left_norm == norm_right
                and left_norm in {"issue", "issued", "issues"}
            )
            if not identical_issue_pair:
                continue
        # Bare repeated Sales/Purchase (Group Wise) stay qty. Only pair
        # headers (Receipt/Pur, Opening Bal, Closing Bala, Issue/Sales).
        # Exception: identical bare OPENING|OPENING or PURCHASE|PURCHASE (MR
        # Report two-line headers flattened to parent band only) → qty|value.
        bare_same_band = (
            group in {"opening", "purchase", "sales", "closing"}
            and norm_left == norm_right
            and norm_left
            in {
                "opening",
                "open",
                "op",
                "opn",
                "purchase",
                "purchases",
                "pur",
                "purc",
                "purch",
                # Saleable Stock Report: Rec|Rec / Issue|Issue / Bal|Bal bands
                # flattened without Amt on the second parent header.
                "rec",
                "receipt",
                "receipts",
                "issue",
                "sale",
                "sales",
                "bal",
                "balance",
                "closing",
                "close",
                "clos",
                "cls",
                "sales",
                "sale",
            }
        )
        if (
            not bare_same_band
            and "/" not in raw_right
            and not re.search(r"(?i)\bbal", norm_right)
            and not _has_value_marker(norm_right)
        ):
            continue
        # Purchase|Purchase|Purchase (Qty|Free|Value): do not collapse Free
        # into purchase_value — that parks Purchase Value under ignore and
        # later Sales Free under ignore.
        if bare_same_band and group == "purchase" and i + 1 < len(prelim):
            third = prelim[i + 1]
            if isinstance(third, dict):
                norm_third = normalize_header(third.get("header_text"))
                if norm_third in {
                    "purchase",
                    "purchases",
                    "pur",
                    "purc",
                    "purch",
                }:
                    right["canonical"] = "free_in_qty"
                    right["group"] = "free"
                    right["is_value"] = False
                    right["confidence"] = max(
                        float(right.get("confidence") or 0.0), 0.9
                    )
                    right["reason"] = "purchase_qty_free_value_triplet"
                    third["canonical"] = "purchase_value"
                    third["group"] = "purchase"
                    third["is_value"] = True
                    third["confidence"] = max(
                        float(third.get("confidence") or 0.0), 0.9
                    )
                    third["reason"] = "purchase_qty_free_value_triplet"
                    logger.info(
                        "STOCK_HEADER_PURCHASE_QTY_FREE_VALUE col=%s/%s "
                        "free_in + purchase_value (left=%r)",
                        right.get("col_index"),
                        third.get("col_index"),
                        left.get("header_text"),
                    )
                    changed = True
                    continue
        # Sales|Sales|Sales (Qty|Free|Value): middle is free_out, third is value.
        # Only when all three share the same normalized header text (true triplet).
        if bare_same_band and group == "sales" and i + 1 < len(prelim):
            third = prelim[i + 1]
            if isinstance(third, dict):
                norm_third = normalize_header(third.get("header_text"))
                fourth = prelim[i + 2] if i + 2 < len(prelim) else None
                prev = prelim[i - 2] if i > 1 else None

                def _same_sales(col: Any) -> bool:
                    return (
                        isinstance(col, dict)
                        and normalize_header(col.get("header_text")) == norm_left
                        and str(col.get("group") or "") == "sales"
                    )

                # Exactly three adjacent Sales. A longer run stays on the
                # group-wise rule (extra Sales columns are ignore).
                if (
                    norm_third == norm_left
                    and str(third.get("group") or "") == "sales"
                    and not _same_sales(fourth)
                    and not _same_sales(prev)
                ):
                    right["canonical"] = "free_out_qty"
                    right["group"] = "free"
                    right["is_value"] = False
                    right["confidence"] = max(
                        float(right.get("confidence") or 0.0), 0.9
                    )
                    right["reason"] = "sales_qty_free_value_triplet"
                    third["canonical"] = "sales_value"
                    third["group"] = "sales"
                    third["is_value"] = True
                    third["confidence"] = max(
                        float(third.get("confidence") or 0.0), 0.9
                    )
                    third["reason"] = "sales_qty_free_value_triplet"
                    logger.info(
                        "STOCK_HEADER_SALES_QTY_FREE_VALUE col=%s/%s "
                        "free_out + sales_value (left=%r)",
                        right.get("col_index"),
                        third.get("col_index"),
                        left.get("header_text"),
                    )
                    changed = True
                    continue
        right["canonical"] = val_field
        right["is_value"] = True
        right["confidence"] = max(float(right.get("confidence") or 0.0), 0.9)
        right["reason"] = "adjacent_qty_value_pair"
        logger.info(
            "STOCK_HEADER_ADJACENT_QTY_VALUE_PAIR col=%s %r -> %s left=%s",
            right.get("col_index"),
            right.get("header_text"),
            val_field,
            left.get("header_text"),
        )
        changed = True
    return changed


def _promote_sales_free_before_value(prelim: List[Dict[str, Any]]) -> bool:
    """Sales|Sales|Sales Value → sales_qty|free_out_qty|sales_value.

    Duplicate bare Sales otherwise collapses to ignore and parks Sales Qty
    under the ignored Free column. Only renames headers — never invents digits.
    """
    changed = False
    for i in range(len(prelim) - 2):
        left = prelim[i]
        mid = prelim[i + 1]
        right = prelim[i + 2]
        if not all(isinstance(c, dict) for c in (left, mid, right)):
            continue
        if left.get("canonical") != "sales_qty" or left.get("is_value"):
            continue
        if right.get("canonical") != "sales_value":
            continue
        mid_canon = str(mid.get("canonical") or "ignore")
        mid_norm = normalize_header(mid.get("header_text"))
        allow_mid = mid_canon in {"sales_qty", "ignore", "free_out_qty"} or (
            mid_norm in {"sales", "sale", "sales free", "sale free"}
        )
        if not allow_mid:
            continue
        if mid_canon == "free_out_qty" and mid.get("reason") == "sales_free_before_value":
            continue
        mid["canonical"] = "free_out_qty"
        mid["group"] = "free"
        mid["is_value"] = False
        mid["confidence"] = max(float(mid.get("confidence") or 0.0), 0.9)
        mid["reason"] = "sales_free_before_value"
        logger.info(
            "STOCK_HEADER_SALES_FREE_BEFORE_VALUE col=%s %r -> free_out_qty",
            mid.get("col_index"),
            mid.get("header_text"),
        )
        changed = True
    return changed


def _movement_value_follower_enabled() -> bool:
    """Op-St.|<amount> Receipt|<amount> … Cl. Stock|AMOUNT.

    Default ON. Only runs when those band headers are all printed, so other
    layouts are unchanged. Does not invent digits.
    """
    return os.getenv(
        "STOCK_HEADER_MOVEMENT_VALUE_FOLLOWER", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _promote_movement_value_followers(prelim: List[Dict[str, Any]]) -> bool:
    """Right-hand money column under Op-St / Receipt / Sale / Cl. Stock.

    The amount often has a blank header or a repeated band name. Map that
    column to the band's value field. Sale-return and purchase-return have
    no value field here, so their follower stays unmapped.
    """
    if not _movement_value_follower_enabled() or len(prelim) < 4:
        return False
    norms = [normalize_header(c.get("header_text")) for c in prelim]
    compact = [re.sub(r"\s+", "", n) for n in norms]
    blob = " ".join(n for n in norms if n)
    compact_blob = "".join(compact)
    has_op_st = bool(re.search(r"\bop st\b", blob)) or "opst" in compact_blob
    has_receipt = bool(re.search(r"\breceipts?\b", blob))
    has_sret = bool(re.search(r"\bs ret\b", blob)) or "sret" in compact_blob
    has_pret = bool(re.search(r"\bpur ret\b", blob)) or "purret" in compact_blob
    has_cl = bool(re.search(r"\bcl stock\b", blob)) or "clstock" in compact_blob
    if not (has_op_st and has_receipt and has_sret and has_pret and has_cl):
        return False
    changed = False
    for i in range(len(prelim) - 1):
        left = prelim[i]
        right = prelim[i + 1]
        group = left.get("group")
        val_field = _GROUP_TO_VALUE.get(group or "")
        qty_field = _GROUP_TO_QTY.get(group or "")
        if not val_field or not qty_field:
            continue
        if left.get("canonical") != qty_field or left.get("is_value"):
            continue
        right_canon = str(right.get("canonical") or "ignore")
        left_norm = norms[i]
        right_norm = norms[i + 1]
        if right_canon == qty_field:
            if not left_norm or left_norm != right_norm:
                continue
        elif right_canon in {"ignore", "unknown"}:
            if right_norm and right_norm not in {"-", "—"}:
                continue
        else:
            continue
        right["canonical"] = val_field
        right["group"] = group
        right["is_value"] = True
        right["confidence"] = max(float(right.get("confidence") or 0.0), 0.9)
        right["reason"] = "movement_value_follower"
        logger.info(
            "STOCK_HEADER_MOVEMENT_VALUE_FOLLOWER col=%s %r -> %s left=%r",
            right.get("col_index"),
            right.get("header_text"),
            val_field,
            left.get("header_text"),
        )
        changed = True
    return changed


def _qf_qty_sequence_enabled() -> bool:
    """STOCK_HEADER_QF_SEQUENCE — map repeated (Q+F) headers Opn→Rec→Issue→Bal."""
    return os.getenv("STOCK_HEADER_QF_SEQUENCE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _column_bands_enabled() -> bool:
    """STOCK_HEADER_COLUMN_BANDS — assign by header midpoint bands (zigzag-safe).

    Default ON so deploy needs no env. Set false to restore nearest-centre assign.
    """
    return os.getenv("STOCK_HEADER_COLUMN_BANDS", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _ignore_non_qty_headers_enabled() -> bool:
    """STOCK_HEADER_IGNORE_NON_QTY — keep NRV/Age/nonMoveQty out of qty fields.

    Default ON. nonMoveQty is stagnant-stock chrome, never other_outward_qty.
    Kill-switch: STOCK_HEADER_IGNORE_NON_QTY=false.
    """
    return os.getenv("STOCK_HEADER_IGNORE_NON_QTY", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _ignore_age_stock_header_enabled() -> bool:
    """STOCK_HEADER_IGNORE_AGE_STOCK — AgeStock(Value) is never closing.

    Default OFF. When ON, AgeStock / AgeStockValue map to ignore so Cl.St
    keeps closing_qty and age digits do not land in closing_value.
    """
    return os.getenv("STOCK_HEADER_IGNORE_AGE_STOCK", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _absorb_ignore_geometry_enabled() -> bool:
    """STOCK_HEADER_ABSORB_IGNORE_GEOMETRY — keep ignore columns in x-bands.

    Default ON. Trailing Age after Value must absorb; otherwise Age days spill
    into closing_value (O.Stk|Purc|Tot|Sale|Qoh|Value|Age Profitmaker grids
    and Excel exports of the same chrome). Kill switch: false.
    """
    return os.getenv("STOCK_HEADER_ABSORB_IGNORE_GEOMETRY", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _absorb_interior_ignore_enabled() -> bool:
    """STOCK_HEADER_ABSORB_INTERIOR_IGNORE — ignore cols between kept cols absorb.

    Op.Stock | … | Cl.Stock | Stock Value sheets print BLM/LM/QtyPur/Box between
    movement columns. Dropping those ignores widens Op/Cl/Value bands so LM qty
    collides with opening and Box pack collides with closing value. Default ON.
    """
    return os.getenv(
        "STOCK_HEADER_ABSORB_INTERIOR_IGNORE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _prefer_non_ignore_dead_zone_enabled() -> bool:
    """STOCK_HEADER_PREFER_NON_IGNORE_DEAD_ZONE — Cl.Stock|Box midpoint → qty.

    Tokens on the dead-zone between a movement column and an ignore absorber
    (closing qty vs Box Pack) used to null both. Prefer the non-ignore side.
    Default ON.
    """
    return os.getenv(
        "STOCK_HEADER_PREFER_NON_IGNORE_DEAD_ZONE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _pack_in_product_dead_zone_enabled() -> bool:
    """STOCK_HEADER_PACK_IN_PRODUCT_DEAD_ZONE — 400GM between Particular|Op.Qnt.

    Op.Qnt/Pur.Qnt/Sl.Qnt/Cl.Qnt sheets have no Pack column. A size token
    (400GM / 200ML) that lands in the product_name|opening_qty dead zone used
    to AMBIGUOUS_CELL both columns and drop the row. Prefer pack when that
    column exists, otherwise keep the size on product_name.
    Default ON. Kill switch STOCK_HEADER_PACK_IN_PRODUCT_DEAD_ZONE=false.
    """
    return os.getenv(
        "STOCK_HEADER_PACK_IN_PRODUCT_DEAD_ZONE", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _prefer_product_over_name_enabled() -> bool:
    """STOCK_HEADER_PREFER_PRODUCT_OVER_NAME — Product wins over bare Name.

    StockStatement Report prints company under Name and SKU under Product.
    Both alias to product_name; first-wins dedupe keeps Name and drops Product,
    so qty rows lose their product label. Default ON.
    """
    return os.getenv(
        "STOCK_HEADER_PREFER_PRODUCT_OVER_NAME", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _apply_prefer_product_over_name(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Demote bare Name when a Product column also claims product_name."""
    if not _prefer_product_over_name_enabled():
        return False
    name_idxs: List[int] = []
    product_idxs: List[int] = []
    for i, col in enumerate(prelim):
        if str(col.get("canonical") or "") != "product_name":
            continue
        norm = normalize_header(col.get("header_text"))
        if norm == "name":
            name_idxs.append(i)
        elif norm in {
            "product",
            "product name",
            "item",
            "item name",
            "tem name",
            "particular",
            "particulars",
        } or norm.startswith("product "):
            product_idxs.append(i)
    if not name_idxs or not product_idxs:
        return False
    for i in name_idxs:
        prelim[i]["canonical"] = "ignore"
        prelim[i]["group"] = None
        prelim[i]["confidence"] = 0.0
        prelim[i]["reason"] = "name_before_product"
        logger.info(
            "STOCK_HEADER_PREFER_PRODUCT_OVER_NAME demote_name col_index=%s "
            "keep_product_col=%s",
            prelim[i].get("col_index"),
            prelim[product_idxs[0]].get("col_index"),
        )
        errors.append(
            {
                "code": "PREFER_PRODUCT_OVER_NAME",
                "message": (
                    f"Demoted Name col_index={prelim[i].get('col_index')} to ignore; "
                    f"kept Product col_index={prelim[product_idxs[0]].get('col_index')}"
                ),
                "col_index": prelim[i].get("col_index"),
            }
        )
    for i in product_idxs:
        prelim[i]["canonical"] = "product_name"
        prelim[i]["group"] = "product_name"
        prelim[i]["confidence"] = max(float(prelim[i].get("confidence") or 0.0), 0.95)
        prelim[i]["reason"] = "prefer_product_over_name"
    return True


def _item_code_before_name_enabled() -> bool:
    """STOCK_HEADER_ITEM_CODE_BEFORE_NAME — bare Item left of Item Name → code.

    Months SS Report prints Item | Item Name (OCR: tem Name). Bare Item aliases
    to product_name and wins the duplicate, so SKU codes land in names. Default ON.
    Kill switch STOCK_HEADER_ITEM_CODE_BEFORE_NAME=false.
    """
    return os.getenv(
        "STOCK_HEADER_ITEM_CODE_BEFORE_NAME", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _apply_item_code_before_name(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Map leftmost bare Item to product_code when a name column follows."""
    if not _item_code_before_name_enabled() or len(prelim) < 2:
        return False
    changed = False
    name_norms = {
        "item name",
        "tem name",
        "product name",
        "product",
        "name",
        "particular",
        "particulars",
        "description",
        "desc",
    }
    for i in range(len(prelim) - 1):
        left = prelim[i]
        right = prelim[i + 1]
        if str(left.get("canonical") or "") != "product_name":
            continue
        if str(right.get("canonical") or "") not in {"product_name", "ignore"}:
            # Right may already be demoted to ignore as DUPLICATE; still check text.
            pass
        left_norm = normalize_header(left.get("header_text"))
        right_norm = normalize_header(right.get("header_text"))
        if left_norm not in {"item", "item cd", "itemcd", "item no", "itemno"}:
            continue
        right_is_name = (
            right_norm in name_norms
            or right_norm.endswith(" name")
            or str(right.get("canonical") or "") == "product_name"
        )
        if not right_is_name:
            continue
        left["canonical"] = "product_code"
        left["group"] = "product_code"
        left["confidence"] = max(float(left.get("confidence") or 0.0), 0.96)
        left["reason"] = "item_code_before_name"
        right["canonical"] = "product_name"
        right["group"] = "product_name"
        right["confidence"] = max(float(right.get("confidence") or 0.0), 0.95)
        right["reason"] = "item_code_before_name"
        logger.info(
            "STOCK_HEADER_ITEM_CODE_BEFORE_NAME left=%r -> product_code "
            "right=%r -> product_name",
            left.get("header_text"),
            right.get("header_text"),
        )
        errors.append(
            {
                "code": "ITEM_CODE_BEFORE_NAME",
                "message": (
                    f"Bare Item col_index={left.get('col_index')} -> product_code; "
                    f"name col_index={right.get('col_index')} -> product_name"
                ),
                "col_index": left.get("col_index"),
            }
        )
        changed = True
        break
    return changed


def _apply_product_before_product_name_as_code(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """When 'Product' (bare) sits left of 'Product Name', promote it to product_code."""
    if len(prelim) < 2:
        return False
    for i in range(len(prelim) - 1):
        left = prelim[i]
        right = prelim[i + 1]
        if not isinstance(left, dict) or not isinstance(right, dict):
            continue
        left_canon = str(left.get("canonical") or "")
        right_canon = str(right.get("canonical") or "")
        if left_canon != "product_name" or right_canon != "product_name":
            continue
        left_norm = normalize_header(left.get("header_text"))
        right_norm = normalize_header(right.get("header_text"))
        if left_norm == "product" and right_norm in {"product name", "product names"}:
            left["canonical"] = "product_code"
            left["group"] = "product_code"
            left["confidence"] = max(float(left.get("confidence") or 0.0), 0.95)
            left["reason"] = "product_before_product_name_is_code"
            logger.info(
                "STOCK_HEADER_PRODUCT_CODE_NAME col_index=%s 'Product' -> product_code "
                "(right col=%s is 'Product Name')",
                left.get("col_index"),
                right.get("col_index"),
            )
            return True
    return False


def _medica_in_ot_as_free_in_enabled() -> bool:
    """STOCK_MEDICA_IN_OT_AS_FREE_IN — Medica printed IN/OT is free_in_qty. Default OFF."""
    return os.getenv("STOCK_MEDICA_IN_OT_AS_FREE_IN", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _multi_stock_enabled() -> bool:
    """STOCK_HEADER_MULTI_STOCK — leftmost bare STOCK=opening, rightmost=closing.

    Vision often flattens OPENING STOCK / CLOSING STOCK into repeated bare
    STOCK headers; without this, medica_stock maps the first to closing and
    the real closing is dropped as DUPLICATE_CANONICAL. Default OFF.
    """
    return os.getenv("STOCK_HEADER_MULTI_STOCK", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _group_wise_sales_sequence_enabled() -> bool:
    """STOCK_HEADER_GROUP_WISE_SEQUENCE — Op/Purchase/Free/Ret/Sales/Cl.Stock map.

    Group Wise Sales grids flatten multi-line headers into repeated bare
    Purchase/Sales labels; keeping the first Sales as sales_qty drops the
    real Sales Qty column. Default OFF.
    """
    return os.getenv("STOCK_HEADER_GROUP_WISE_SEQUENCE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _group_wise_opvalue_sequence_enabled() -> bool:
    """STOCK_HEADER_GROUP_WISE_OPVALUE_SEQUENCE — Op/OpValue/…/Cl/ClValue map.

    Default ON. OpValue grids emit Purchase|Free|Purchase|Qty|Sales|Sales;
    without this remap purchase_value/sales_value stay ignore and sales money
    lands under closing_qty. Kill switch: false.
    """
    return os.getenv(
        "STOCK_HEADER_GROUP_WISE_OPVALUE_SEQUENCE", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _free_skip_ignore_neighbour_enabled() -> bool:
    """STOCK_HEADER_FREE_SKIP_IGNORE — Free looks past one ignore neighbour.

    Pur. Qty | Pur. Free often becomes Pur. | QtyPur. | Free; QtyPur. is
    unknown/ignore so Free would otherwise take the Sales neighbour as
    free_out. Default ON — only skips one ignore cell to the immediate left.
    """
    return os.getenv("STOCK_HEADER_FREE_SKIP_IGNORE", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _order_value_after_closing_enabled() -> bool:
    """ORDER VALUE right of closing_qty → closing_value (printed stock money).

    Default ON. SALE+FREE|CL STCK|ORDER VALUE grids print stock money under
    ORDER VALUE.
    """
    return True


def _lms_sales_return_sales_free_sequence_enabled() -> bool:
    """Sales|L.M.S.|Purc.|SALES|SALES|Closing truncated-header remap.

    Default ON. Vision often emits bare Sales / Purc. / SALES instead of
    Sales Return / Purc. Return / SALES QTY / SALES Free.
    """
    return True


def _header_is_sales_like(norm: str) -> bool:
    return bool(
        re.search(r"(?i)^(?:sale|sales)(?:\s+(?:qty|quantity|free|fre))?$", norm or "")
        or (norm or "") in {"sale", "sales", "sl", "sq"}
    )


def _header_is_purc_like(norm: str) -> bool:
    return bool(
        re.search(
            r"(?i)^(?:purc|purchase|pur)(?:\s*(?:\.|\s))*(?:ret|rtn|retrun|return)?$",
            norm or "",
        )
        or (norm or "") in {"purc", "pur", "purchase"}
    )


_CALENDAR_MONTH_LMS_NORMS = frozenset(
    {
        "jan",
        "feb",
        "mar",
        "apr",
        "may",
        "jun",
        "jul",
        "aug",
        "sep",
        "oct",
        "nov",
        "dec",
    }
)


def _header_is_calendar_month_lms(header_text: Any) -> bool:
    """True for Sep|Aug-style history bands aliased to LMS (not printed L.M.S.)."""
    return normalize_header(header_text) in _CALENDAR_MONTH_LMS_NORMS


def _lastmon_open_comp_enabled() -> bool:
    """STOCK_HEADER_LASTMON_OPEN_COMP — LASTMON|OPEN|Receipts|Issues band map.

    When Vision collapses COMP/FREE/SALE child headers into repeated parent
    Receipts/Issues labels, assign COMP→purchase, FREE→free_in/out, CUST→
    sales_return, SALE→sales_qty by position after OPEN. Default ON.
    """
    return os.getenv("STOCK_HEADER_LASTMON_OPEN_COMP", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }




def _header_is_receipts_parent_band(norm: str) -> bool:
    compact = re.sub(r"\s+", "", norm or "")
    if not compact:
        return False
    if compact in {"receipts", "receipt", "reciepts", "reciept"}:
        return True
    # Vision often emits "<-----Receipts----->" chrome around the band name.
    return bool(re.fullmatch(r"receipts?", compact)) or (
        "receipt" in compact
        and not any(
            tok in compact
            for tok in ("comp", "free", "repl", "cust", "value", "qty")
        )
    )




def _header_is_issues_parent_band(norm: str) -> bool:
    compact = re.sub(r"\s+", "", norm or "")
    if not compact:
        return False
    if compact in {"issues", "issue"}:
        return True
    return "issue" in compact and not any(
        tok in compact
        for tok in ("sale", "free", "repl", "exp", "eb", "ts", "value", "qty")
    )




def _apply_lastmon_open_comp_band_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> None:
    """Map collapsed Receipts/Issues parent bands on LASTMON|OPEN sheets."""
    if not _lastmon_open_comp_enabled() or len(prelim) < 8:
        return
    has_lms = any(
        c.get("canonical") == "lms"
        or re.search(
            r"(?i)\blastmon\b|\blast\s*mon\b|\blstsl\b|\blms\b",
            str(c.get("header_text") or ""),
        )
        for c in prelim
    )
    open_idx = next(
        (
            i
            for i, c in enumerate(prelim)
            if c.get("canonical") == "opening_qty"
            or normalize_header(c.get("header_text")) in {"open", "opening", "op"}
        ),
        None,
    )
    if not has_lms or open_idx is None:
        return

    i = open_idx + 1
    receipt_run: List[int] = []
    while i < len(prelim) and _header_is_receipts_parent_band(
        normalize_header(prelim[i].get("header_text"))
    ):
        receipt_run.append(i)
        i += 1
    issue_run: List[int] = []
    while i < len(prelim) and _header_is_issues_parent_band(
        normalize_header(prelim[i].get("header_text"))
    ):
        issue_run.append(i)
        i += 1
    # Need collapsed parent bands (not already COMP/FREE/SALE child labels).
    if len(receipt_run) < 3 and len(issue_run) < 3:
        return

    receipt_plan = [
        ("purchase_qty", "purchase", 0.88),
        ("free_in_qty", None, 0.8),
        ("ignore", None, 0.0),  # REPL Co. Replacement
        ("sales_return_qty", "sales_return", 0.8),  # CUST
    ]
    for j, idx in enumerate(receipt_run[:4]):
        canon, group, conf = receipt_plan[j]
        prelim[idx]["canonical"] = canon
        prelim[idx]["group"] = group
        prelim[idx]["is_value"] = False
        prelim[idx]["confidence"] = conf
        prelim[idx]["reason"] = "lastmon_receipts_band"
    issue_plan = [
        ("sales_qty", "sales", 0.88),
        ("free_out_qty", None, 0.8),
        ("ignore", None, 0.0),  # Issues REPL
        ("expiry_damage_qty", "expiry_damage", 0.75),  # E&B
        ("ignore", None, 0.0),  # T&S (or 2nd expiry)
    ]
    for j, idx in enumerate(issue_run[:5]):
        canon, group, conf = issue_plan[j]
        prelim[idx]["canonical"] = canon
        prelim[idx]["group"] = group
        prelim[idx]["is_value"] = False
        prelim[idx]["confidence"] = conf
        prelim[idx]["reason"] = "lastmon_issues_band"
    # Trailing Cl.Stk / Cl.Stk Value after Order is closing money, not a
    # second closing_qty (Vision often drops the word Value).
    for i, col in enumerate(prelim):
        if col.get("canonical") != "order_qty":
            continue
        if i + 1 >= len(prelim):
            break
        nxt = prelim[i + 1]
        n = normalize_header(nxt.get("header_text"))
        compact = re.sub(r"\s+", "", n)
        if not (
            compact.startswith("clstk")
            or compact.startswith("cistk")
            or n.startswith("cl stk")
            or "stkval" in compact
            or "stkvalue" in compact
            or n.endswith("value")
        ):
            continue
        nxt["canonical"] = "closing_value"
        nxt["group"] = "closing"
        nxt["is_value"] = True
        nxt["confidence"] = 0.85
        nxt["reason"] = "lastmon_clstk_value"
        logger.info(
            "STOCK_HEADER_LASTMON_CLSTK_VALUE col=%s text=%r",
            nxt.get("col_index"),
            nxt.get("header_text"),
        )
    logger.info(
        "STOCK_HEADER_LASTMON_OPEN_COMP open_col=%s receipts=%s issues=%s",
        open_idx,
        receipt_run,
        issue_run,
    )
    errors.append(
        {
            "code": "LASTMON_OPEN_COMP_BAND",
            "message": (
                f"Mapped collapsed Receipts({len(receipt_run)})/"
                f"Issues({len(issue_run)}) bands after OPEN"
            ),
            "open_col": open_idx,
        }
    )




def _apply_lms_sales_return_sales_free_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Remap truncated Sales/Purc/SALES around L.M.S. on qty-only grids.

    Pattern: …|Purchase|Sales|L.M.S.|Purc.|SALES|SALES|Closing
      Sales before LMS → sales_return_qty
      Purc after LMS → purchase_return_qty
      first SALES after → sales_qty
      second SALES → free_out_qty

    Calendar-month LMS bands (Sep|Aug|Op|Pur|Sale|Bal|BVal|SVal) must not
    trigger this — Pur stays purchase_qty.
    """
    if not _lms_sales_return_sales_free_sequence_enabled() or len(prelim) < 6:
        return False
    lms_idxs = [
        i
        for i, c in enumerate(prelim)
        if c.get("canonical") == "lms"
        or normalize_header(c.get("header_text"))
        in {"l m s", "lms", "l m s qty", "lms qty"}
    ]
    if not lms_idxs:
        return False
    # Prefer a printed L.M.S. column; month aliases alone are not this pattern.
    literal_lms = [
        i
        for i in lms_idxs
        if not _header_is_calendar_month_lms(prelim[i].get("header_text"))
    ]
    if not literal_lms:
        return False
    lms_i = literal_lms[0]
    # Need a closing column somewhere after LMS.
    if not any(
        prelim[j].get("canonical") == "closing_qty" for j in range(lms_i + 1, len(prelim))
    ):
        return False

    changed = False

    # Sales immediately before LMS → sales return (truncated "Sales Return").
    if lms_i > 0:
        left = prelim[lms_i - 1]
        left_norm = normalize_header(left.get("header_text"))
        if (
            left.get("canonical") in {"sales_qty", "ignore", "sales_return_qty"}
            or _header_is_sales_like(left_norm)
        ) and "free" not in left_norm:
            if left.get("canonical") != "sales_return_qty":
                left["canonical"] = "sales_return_qty"
                left["group"] = "sales_return"
                left["is_value"] = False
                left["confidence"] = max(float(left.get("confidence") or 0.0), 0.92)
                left["reason"] = "lms_bracket_sales_return"
                changed = True

    # After LMS: optional Purc → purchase_return, then SALES → sales, SALES → free.
    after = list(range(lms_i + 1, len(prelim)))
    sales_slots: List[int] = []
    for j in after:
        col = prelim[j]
        canon = str(col.get("canonical") or "")
        norm = normalize_header(col.get("header_text"))
        if canon == "closing_qty" or "closing" in norm or "cl st" in norm:
            break
        if _header_is_purc_like(norm) or (
            canon in {"purchase_qty", "purchase_return_qty", "ignore"}
            and re.search(r"(?i)^purc|purchase|pur\b", norm or "")
        ):
            if canon != "purchase_return_qty":
                col["canonical"] = "purchase_return_qty"
                col["group"] = "purchase_return"
                col["is_value"] = False
                col["confidence"] = max(float(col.get("confidence") or 0.0), 0.92)
                col["reason"] = "lms_bracket_purchase_return"
                changed = True
            continue
        if _header_is_sales_like(norm) or canon in {
            "sales_qty",
            "free_out_qty",
            "ignore",
        }:
            # Bare ignore after LMS only counts when header is sales-like.
            if canon == "ignore" and not _header_is_sales_like(norm):
                continue
            sales_slots.append(j)

    if sales_slots:
        first = prelim[sales_slots[0]]
        if first.get("canonical") != "sales_qty":
            first["canonical"] = "sales_qty"
            first["group"] = "sales"
            first["is_value"] = False
            first["confidence"] = max(float(first.get("confidence") or 0.0), 0.93)
            first["reason"] = "lms_bracket_sales_qty"
            changed = True
        if len(sales_slots) >= 2:
            second = prelim[sales_slots[1]]
            sec_norm = normalize_header(second.get("header_text"))
            if "free" in sec_norm or _header_is_sales_like(sec_norm):
                if second.get("canonical") != "free_out_qty":
                    second["canonical"] = "free_out_qty"
                    second["group"] = "free"
                    second["is_value"] = False
                    second["confidence"] = max(
                        float(second.get("confidence") or 0.0), 0.92
                    )
                    second["reason"] = "lms_bracket_sales_free"
                    changed = True

    if changed:
        logger.info(
            "STOCK_HEADER_LMS_SALES_RETURN_SALES_FREE lms_col=%s remapped",
            prelim[lms_i].get("col_index"),
        )
        errors.append(
            {
                "code": "LMS_SALES_RETURN_SALES_FREE",
                "message": (
                    "Remapped Sales/Purc/SALES around L.M.S. to "
                    "sales_return/purchase_return/sales_qty/free_out"
                ),
                "col_index": prelim[lms_i].get("col_index"),
            }
        )
    return changed


def _promote_order_value_after_closing(prelim: List[Dict[str, Any]]) -> bool:
    """Map ORDER VALUE after closing_qty to closing_value.

    Only when a closing_qty column exists to the left and the header is an
    order+value label (ORDER VALUE / Order|Value). ORDER QTY stays order_qty.
    """
    if not _order_value_after_closing_enabled() or len(prelim) < 2:
        return False
    changed = False
    for i, col in enumerate(prelim):
        if col.get("canonical") not in {"order_qty", "ignore"}:
            continue
        norm = normalize_header(col.get("header_text"))
        sub_norm = normalize_header(col.get("subheader_text") or "")
        combined = normalize_header(
            f"{col.get('header_text') or ''} {col.get('subheader_text') or ''}".strip()
        )
        is_order_value = (
            ("order" in set(_tokens(norm)) or "order" in set(_tokens(combined)))
            and (
                _has_value_marker(norm)
                or _has_value_marker(sub_norm)
                or _has_value_marker(combined)
            )
            and "qty" not in set(_tokens(norm))
            and "qty" not in set(_tokens(combined))
        )
        if not is_order_value:
            continue
        has_closing_left = any(
            prelim[j].get("canonical") == "closing_qty" for j in range(i)
        )
        if not has_closing_left:
            continue
        col["canonical"] = "closing_value"
        col["group"] = "closing"
        col["is_value"] = True
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.92)
        col["reason"] = "order_value_after_closing"
        logger.info(
            "STOCK_HEADER_ORDER_VALUE_AFTER_CLOSING col=%s text=%r -> closing_value",
            col.get("col_index"),
            col.get("header_text"),
        )
        changed = True
    return changed


def _lstsl_close_after_sales_enabled() -> bool:
    """STOCK_HEADER_LSTSL_CLOSE_AFTER_SALES — default ON.

    Vision often misreads printed Close as Open. / Open (footer Open. Value
    bleed) right after Sales on LstSL|Open|Recd|Sales|Close sheets.
    """
    return os.getenv(
        "STOCK_HEADER_LSTSL_CLOSE_AFTER_SALES", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _l_sales_cur_sls_pair_enabled() -> bool:
    """STOCK_HEADER_L_SALES_CUR_SLS — L.Sales=LMS when Cur.Sls also prints.

    Default ON. Kill switch STOCK_HEADER_L_SALES_CUR_SLS=false.
    """
    return os.getenv("STOCK_HEADER_L_SALES_CUR_SLS", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _header_is_l_sales(norm: str) -> bool:
    compact = re.sub(r"\s+", "", norm or "")
    return compact in {"lsales", "lsale"} or norm in {"l sales", "l sale"}


def _header_is_cur_sls(norm: str) -> bool:
    compact = re.sub(r"\s+", "", norm or "")
    return compact in {
        "cursls",
        "cursales",
        "currentsls",
        "currentsales",
    } or norm in {
        "cur sls",
        "cur sales",
        "current sls",
        "current sales",
    }


def _apply_l_sales_cur_sls_pair(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """When L.Sales and Cur.Sls both print, L.Sales is LMS and Cur.Sls is sales.

    Bare L.Sales alone still follows alias scoring (may remain sales_qty).
    Never invents columns; only rewrites printed headers that match.
    """
    del errors  # signature matches neighbouring apply_* helpers
    if not _l_sales_cur_sls_pair_enabled() or not prelim:
        return False
    l_idxs = [
        i
        for i, c in enumerate(prelim)
        if _header_is_l_sales(normalize_header(c.get("header_text")))
    ]
    cur_idxs = [
        i
        for i, c in enumerate(prelim)
        if _header_is_cur_sls(normalize_header(c.get("header_text")))
    ]
    if not l_idxs or not cur_idxs:
        return False
    for i in l_idxs:
        col = prelim[i]
        col["group"] = "lms"
        col["canonical"] = "lms"
        col["is_value"] = False
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.95)
        col["reason"] = "l_sales_cur_sls_pair_lms"
    for i in cur_idxs:
        col = prelim[i]
        col["group"] = "sales"
        col["canonical"] = "sales_qty"
        col["is_value"] = False
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.95)
        col["reason"] = "l_sales_cur_sls_pair_sales"
    logger.info(
        "STOCK_HEADER_L_SALES_CUR_SLS l_sales=%s cur_sls=%s -> lms+sales_qty",
        [prelim[i].get("col_index") for i in l_idxs],
        [prelim[i].get("col_index") for i in cur_idxs],
    )
    return True


def _looks_like_lstsl_open_recd_headers(prelim: List[Dict[str, Any]]) -> bool:
    blob = " ".join(
        normalize_header(c.get("header_text")) for c in prelim if isinstance(c, dict)
    )
    if not re.search(r"\blstsl\b|\blst\s*sl\b|\blms\b", blob):
        return False
    canons = {c.get("canonical") for c in prelim if isinstance(c, dict)}
    return {"opening_qty", "purchase_qty", "sales_qty"}.issubset(canons)


def _apply_lstsl_close_after_sales(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Map the column immediately after Sales → closing_qty on LstSL sheets.

    Only when Close is missing. Accepts duplicate Open / Open. / ignore / a
    wrongly valued Sales label — never invents a column index.
    """
    if not _lstsl_close_after_sales_enabled():
        return False
    if not _looks_like_lstsl_open_recd_headers(prelim):
        return False
    if any(c.get("canonical") == "closing_qty" for c in prelim):
        return False
    sales_i = next(
        (
            i
            for i, c in enumerate(prelim)
            if c.get("canonical") == "sales_qty" and not c.get("is_value")
        ),
        None,
    )
    if sales_i is None or sales_i + 1 >= len(prelim):
        return False
    nxt = prelim[sales_i + 1]
    nxt_norm = normalize_header(nxt.get("header_text"))
    nxt_canon = nxt.get("canonical")
    # Typical misreads of Close: second Open / Open. / bare Sales (Order) /
    # Value / already-ignored duplicate.
    open_like = bool(re.match(r"^open(?:ing)?\.?$", nxt_norm or ""))
    allow = (
        nxt_canon in {"ignore", "opening_qty", "sales_qty", "sales_value", None}
        or open_like
        or nxt_norm in {"value", "order", "ord"}
    )
    if not allow:
        return False
    nxt["canonical"] = "closing_qty"
    nxt["group"] = "closing"
    nxt["is_value"] = False
    nxt["confidence"] = max(float(nxt.get("confidence") or 0.0), 0.9)
    nxt["reason"] = "lstsl_close_after_sales"
    logger.info(
        "STOCK_HEADER_LSTSL_CLOSE_AFTER_SALES col=%s text=%r",
        nxt.get("col_index"),
        nxt.get("header_text"),
    )
    errors.append(
        {
            "code": "LSTSL_CLOSE_AFTER_SALES",
            "message": (
                f"Mapped col_index={nxt.get('col_index')} "
                f"({nxt.get('header_text')!r}) to closing_qty after Sales"
            ),
            "col_index": nxt.get("col_index"),
        }
    )
    return True


# Between Op.Stock and Cl.Stock on Group Wise Sales (qty columns only).
_GROUP_WISE_MID_CANONICALS: Tuple[str, ...] = (
    "purchase_qty",
    "free_in_qty",
    "purchase_return_qty",
    "ignore",  # Purchase Ret Free
    "sales_return_qty",
    "ignore",  # Sales Ret Free
    "sales_qty",
    "free_out_qty",
)

# Between OpValue and Cl.Stock on Group Wise Sales with printed money columns.
# Full money grid: Purchase Qty|Free|Value|Rtn Qty then Sales Qty|Free|Value.
# Vision often flattens those into bare Purchase/Free/Purchase/Qty/Sales/Sales
# labels; when Rtn is present the mid span is 7 columns, not 6.
_GROUP_WISE_OPVALUE_MID_CANONICALS: Tuple[str, ...] = (
    "purchase_qty",
    "free_in_qty",
    "purchase_value",
    "purchase_return_qty",
    "sales_qty",
    "free_out_qty",
    "sales_value",
)
# Older / qty-collapsed OpValue grids omit Purchase Rtn between Value and Sales.
_GROUP_WISE_OPVALUE_MID_CANONICALS_NO_RTN: Tuple[str, ...] = (
    "purchase_qty",
    "free_in_qty",
    "purchase_value",
    "sales_qty",
    "free_out_qty",
    "sales_value",
)


def _header_norm_tokens(text: Any) -> str:
    return normalize_header(text)


def _looks_like_group_wise_sales_headers(prelim: Sequence[Dict[str, Any]]) -> bool:
    """True for Op.Stock + Strength/Purchase/Free + repeated Sales + Cl.Stock."""
    norms = [_header_norm_tokens(c.get("header_text")) for c in prelim]
    if not norms:
        return False
    has_strength = any(n == "strength" for n in norms)
    has_op = any(
        n in {"op", "op.", "op stock", "op.stock", "opening", "opening stock", "opn"}
        or n.startswith("op ")
        or n.startswith("op.")
        for n in norms
    )
    has_cl = any(
        "cl.stock" in n
        or n in {"cl stock", "closing", "closing stock", "clstock", "cls"}
        or n.startswith("cl.stock")
        for n in norms
    )
    # Repeated bare Sales (Group Wise). Do not count SALE QTY|VALUE|FREE
    # labeled bands — those are MR Report / saleable qty|value|free grids.
    bare_sales = sum(1 for n in norms if n in {"sale", "sales"})
    purchase_like = sum(
        1
        for n in norms
        if "purchase" in n or n in {"free", "pur", "purc"}
    )
    if not (has_op and has_cl and bare_sales >= 3):
        return False
    return bool(has_strength or purchase_like >= 2)


def _apply_group_wise_sales_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Map Group Wise Op/Purchase/Free/Ret/Sales/Cl.Stock column order.

    Does not invent values — only renames columns so duplicate bare Sales /
    Purchase headers do not collapse onto the first hit.
    """
    if not _group_wise_sales_sequence_enabled():
        return False
    if not _looks_like_group_wise_sales_headers(prelim):
        return False

    op_i = next(
        (
            i
            for i, c in enumerate(prelim)
            if c.get("canonical") == "opening_qty"
            or (
                c.get("group") == "opening"
                and not c.get("is_value")
            )
        ),
        None,
    )
    cl_i = next(
        (
            i
            for i, c in enumerate(reversed(prelim))
            if c.get("canonical") == "closing_qty"
            or (
                c.get("group") == "closing"
                and not c.get("is_value")
            )
        ),
        None,
    )
    if cl_i is not None:
        cl_i = len(prelim) - 1 - cl_i
    if op_i is None or cl_i is None or cl_i <= op_i + 1:
        return False

    mid = list(range(op_i + 1, cl_i))
    if len(mid) < 6:
        return False
    # Use the rightmost len(_GROUP_WISE_MID_CANONICALS) mid columns when Vision
    # emits an extra Free/Purchase fragment before the classic block.
    roles = list(_GROUP_WISE_MID_CANONICALS)
    if len(mid) > len(roles):
        mid = mid[-len(roles) :]
    elif len(mid) < len(roles):
        roles = roles[: len(mid)]
        # Prefer keeping sales_qty + free_out at the end of a short mid span.
        if len(roles) >= 2:
            roles[-2] = "sales_qty"
            roles[-1] = "free_out_qty"

    for idx, canon in zip(mid, roles):
        col = prelim[idx]
        col["canonical"] = canon
        col["is_value"] = False
        col["confidence"] = 0.92
        col["reason"] = "group_wise_sales_sequence"
        if canon == "purchase_qty":
            col["group"] = "purchase"
        elif canon == "sales_qty":
            col["group"] = "sales"
        elif canon == "sales_return_qty":
            col["group"] = "sales_return"
        elif canon == "purchase_return_qty":
            col["group"] = "purchase_return"
        elif canon in {"free_in_qty", "free_out_qty"}:
            col["group"] = "free"
        else:
            col["group"] = None

    prelim[op_i]["canonical"] = "opening_qty"
    prelim[op_i]["group"] = "opening"
    prelim[op_i]["is_value"] = False
    prelim[op_i]["confidence"] = max(float(prelim[op_i].get("confidence") or 0.0), 0.92)
    prelim[op_i]["reason"] = "group_wise_sales_sequence"
    prelim[cl_i]["canonical"] = "closing_qty"
    prelim[cl_i]["group"] = "closing"
    prelim[cl_i]["is_value"] = False
    prelim[cl_i]["confidence"] = max(float(prelim[cl_i].get("confidence") or 0.0), 0.92)
    prelim[cl_i]["reason"] = "group_wise_sales_sequence"

    logger.info(
        "STOCK_HEADER_GROUP_WISE_SEQUENCE op_col=%s cl_col=%s mid=%s",
        prelim[op_i].get("col_index"),
        prelim[cl_i].get("col_index"),
        [(prelim[i].get("col_index"), roles[j]) for j, i in enumerate(mid)],
    )
    errors.append(
        {
            "code": "GROUP_WISE_SALES_SEQUENCE",
            "message": (
                f"Assigned Group Wise Sales mid columns op={prelim[op_i].get('col_index')} "
                f"cl={prelim[cl_i].get('col_index')}"
            ),
            "op_col": prelim[op_i].get("col_index"),
            "cl_col": prelim[cl_i].get("col_index"),
        }
    )
    return True


def _already_has_purchase_sales_qty_value_pairs(
    prelim: Sequence[Dict[str, Any]],
) -> bool:
    """True when Purchase/Sales already resolved as qty+value (not Free mid).

    Opening|Purchase|Sales|Free/Retn|Closing with Qty|value children already
    yield purchase_qty/purchase_value/sales_qty/sales_value. Group Wise
    OpValue remaps that mid span to Purchase|Free|Value|Sales|Free|Value and
    parks purchase money under free_in_qty / sales money under sales_qty.
    """
    canons = {
        str(c.get("canonical") or "")
        for c in prelim
        if isinstance(c, dict)
    }
    return {
        "purchase_qty",
        "purchase_value",
        "sales_qty",
        "sales_value",
    }.issubset(canons)


def _qty_value_then_free_already_ordered(
    prelim: Sequence[Dict[str, Any]],
) -> bool:
    """True when Free sits after Qty|Value (MR Report), not between them (OpValue).

    Purchase Qty|Purchase Value|Pur Free and Sale Qty|Sale Value|Sale Free are
    already correct. Purchase|Free|Value still needs Group Wise OpValue remap.
    """
    canons = [
        str(c.get("canonical") or "")
        for c in prelim
        if isinstance(c, dict)
    ]

    def _ordered(qty: str, value: str, free: str) -> bool:
        if qty not in canons or value not in canons or free not in canons:
            return False
        return canons.index(qty) < canons.index(value) < canons.index(free)

    return _ordered("purchase_qty", "purchase_value", "free_in_qty") or _ordered(
        "sales_qty", "sales_value", "free_out_qty"
    )


def _looks_like_group_wise_opvalue_headers(prelim: Sequence[Dict[str, Any]]) -> bool:
    """True for Op.Stock|OpValue|…|Cl.Stock|ClValue Group Wise money grids."""
    canons = [str(c.get("canonical") or "") for c in prelim if isinstance(c, dict)]
    norms = [_header_norm_tokens(c.get("header_text")) for c in prelim]
    has_opvalue_text = any(
        n in {"opvalue", "op value"} or "opvalue" in n.replace(" ", "")
        for n in norms
    )
    has_free_mid = bool({"free_in_qty", "free_out_qty"} & set(canons)) or any(
        n in {"free", "purchase free", "sales free", "sale free"} or "free" in n
        for n in norms
    )
    # Already-paired Qty|value movement columns must not be rewritten as
    # Purchase|Free|Value (Stock Statement Opening/Purchase/Sales grids).
    # OpValue Free-mid sheets (Purchase|Free|Value) still need the sequence
    # when free sits BETWEEN qty and value. MR Report style
    # Purchase Qty|Purchase Value|Pur Free already has value-then-free order
    # and must keep printed aliases (prerana skip + Sahil Free-mid exception).
    if _already_has_purchase_sales_qty_value_pairs(prelim) and not has_opvalue_text:
        if (not has_free_mid) or _qty_value_then_free_already_ordered(prelim):
            logger.info(
                "STOCK_HEADER_GROUP_WISE_OPVALUE_SKIP already_paired_qty_value"
            )
            return False
    has_cl_stock_text = any(
        n in {"cl stock", "cl.stock", "clstock", "closing stock"}
        or ("cl stock" in n and "val" not in n)
        for n in norms
    )
    has_cl_value_text = any(
        n in {"cl value", "clvalue", "cl val", "clval", "cl. value"}
        or (n.startswith("cl") and "val" in n)
        for n in norms
    )
    # Text anchors are enough: Cl.Stock is sometimes mis-labeled closing_value
    # and CL.Value ignore before this remap runs, so canon checks alone miss.
    if not (
        has_opvalue_text
        or "opening_value" in canons
    ):
        return False
    if not (
        (has_cl_stock_text and has_cl_value_text)
        or ("closing_qty" in canons and "closing_value" in canons)
    ):
        return False
    if "opening_qty" not in canons and not any(
        n in {"op stock", "op.stock", "opening stock", "opn"}
        or n.startswith("op ")
        for n in norms
    ):
        return False
    has_strength = any(n == "strength" for n in norms)
    purchase_like = sum(
        1 for n in norms if "purchase" in n or n in {"free", "pur", "purc", "qty"}
    )
    sales_like = sum(
        1
        for n in norms
        if n == "sales"
        or n.startswith("sales ")
        or n.startswith("sale ")
        or n in {"sale", "sales qty", "sales free"}
    )
    return bool(has_strength or purchase_like >= 2) and sales_like >= 1


def _apply_group_wise_opvalue_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Map OpValue Group Wise mid columns: Purchase|Free|Value|Sales|Free|Value.

    Vision flattens those into bare Purchase/Free/Purchase/Qty/Sales/Sales.
    Only renames columns — never invents values.
    """
    if not _group_wise_opvalue_sequence_enabled():
        return False
    if not _looks_like_group_wise_opvalue_headers(prelim):
        return False

    ov_i = next(
        (
            i
            for i, c in enumerate(prelim)
            if c.get("canonical") == "opening_value" or (
                c.get("group") == "opening" and c.get("is_value")
            )
        ),
        None,
    )
    # Prefer printed Cl.Stock text over a trailing ClValue that sometimes
    # inherits as closing_qty and pulls mid one column too far right.
    cl_i = next(
        (
            i
            for i, c in enumerate(prelim)
            if _header_norm_tokens(c.get("header_text"))
            in {"cl stock", "cl.stock", "clstock", "closing stock", "cls stock"}
            or (
                "cl stock" in _header_norm_tokens(c.get("header_text"))
                and "val" not in _header_norm_tokens(c.get("header_text"))
            )
        ),
        None,
    )
    if cl_i is None:
        cl_i = next(
            (
                i
                for i, c in enumerate(reversed(prelim))
                if c.get("canonical") == "closing_qty"
                or (c.get("group") == "closing" and not c.get("is_value"))
            ),
            None,
        )
        if cl_i is not None:
            cl_i = len(prelim) - 1 - cl_i
    if ov_i is None or cl_i is None or cl_i <= ov_i + 1:
        return False
    # Ensure Cl.Stock is qty and the following money header is closing_value.
    if 0 <= cl_i < len(prelim):
        prelim[cl_i]["canonical"] = "closing_qty"
        prelim[cl_i]["group"] = "closing"
        prelim[cl_i]["is_value"] = False
        prelim[cl_i]["confidence"] = max(
            float(prelim[cl_i].get("confidence") or 0.0), 0.93
        )
        prelim[cl_i]["reason"] = "group_wise_opvalue_sequence"
    if cl_i + 1 < len(prelim):
        right = prelim[cl_i + 1]
        right_norm = _header_norm_tokens(right.get("header_text"))
        if (
            "val" in right_norm
            or right.get("canonical")
            in {"closing_value", "value_marker", "ignore"}
            or right_norm in {"cl value", "clvalue", "cl val", "clval"}
        ):
            right["canonical"] = "closing_value"
            right["group"] = "closing"
            right["is_value"] = True
            right["confidence"] = max(float(right.get("confidence") or 0.0), 0.93)
            right["reason"] = "group_wise_opvalue_sequence"

    mid = list(range(ov_i + 1, cl_i))
    if len(mid) < 4:
        return False
    # Prefer the 7-col Pur|Free|Val|Rtn|Sales|Free|Val map when the mid span
    # is wide enough. When Vision collapses Purchase Rtn out of a money grid
    # (exactly 6 mid cols = Pur|Free|Val|Sales|Free|Val), INSERT the missing
    # Rtn column — never remap Sales into the Rtn slot.
    inserted_rtn = False
    if len(mid) == 6 and "purchase_return_qty" not in {
        str(prelim[i].get("canonical") or "") for i in mid
    }:
        # Insert after the 3rd mid column (Purchase Value position).
        insert_at = mid[2] + 1
        for col in prelim:
            if not isinstance(col, dict):
                continue
            try:
                ci = int(col.get("col_index"))
            except (TypeError, ValueError):
                continue
            if ci >= insert_at:
                col["col_index"] = ci + 1
        prelim.insert(
            insert_at,
            {
                "col_index": insert_at,
                "header_text": "Purchase Rtn. Qty",
                "canonical": "purchase_return_qty",
                "group": "purchase_return",
                "is_value": False,
                "confidence": 0.92,
                "reason": "group_wise_opvalue_insert_rtn",
                "synthetic": True,
                "source": "resolver",
            },
        )
        inserted_rtn = True
        # Refresh anchors after insert.
        ov_i = next(
            (
                i
                for i, c in enumerate(prelim)
                if c.get("canonical") == "opening_value"
                or (c.get("group") == "opening" and c.get("is_value"))
            ),
            ov_i,
        )
        cl_i = next(
            (
                i
                for i, c in enumerate(prelim)
                if c.get("canonical") == "closing_qty"
                or (
                    _header_norm_tokens(c.get("header_text"))
                    in {"cl stock", "cl.stock", "clstock", "closing stock", "cls stock"}
                )
            ),
            cl_i + 1 if isinstance(cl_i, int) and cl_i >= insert_at else cl_i,
        )
        mid = list(range(ov_i + 1, cl_i))
        logger.info(
            "STOCK_HEADER_GROUP_WISE_OPVALUE_INSERT_RTN at_col=%s mid_len=%s",
            insert_at,
            len(mid),
        )
        errors.append(
            {
                "code": "GROUP_WISE_OPVALUE_INSERT_RTN",
                "message": (
                    "Inserted missing Purchase Rtn. Qty column into "
                    "Group Wise OpValue mid span"
                ),
                "col_index": insert_at,
            }
        )
    if len(mid) >= 7:
        roles = list(_GROUP_WISE_OPVALUE_MID_CANONICALS)
    else:
        roles = list(_GROUP_WISE_OPVALUE_MID_CANONICALS_NO_RTN)
    dropped_i: Optional[int] = None
    # Only drop an extra mid Purchase when headers are wider than the usual
    # OpValue grid. Dropping on a tight header list shifts Sales/Cl left and
    # parks free qty under sales_qty / money under free_out.
    if len(mid) == len(roles) + 1 and len(prelim) >= 13:
        purchase_like = [
            i
            for i in mid
            if "purchase" in _header_norm_tokens(prelim[i].get("header_text"))
            or _header_norm_tokens(prelim[i].get("header_text"))
            in {"pur", "purc", "qty"}
        ]
        # Keep an explicit Purchase Rtn / Ret column — never drop it as "extra".
        rtn_like = [
            i
            for i in purchase_like
            if re.search(
                r"\b(?:rtn|ret|return)\b",
                _header_norm_tokens(prelim[i].get("header_text")),
            )
        ]
        drop_candidates = [i for i in purchase_like if i not in rtn_like]
        if len(purchase_like) >= 4 and drop_candidates:
            dropped_i = drop_candidates[-1]
            mid = [i for i in mid if i != dropped_i]
    if len(mid) > len(roles):
        # Prefer Sales|Free|Value|… immediately left of Cl.Stock.
        mid = mid[-len(roles) :]
    elif len(mid) < len(roles):
        # Prefer keeping sales_qty / free_out / sales_value at the end.
        roles = roles[-len(mid) :]

    for idx, canon in zip(mid, roles):
        col = prelim[idx]
        col["canonical"] = canon
        col["is_value"] = canon.endswith("_value")
        col["confidence"] = 0.93
        col["reason"] = "group_wise_opvalue_sequence"
        if canon in {"purchase_qty", "purchase_value"}:
            col["group"] = "purchase"
        elif canon == "purchase_return_qty":
            col["group"] = "purchase_return"
        elif canon in {"sales_qty", "sales_value"}:
            col["group"] = "sales"
        elif canon in {"free_in_qty", "free_out_qty"}:
            col["group"] = "free"
        else:
            col["group"] = None

    # Drop extra Purchase and compact col_index so cells[i] stay aligned.
    if dropped_i is not None:
        drop_col = int(prelim[dropped_i].get("col_index") or dropped_i)
        new_prelim: List[Dict[str, Any]] = []
        for i, col in enumerate(prelim):
            if i == dropped_i:
                continue
            entry = dict(col)
            try:
                ci = int(entry.get("col_index"))
            except (TypeError, ValueError):
                new_prelim.append(entry)
                continue
            if ci > drop_col:
                entry["col_index"] = ci - 1
            new_prelim.append(entry)
        prelim[:] = new_prelim
        logger.info(
            "STOCK_HEADER_GROUP_WISE_OPVALUE_DROP_PURCHASE col=%s",
            drop_col,
        )
        # Refresh anchors after compacting.
        ov_i = next(
            (
                i
                for i, c in enumerate(prelim)
                if c.get("canonical") == "opening_value"
            ),
            ov_i,
        )
        cl_i = next(
            (
                i
                for i, c in enumerate(prelim)
                if c.get("canonical") == "closing_qty"
            ),
            cl_i,
        )

    logger.info(
        "STOCK_HEADER_GROUP_WISE_OPVALUE_SEQUENCE ov_col=%s cl_col=%s mid=%s",
        prelim[ov_i].get("col_index") if 0 <= ov_i < len(prelim) else None,
        prelim[cl_i].get("col_index") if 0 <= cl_i < len(prelim) else None,
        roles,
    )
    errors.append(
        {
            "code": "GROUP_WISE_OPVALUE_SEQUENCE",
            "message": (
                f"Assigned Group Wise OpValue mid columns "
                f"ov={prelim[ov_i].get('col_index') if 0 <= ov_i < len(prelim) else None} "
                f"cl={prelim[cl_i].get('col_index') if 0 <= cl_i < len(prelim) else None}"
            ),
            "ov_col": prelim[ov_i].get("col_index") if 0 <= ov_i < len(prelim) else None,
            "cl_col": prelim[cl_i].get("col_index") if 0 <= cl_i < len(prelim) else None,
        }
    )
    return True


def _apply_multi_stock_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Map repeated bare STOCK headers: first→opening_qty, last→closing_qty.

    Also treats adjacent SALES + QTY as a section label + sales_qty (Vision
    splits multi-line 'SALES QTY' into two columns; values sit under QTY).
    """
    if not _multi_stock_enabled():
        return False

    stock_idxs: List[int] = []
    for i, col in enumerate(prelim):
        norm = normalize_header(col.get("header_text"))
        if norm != "stock":
            continue
        canon = str(col.get("canonical") or "ignore")
        reason = str(col.get("reason") or "")
        # Only remappable bare STOCK (medica_stock / closing / still unknown).
        if canon not in {"closing_qty", "opening_qty", "ignore"} and reason != "medica_stock":
            continue
        stock_idxs.append(i)

    applied = False
    if len(stock_idxs) >= 2:
        first_i = stock_idxs[0]
        last_i = stock_idxs[-1]
        prelim[first_i]["canonical"] = "opening_qty"
        prelim[first_i]["group"] = "opening"
        prelim[first_i]["is_value"] = False
        prelim[first_i]["confidence"] = max(
            float(prelim[first_i].get("confidence") or 0.0), 0.9
        )
        prelim[first_i]["reason"] = "multi_stock_opening"
        prelim[last_i]["canonical"] = "closing_qty"
        prelim[last_i]["group"] = "closing"
        prelim[last_i]["is_value"] = False
        prelim[last_i]["confidence"] = max(
            float(prelim[last_i].get("confidence") or 0.0), 0.9
        )
        prelim[last_i]["reason"] = "multi_stock_closing"
        for mid_i in stock_idxs[1:-1]:
            prelim[mid_i]["canonical"] = "ignore"
            prelim[mid_i]["group"] = None
            prelim[mid_i]["confidence"] = 0.0
            prelim[mid_i]["reason"] = "multi_stock_middle"
        logger.info(
            "STOCK_HEADER_MULTI_STOCK opening_col=%s closing_col=%s middle=%s",
            prelim[first_i]["col_index"],
            prelim[last_i]["col_index"],
            ",".join(str(prelim[i]["col_index"]) for i in stock_idxs[1:-1]) or "-",
        )
        errors.append(
            {
                "code": "MULTI_STOCK_SEQUENCE",
                "message": (
                    f"Bare STOCK columns: opening at col_index="
                    f"{prelim[first_i]['col_index']}, closing at "
                    f"col_index={prelim[last_i]['col_index']}"
                ),
                "opening_col": prelim[first_i]["col_index"],
                "closing_col": prelim[last_i]["col_index"],
            }
        )
        applied = True

    # SALES | QTY. → section label + sales_qty (values under QTY).
    _qty_norms = frozenset({"qty", "quantity", "qnty", "qty."})
    for i, col in enumerate(prelim):
        if i + 1 >= len(prelim):
            break
        left_norm = normalize_header(col.get("header_text"))
        right_norm = normalize_header(prelim[i + 1].get("header_text"))
        if left_norm not in {"sales", "sale"}:
            continue
        if right_norm not in _qty_norms:
            continue
        if str(col.get("canonical") or "") not in {"sales_qty", "sales_value", "ignore"}:
            continue
        right = prelim[i + 1]
        right_canon = str(right.get("canonical") or "ignore")
        if right_canon not in {"ignore", "sales_qty", "value_marker"}:
            continue
        col["canonical"] = "ignore"
        col["group"] = "sales"
        col["confidence"] = 0.0
        col["reason"] = "sales_section_label"
        right["canonical"] = "sales_qty"
        right["group"] = "sales"
        right["is_value"] = False
        right["confidence"] = max(float(right.get("confidence") or 0.0), 0.9)
        right["reason"] = "sales_qty_after_sales_label"
        logger.info(
            "STOCK_HEADER_MULTI_STOCK sales_qty_pair label_col=%s qty_col=%s",
            col.get("col_index"),
            right.get("col_index"),
        )
        applied = True

    return applied


def _glued_stock_header_prefers_qty(norm: str, group: str) -> bool:
    """Vision often glues 'Opening stock' + 'Value' into one qty-column header.

    Exact value phrases (opening value / op val) stay values. Headers that still
    carry a stock/qty noun with a glued Value token map to qty.
    """
    if not _ignore_non_qty_headers_enabled():
        return False
    if group not in {"opening", "closing"}:
        return False
    if _direct_value_field(norm):
        return False
    tokens = set(_tokens(norm))
    compact = re.sub(r"\s+", "", norm)
    if tokens & {"stock", "sto", "stoc", "stk", "qty", "quantity", "qnty"}:
        return True
    return any(tok in compact for tok in ("stock", "sto", "stoc", "stk"))


def _build_column_bands(
    centers: Sequence[Tuple[int, float, str]],
    pitch: float,
) -> List[Dict[str, Any]]:
    """Build [x0, x1] bands from sorted (col_index, x_center, canonical).

    Boundaries are midpoints between neighbouring centres. A small dead zone
    around each midpoint mirrors the old equidistant AMBIGUOUS_CELL behaviour.
    """
    ordered = sorted(centers, key=lambda t: t[1])
    n = len(ordered)
    if n == 0:
        return []
    half_dead = max(0.0, 0.05 * float(pitch or 50.0))
    bands: List[Dict[str, Any]] = []
    for i, (idx, xc, canon) in enumerate(ordered):
        if i == 0:
            left_mid = float("-inf")
        else:
            left_mid = (ordered[i - 1][1] + xc) / 2.0
        if i == n - 1:
            right_mid = float("inf")
        else:
            right_mid = (xc + ordered[i + 1][1]) / 2.0
        x0 = left_mid if left_mid == float("-inf") else left_mid + half_dead
        x1 = right_mid if right_mid == float("inf") else right_mid - half_dead
        if x1 < x0:
            # Degenerate pitch — fall back to a thin band around the centre.
            x0, x1 = xc - half_dead, xc + half_dead
        bands.append(
            {
                "col_index": int(idx),
                "canonical": canon,
                "x_center": float(xc),
                "x0": float(x0),
                "x1": float(x1),
                "left_mid": float(left_mid),
                "right_mid": float(right_mid),
            }
        )
    return bands


_QTY_VALUE_CANONS = frozenset(
    {
        "opening_qty",
        "opening_value",
        "purchase_qty",
        "purchase_value",
        "sales_qty",
        "sales_value",
        "closing_qty",
        "closing_value",
        "sales_return_qty",
        "purchase_return_qty",
        "expiry_damage_qty",
        "total_qty",
        "free_in_qty",
        "free_out_qty",
        "order_qty",
        "rate",
    }
)

_UNIT_PACK_RE = re.compile(
    r"^\(?[A-Z]?\d+(?:\.\d+)?\s*"
    r"(?:\*\s*\d+(?:\.\d+)?)?\s*"
    r"(?:TAB|TABS|ML|MG|CAP|SYP|INJ|DS|['’;]?S|GR|GM|GRM|G|PH|UNT)\)?$",
    re.I,
)


def _header_peel_pack_in_qty_enabled() -> bool:
    """Peel pack tokens that landed in a qty/value band (60'S / 30ML / HIM).

    Default ON. Same generic rule as Vision unlabeled-pack peel: a pack word
    under OPENING must not collide with the printed opening qty.
    """
    return os.getenv(
        "STOCK_HEADER_PEEL_PACK_IN_QTY", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


def _unit_pack_token(text: Any) -> bool:
    t = str(text or "").strip().rstrip(".,-_")
    if not t:
        return False
    if _UNIT_PACK_RE.fullmatch(t):
        return True
    if re.fullmatch(r"\d+(?:\.\d+)?\s*[xX*]\s*\S+", t):
        return True
    return bool(
        re.fullmatch(
            r"\d+\s*\*\s*\d+(?:\.\d+)?\s*(?:ML|MG|GM|G|GRM|GR|TAB|TABS|CAP|UNT)?",
            t,
            re.I,
        )
    )


_QTY_UNIT_LABELS = frozenset(
    {
        "nos",
        "no",
        "pcs",
        "pc",
        "qty",
        "qnty",
        "unit",
        "units",
        "each",
        "ea",
    }
)


def _is_qty_unit_label(text: Any) -> bool:
    t = str(text or "").strip().rstrip(".,")
    return bool(t) and t.lower() in _QTY_UNIT_LABELS


def _peel_pack_from_qty_texts(texts: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Split pack-like tokens out of a qty/value bucket."""
    packs: List[str] = []
    rest: List[str] = []
    for t in texts:
        # Repeated unit labels (NOs / PCS) are not pack sizes.
        if _is_qty_unit_label(t):
            continue
        # Batch type markers (I / II / BATCH) are never packing.
        if _is_batch_type_marker_token(t):
            continue
        if _unit_pack_token(t):
            packs.append(t)
        else:
            rest.append(t)
    if not packs and len(texts) >= 2:
        letter = [
            t
            for t in texts
            if re.fullmatch(r"[A-Za-z]{2,6}", str(t or "").strip())
            and not _is_qty_unit_label(t)
            and not _is_batch_type_marker_token(t)
        ]
        numeric = [
            t
            for t in texts
            if re.fullmatch(r"-?\d+(?:[.,]\d+)?", str(t or "").strip().replace(",", ""))
        ]
        unit_only = [t for t in texts if _is_qty_unit_label(t)]
        batch_only = [t for t in texts if _is_batch_type_marker_token(t)]
        if letter and numeric and len(letter) + len(numeric) + len(unit_only) + len(
            batch_only
        ) == len(texts):
            return letter, numeric
        # Truncated pack fragments (10M from 10ML, 100M from 100ML) are not
        # unit tokens and not letter-only. Keep printed numbers; peel the rest.
        numbers: List[str] = []
        others: List[str] = []
        for t in texts:
            if _is_qty_unit_label(t) or _is_batch_type_marker_token(t):
                continue
            if parse_number(t) is not None:
                numbers.append(t)
            else:
                others.append(t)
        if numbers and others:
            return others, numbers
        if numbers and not others:
            return [], numbers
    return packs, rest


def _is_batch_type_marker_token(text: Any) -> bool:
    """True for batch/type labels accidentally peeled from qty cells (not packs).

    Includes bare type letters such as ``I`` / ``II`` next to a qty (batch type),
    which must never become packing.
    """
    raw = str(text or "").strip()
    if not raw:
        return False
    compact = re.sub(r"[^a-z0-9]+", "", raw.casefold())
    if compact in {
        "batch",
        "batchno",
        "batchnum",
        "batchnumber",
        "bno",
        "type",
        "sch",
        "schedule",
        "scheme",
    }:
        return True
    # Single Roman / Latin batch-type markers (I, II, III, A, B…).
    if re.fullmatch(r"(?i)[ivx]{1,4}", raw) or re.fullmatch(r"(?i)[a-z]", raw):
        return True
    return bool(
        re.fullmatch(r"(?i)batch(?:\s*(?:no|num|number|#))?\.?", raw)
        or re.fullmatch(r"(?i)b\.?\s*no\.?", raw)
    )


def _stash_peeled_pack(fields: Dict[str, Optional[str]], packs: Sequence[str]) -> None:
    cleaned = [
        p
        for p in packs
        if p and not _is_batch_type_marker_token(p)
    ]
    token = " ".join(cleaned).strip()
    if not token:
        return
    existing = str(fields.get("pack") or "").strip()
    fields["pack"] = f"{existing} {token}".strip() if existing else token
    logger.info("STOCK_HEADER_PEEL_PACK_IN_QTY pack=%r", token)


def _finalize_qty_bucket(
    texts: List[str],
    canon: str,
    fields: Dict[str, Optional[str]],
    errors: List[Dict[str, Any]],
    col_index: int,
) -> None:
    """Write one column bucket, peeling unlabeled pack tokens out of qty cells."""
    if not texts:
        fields.setdefault(canon, None)
        return
    if (
        _header_peel_pack_in_qty_enabled()
        and canon in _QTY_VALUE_CANONS
    ):
        packs, rest = _peel_pack_from_qty_texts(texts)
        if packs:
            _stash_peeled_pack(fields, packs)
            texts = rest
        if not texts:
            fields[canon] = None
            return
        if len(texts) == 1:
            fields[canon] = texts[0]
            return
    if len(texts) == 1:
        fields[canon] = texts[0]
        return
    if canon == "product_name":
        fields[canon] = " ".join(t for t in texts if t).strip() or None
        return
    # Pack column often gets "60'S" twice (name pack + pack col) or
    # "100"+"100G". Prefer the unit-bearing / rightmost token over None.
    # "1"+"JAR" and "100"+"ML" are one printed pack split into two words.
    if canon == "pack":
        _pack_unit_words = {
            "jar",
            "ml",
            "gm",
            "gms",
            "g",
            "mg",
            "kg",
            "gr",
            "grm",
            "tab",
            "tabs",
            "cap",
            "caps",
            "syp",
            "syr",
            "syrup",
            "oint",
            "btl",
            "bottle",
            "tin",
            "tube",
            "vial",
            "strip",
            "box",
        }

        def _bare_pack_num(token: str) -> bool:
            return bool(re.fullmatch(r"\d+(?:\.\d+)?", str(token).strip()))

        def _pack_unit_word(token: str) -> bool:
            return str(token).strip().lower().rstrip(".") in _pack_unit_words

        if (
            any(_bare_pack_num(t) for t in texts)
            and any(_pack_unit_word(t) for t in texts)
            and all(_bare_pack_num(t) or _pack_unit_word(t) for t in texts)
        ):
            fields[canon] = " ".join(
                str(t).strip() for t in texts if str(t).strip()
            )
            logger.info(
                "STOCK_HEADER_PACK_JOIN_UNIT col=%s pack=%r",
                col_index,
                fields[canon],
            )
            return
        unitish = [
            t
            for t in texts
            if re.search(
                r"(?i)\d|ml|mg|gm|g\b|kg|tab|cap|syp|oint|'|`|s\b",
                str(t or ""),
            )
        ]
        chosen = (unitish or texts)[-1]
        fields[canon] = str(chosen).strip() or None
        logger.info(
            "STOCK_HEADER_PACK_COLLISION_KEEP col=%s keep=%r dropped=%s",
            col_index,
            fields[canon],
            [t for t in texts if t != chosen],
        )
        return
    # Right-aligned Cl.Stock: a short Sal.Amt can sit in the left of this
    # band. Keep the rightmost printed number; do not blank the column.
    # Opening/Purchase/Sales: PTR rate bleed + real qty collide — keep the
    # rightmost whole qty (215), not the decimal rate (106.66).
    if canon in {
        "closing_qty",
        "opening_qty",
        "purchase_qty",
        "sales_qty",
    }:
        nums = [t for t in texts if parse_number(t) is not None]
        if nums:
            whole = [
                t
                for t in nums
                if re.fullmatch(
                    r"-?\d+", str(t).replace(",", "").strip()
                )
            ]
            kept = whole[-1] if whole else nums[-1]
            fields[canon] = kept
            logger.info(
                "STOCK_HEADER_RIGHTMOST_IN_BAND canon=%s kept=%r dropped=%s",
                canon,
                kept,
                [t for t in texts if t != kept],
            )
            return
    fields[canon] = None
    errors.append(
        {
            "code": "CELL_COLLISION",
            "message": f"Two tokens in column {col_index} ({canon})",
            "col_index": col_index,
        }
    )


def _disambiguate_gap_token(
    raw: str,
    left_b: Dict[str, Any],
    right_b: Dict[str, Any],
    tx: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Pick a side when a token sits in the dead zone between two header bands.

    Pack-size digits belong with the product name. Right-aligned whole qtys
    sit past the closing/opening label, in the gap before RATE.
    """
    left_c = str(left_b.get("canonical") or "")
    right_c = str(right_b.get("canonical") or "")
    number = parse_number(raw)
    has_letter = bool(re.search(r"[A-Za-z]", raw or ""))
    if left_c == "product_name" and right_c in {"pack", "opening_qty"}:
        if re.fullmatch(r"(?i)pcs|nos|no", raw or ""):
            return right_b if right_c == "pack" else left_b
        # Tally glues qty+unit ("1,344 NOs" / "(-)232 NOs") past the name band.
        if right_c == "opening_qty" and parse_number(raw) is not None:
            return right_b
        return left_b
    qty_canons = {
        "opening_qty",
        "purchase_qty",
        "sales_qty",
        "closing_qty",
        "total_qty",
        "sales_return_qty",
        "purchase_return_qty",
        "other_outward_qty",
        "free_in_qty",
        "free_out_qty",
    }
    if left_c in qty_canons and right_c in qty_canons:
        # Right-aligned qty sits past its header centre, often in the dead
        # zone before the next qty header. Nearest-centre steals a short
        # opening into purchase (CELL_COLLISION blanks both).
        if number is None or has_letter:
            return None
        logger.info(
            "STOCK_HEADER_GAP_LEFT_QTY token=%r left=%s right=%s",
            raw,
            left_c,
            right_c,
        )
        return left_b
    value_canons = {
        "opening_value",
        "purchase_value",
        "sales_value",
        "closing_value",
    }
    if left_c in qty_canons and right_c in value_canons:
        if number is None or has_letter:
            return None
        if abs(number - round(number)) < 0.001:
            return left_b
        return right_b
    if left_c in value_canons and right_c in qty_canons:
        if number is None or has_letter:
            return None
        return left_b
    if left_c in qty_canons and right_c == "ignore":
        if number is None or has_letter:
            return None
        if abs(number - round(number)) < 0.001:
            return left_b
        return None
    if left_c == "ignore" and right_c in qty_canons:
        # LM/BLM ignore numbers are right-aligned into the gap before Sales.
        # Nearest-centre would dump them on sales_qty and collide with Sales.
        if number is None:
            return left_b
        logger.info(
            "STOCK_HEADER_GAP_LEFT_IGNORE token=%r right=%s",
            raw,
            right_c,
        )
        return left_b
    if left_c in qty_canons and right_c == "rate":
        if number is None or has_letter:
            return None
        if abs(number - round(number)) < 0.001:
            return left_b
        return right_b
    if left_c == "rate" and right_c in {"lms", "ignore"}:
        if number is None:
            return None
        if abs(number - round(number)) > 0.001:
            return left_b
        return right_b
    if left_c == "lms" and right_c in {"ignore", "expiry_damage_qty"}:
        return left_b if number is not None else None
    return None


def _peel_leading_row_number(text: str) -> str:
    """Drop a row index glued to the product name. Leave pack sizes (60S, 200ML)."""
    token = str(text or "").strip()
    spaced = re.match(r"^(\d+)\s+(.+)$", token)
    if spaced and re.search(r"[A-Za-z]", spaced.group(2)):
        return spaced.group(2).strip()
    glued = re.match(r"^(\d+)([A-Za-z].+)$", token)
    if glued and len(re.findall(r"[A-Za-z]", glued.group(2))) >= 3:
        return glued.group(2).strip()
    return token


def _row_has_serial_header(columns: Sequence[Dict[str, Any]]) -> bool:
    for col in columns or []:
        if str(col.get("reason") or "") == "serial_number_header":
            return True
        if str(col.get("canonical") or "") != "ignore":
            continue
        if re.match(
            r"^(?:#|s\.?\s*no\.?|sl\.?\s*no\.?|sr\.?\s*no\.?)$",
            str(col.get("header_text") or "").strip(),
            re.I,
        ):
            return True
    return False


def _rehome_serial_name_tokens(
    bucket: Dict[int, List[str]],
    bands: List[Dict[str, Any]],
    *,
    peel_serial: bool = False,
) -> None:
    """Move a product name that fell in the serial column back to product_name.

    SNo is narrow and Item is centred in a wide name column, so left-aligned
    names land in the serial band. A bare integer stays the row number. A
    leading integer glued to letters is that same row number.
    """
    ordered = sorted(bands, key=lambda b: float(b.get("x_center") or 0))
    for band, nxt in zip(ordered, ordered[1:]):
        if str(band.get("canonical") or "") != "ignore":
            continue
        if str(nxt.get("canonical") or "") != "product_name":
            continue
        serial_idx = int(band["col_index"])
        product_idx = int(nxt["col_index"])
        kept: List[str] = []
        moved: List[str] = []
        for raw in bucket.get(serial_idx) or []:
            text = str(raw or "").strip()
            if not re.search(r"[A-Za-z]", text):
                kept.append(raw)
                continue
            peeled = _peel_leading_row_number(text)
            if not peeled or not re.search(r"[A-Za-z]", peeled):
                kept.append(raw)
                continue
            if peeled != text:
                logger.info(
                    "STOCK_HEADER_SERIAL_NAME_PEEL from=%r to=%r",
                    text,
                    peeled,
                )
            moved.append(peeled)
        bucket[serial_idx] = kept
        if moved:
            bucket[product_idx] = moved + list(bucket.get(product_idx) or [])
        _peel_product_bucket_serial(bucket, product_idx, peel_serial=peel_serial)
        return
    if peel_serial:
        for band in ordered:
            if str(band.get("canonical") or "") == "product_name":
                _peel_product_bucket_serial(
                    bucket, int(band["col_index"]), peel_serial=True
                )
                return


def _peel_product_bucket_serial(
    bucket: Dict[int, List[str]],
    product_idx: int,
    *,
    peel_serial: bool,
) -> None:
    if not peel_serial:
        return
    prod = list(bucket.get(product_idx) or [])
    if not prod:
        return
    first = str(prod[0] or "")
    peeled = _peel_leading_row_number(first)
    if peeled == first.strip() or not re.search(r"[A-Za-z]", peeled):
        return
    logger.info(
        "STOCK_HEADER_SERIAL_NAME_PEEL from=%r to=%r",
        first.strip(),
        peeled,
    )
    prod[0] = peeled
    bucket[product_idx] = prod


_UNLABELED_TRAILING_PITCH_RATIO = 0.6


def _peel_unlabeled_trailing_tokens(
    bucket: Dict[int, List[str]],
    right_band: Dict[str, Any],
    right_tokens: List[Tuple[str, float]],
    pitch: float,
    errors: List[Dict[str, Any]],
) -> None:
    """Drop far-right tokens from the open-ended last band when it got several.

    "OPENING RECEIPT ISSUE CLOSING" sheets often print one more unlabeled number
    after CLOSING (last-month sale / value in K). The last band runs to +inf, so
    both "90" (under CLOSING) and "7" (unlabeled) landed in closing_qty and the
    trailing number won. Only acts when the band holds 2+ tokens in this row and
    at least one sits within 0.6 pitch of the header centre - a lone closing
    number is never dropped. Header geometry decides; no value is invented.
    """
    if len(right_tokens) < 2 or str(right_band.get("canonical") or "") == "ignore":
        return
    limit = float(right_band["x_center"]) + _UNLABELED_TRAILING_PITCH_RATIO * float(pitch or 50.0)
    near = [(t, x) for t, x in right_tokens if x <= limit]
    far = [(t, x) for t, x in right_tokens if x > limit]
    if not near or not far:
        return
    # Guard: for qty columns the kept (near) token must itself be a whole qty or
    # a printed dash. A decimal amount bled in from the previous column (Sal.Amt
    # 520.50) next to a right-aligned closing qty must stay with the existing
    # rightmost-whole rule in _finalize_qty_bucket, so do nothing then.
    canon = str(right_band.get("canonical") or "")
    if canon.endswith("_qty"):
        whole = re.compile(r"-+|-?\d[\d,]*")
        if not any(whole.fullmatch(str(t or "").strip()) for t, _x in near):
            return
    idx = int(right_band["col_index"])
    keep = list(bucket.get(idx) or [])
    for text, x in far:
        if text in keep:
            keep.remove(text)
        errors.append({"code": "UNLABELED_TRAILING_TOKEN", "message": text, "x": x})
    bucket[idx] = keep
    logger.info(
        "STOCK_HEADER_PEEL_UNLABELED_TRAILING canon=%s kept=%s dropped=%s",
        right_band.get("canonical"),
        [t for t, _x in near],
        [t for t, _x in far],
    )


def _assign_cells_by_column_bands(
    row_tokens: List[Dict[str, Any]],
    centers: Sequence[Tuple[int, float, str]],
    pitch: float,
    fields: Dict[str, Optional[str]],
    *,
    peel_serial: bool = False,
) -> Dict[str, Any]:
    """Assign tokens by header x-bands (row tokens already Y-clustered by caller)."""
    errors: List[Dict[str, Any]] = []
    bands = _build_column_bands(centers, pitch)
    if not bands:
        return {"fields": fields, "errors": errors}

    bucket: Dict[int, List[str]] = {int(b["col_index"]): [] for b in bands}
    ambiguous_canons: set = set()
    assigned = 0
    unassigned = 0
    ambiguous = 0
    # The rightmost band is open to +inf; remember token x so an unlabeled
    # trailing column (LMS / value-in-K printed after CLOSING) can be peeled.
    _right_band = max(bands, key=lambda b: float(b["x_center"]))
    rightmost_idx = int(_right_band["col_index"])
    rightmost_xs: List[Tuple[str, float]] = []

    for token in row_tokens:
        if not isinstance(token, dict) or token.get("x") is None:
            continue
        tx = float(token["x"])
        raw = str(token.get("text") or "")
        hits = [b for b in bands if b["x0"] <= tx <= b["x1"]]
        if len(hits) == 1:
            hit = hits[0]
            # Expiry absorber often owns the midpoint between Cl.Value and
            # Expiry; glued "1957.54 11/2028" must stay closing_value money.
            if (
                str(hit.get("canonical") or "") == "ignore"
                and _peel_trailing_expiry_enabled()
                and _TRAILING_EXPIRY_AFTER_AMOUNT.match(str(raw or "").strip())
            ):
                left_val = None
                for b in sorted(bands, key=lambda bb: float(bb["x_center"])):
                    if float(b["x_center"]) <= tx and str(
                        b.get("canonical") or ""
                    ) in {
                        "closing_value",
                        "sales_value",
                        "opening_value",
                        "purchase_value",
                        "receipts_value",
                    }:
                        left_val = b
                if left_val is not None:
                    bucket[int(left_val["col_index"])].append(raw)
                    assigned += 1
                    logger.info(
                        "STOCK_HEADER_DATE_IGNORE_REHOME_VALUE token=%r -> %s",
                        str(raw)[:40],
                        left_val.get("canonical"),
                    )
                    continue
            bucket[int(hit["col_index"])].append(raw)
            if int(hit["col_index"]) == rightmost_idx:
                rightmost_xs.append((raw, tx))
            assigned += 1
            continue
        if len(hits) > 1:
            # Overlapping bands (should be rare) — treat as ambiguous.
            errors.append(
                {
                    "code": "AMBIGUOUS_CELL",
                    "message": raw,
                    "x": tx,
                    "cols": [int(b["col_index"]) for b in hits[:2]],
                }
            )
            for b in hits[:2]:
                canon = b["canonical"]
                if canon == "ignore":
                    continue
                ambiguous_canons.add(canon)
                fields[canon] = None
            ambiguous += 1
            continue
        # Outside every open band → midpoint dead zone or beyond table.
        # If between two centres, mark both neighbours ambiguous (zigzag boundary).
        ordered = sorted(bands, key=lambda b: b["x_center"])
        left_b = None
        right_b = None
        for b in ordered:
            if b["x_center"] <= tx:
                left_b = b
            elif right_b is None:
                right_b = b
                break
        if left_b is not None and right_b is not None:
            # Cl.Stock | Box Pack: qty on the midpoint should keep closing_qty,
            # not null both sides. Same for Pur. | QtyPur. purchase zeros.
            if _prefer_non_ignore_dead_zone_enabled():
                non_ignore = [
                    b
                    for b in (left_b, right_b)
                    if str(b.get("canonical") or "") != "ignore"
                ]
                if len(non_ignore) == 1:
                    target_canon = str(non_ignore[0].get("canonical") or "")
                    # PTR/rate ignore | Opening: drop a decimal rate instead of
                    # marking opening_qty ambiguous (which would wipe a later qty).
                    if "." in str(raw) and target_canon.endswith("_qty"):
                        logger.info(
                            "STOCK_HEADER_DEAD_ZONE_DROP_RATE token=%r "
                            "qty_canon=%s",
                            raw,
                            target_canon,
                        )
                        continue
                    bucket[int(non_ignore[0]["col_index"])].append(raw)
                    assigned += 1
                    logger.info(
                        "STOCK_HEADER_PREFER_NON_IGNORE_DEAD_ZONE token=%r "
                        "col_index=%s canonical=%s",
                        raw,
                        non_ignore[0].get("col_index"),
                        non_ignore[0].get("canonical"),
                    )
                    continue

            # Particular | Op.Qnt with no Pack header: keep 400GM on the name.
            if _pack_in_product_dead_zone_enabled() and _unit_pack_token(raw):
                left_c = str(left_b.get("canonical") or "")
                right_c = str(right_b.get("canonical") or "")
                pair = {left_c, right_c}
                if pair == {"product_name", "opening_qty"} or pair == {
                    "product_code",
                    "opening_qty",
                } or pair == {
                    "product_name",
                    "pack",
                }:
                    pack_band = next(
                        (
                            b
                            for b in bands
                            if str(b.get("canonical") or "") == "pack"
                        ),
                        None,
                    )
                    if pack_band is not None:
                        target = pack_band
                    elif left_c in {"product_name", "product_code"}:
                        target = left_b
                    else:
                        target = right_b
                    bucket[int(target["col_index"])].append(raw)
                    assigned += 1
                    logger.info(
                        "STOCK_HEADER_PACK_IN_PRODUCT_DEAD_ZONE token=%r "
                        "col_index=%s canonical=%s",
                        raw,
                        target.get("col_index"),
                        target.get("canonical"),
                    )
                    continue

            # Right-aligned OPENING|PRIMARY|SALE|CLOSING digits often sit on the
            # midpoint dead zone. Prefer the nearer qty centre — never wipe both.
            left_c = str(left_b.get("canonical") or "")
            right_c = str(right_b.get("canonical") or "")
            if (
                parse_number(raw) is not None
                and left_c.endswith("_qty")
                and right_c.endswith("_qty")
            ):
                target = (
                    left_b
                    if abs(tx - float(left_b["x_center"]))
                    <= abs(tx - float(right_b["x_center"]))
                    else right_b
                )
                bucket[int(target["col_index"])].append(raw)
                assigned += 1
                logger.info(
                    "STOCK_HEADER_DEAD_ZONE_NEARER_QTY token=%r "
                    "col_index=%s canonical=%s",
                    raw,
                    target.get("col_index"),
                    target.get("canonical"),
                )
                continue

            errors.append(
                {
                    "code": "AMBIGUOUS_CELL",
                    "message": raw,
                    "x": tx,
                    "cols": [int(left_b["col_index"]), int(right_b["col_index"])],
                }
            )
            for b in (left_b, right_b):
                canon = b["canonical"]
                if canon == "ignore":
                    continue
                ambiguous_canons.add(canon)
                fields[canon] = None
            ambiguous += 1
        else:
            errors.append({"code": "UNASSIGNED_TOKEN", "message": raw, "x": tx})
            unassigned += 1

    _peel_unlabeled_trailing_tokens(
        bucket, _right_band, rightmost_xs, pitch, errors
    )
    _rehome_serial_name_tokens(bucket, bands, peel_serial=peel_serial)

    for b in bands:
        idx = int(b["col_index"])
        canon = b["canonical"]
        # Absorber columns keep tokens out of qty bands; never write to fields.
        if canon == "ignore":
            continue
        if canon in ambiguous_canons:
            fields[canon] = None
            continue
        _finalize_qty_bucket(bucket.get(idx) or [], canon, fields, errors, idx)

    _rehome_shifted_sale_free_return(fields, columns=bands)

    logger.info(
        "HEADER_COLUMN_BANDS mode=bands assigned=%s ambiguous=%s unassigned=%s "
        "cols=%s",
        assigned,
        ambiguous,
        unassigned,
        len(bands),
    )
    return {"fields": fields, "errors": errors}


_QTY_VALUE_SEQUENCE_GROUPS: Tuple[Tuple[str, str, str], ...] = (
    ("opening", "opening_qty", "opening_value"),
    ("purchase", "purchase_qty", "purchase_value"),
    ("sales", "sales_qty", "sales_value"),
    ("closing", "closing_qty", "closing_value"),
)

_QF_QTY_SEQUENCE_GROUPS: Tuple[Tuple[str, str], ...] = (
    ("opening", "opening_qty"),
    ("purchase", "purchase_qty"),
    ("sales", "sales_qty"),
    ("closing", "closing_qty"),
)


def _is_bare_qty_header(norm: str) -> bool:
    compact = re.sub(r"\s+", "", (norm or "").rstrip("."))
    return compact in {"qty", "quantity", "qnty", "qty"}


def _is_bare_value_header(norm: str, col: Dict[str, Any]) -> bool:
    if col.get("canonical") == "value_marker":
        return True
    if col.get("reason") == "orphan_value":
        return True
    compact = re.sub(r"\s+", "", norm or "")
    return compact in {"value", "val", "amt", "amount", "rs"}


def _repair_closing_band_on_sales_value(prelim: List[Dict[str, Any]]) -> bool:
    """Parent Closing band sat on the sales-value cell; the next Qty is closing.

    Printed grid: OP, receipts qty, receipts value, sales qty, sales value,
    closing qty, closing value. OCR leaves the Closing parent on the sales
    value and a bare Qty plus Value after it. Renames those columns only.
    """
    changed = False
    for i, col in enumerate(prelim):
        if not isinstance(col, dict) or col.get("canonical") != "closing_qty":
            continue
        if i < 2 or i + 2 >= len(prelim):
            continue
        norm = normalize_header(col.get("header_text"))
        compact = re.sub(r"[^a-z]", "", norm)
        if "clos" not in compact or re.search(r"qty|quantity|qnty", norm):
            continue
        purchase_val = prelim[i - 2]
        prev = prelim[i - 1]
        qty_col = prelim[i + 1]
        val_col = prelim[i + 2]
        if not all(isinstance(c, dict) for c in (purchase_val, prev, qty_col, val_col)):
            continue
        if purchase_val.get("canonical") != "purchase_value":
            continue
        if not any(
            isinstance(c, dict) and c.get("canonical") == "opening_qty"
            for c in prelim[:i]
        ):
            continue
        prev_canon = str(prev.get("canonical") or "ignore")
        if prev_canon not in {"sales_qty", "ignore"}:
            continue
        if prev_canon == "ignore":
            prev_compact = re.sub(
                r"[^a-z]", "", normalize_header(prev.get("header_text"))
            )
            if prev_compact and "sale" not in prev_compact:
                continue
        qty_norm = normalize_header(qty_col.get("header_text"))
        if not _is_bare_qty_header(qty_norm):
            continue
        if str(qty_col.get("canonical") or "ignore") not in {"ignore", "value_marker"}:
            continue
        val_canon = str(val_col.get("canonical") or "")
        val_norm = normalize_header(val_col.get("header_text"))
        if val_canon != "closing_value" and not (
            val_canon in {"ignore", "value_marker"}
            and _is_bare_value_header(val_norm, val_col)
        ):
            continue
        if prev_canon == "ignore":
            prev["canonical"] = "sales_qty"
            prev["group"] = "sales"
            prev["is_value"] = False
            prev["confidence"] = max(float(prev.get("confidence") or 0.0), 0.9)
            prev["reason"] = "closing_band_on_sales_value"
        col["canonical"] = "sales_value"
        col["group"] = "sales"
        col["is_value"] = True
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.9)
        col["reason"] = "closing_band_on_sales_value"
        qty_col["canonical"] = "closing_qty"
        qty_col["group"] = "closing"
        qty_col["is_value"] = False
        qty_col["confidence"] = max(float(qty_col.get("confidence") or 0.0), 0.9)
        qty_col["reason"] = "closing_band_on_sales_value"
        val_col["canonical"] = "closing_value"
        val_col["group"] = "closing"
        val_col["is_value"] = True
        val_col["confidence"] = max(float(val_col.get("confidence") or 0.0), 0.9)
        val_col["reason"] = "closing_band_on_sales_value"
        logger.info(
            "STOCK_HEADER_CLOSING_BAND_ON_SALES_VALUE sales_value_col=%s "
            "closing_qty_col=%s",
            col.get("col_index"),
            qty_col.get("col_index"),
        )
        changed = True
    return changed


def _apply_bare_qty_value_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """Map unlabeled QTY/VALUE pairs left-to-right onto opening→…→closing.

    Used when parent band headers (OPENING/RECEIPT/ISSUE) were dropped and every
    pair looks like bare QTY + VALUE. Does not invent values — only renames
    columns. Disabled unless STOCK_HEADER_QTY_VALUE_SEQUENCE is on.
    """
    if not _qty_value_sequence_enabled():
        return False

    pair_starts: List[int] = []
    i = 0
    while i < len(prelim) - 1:
        left = prelim[i]
        right = prelim[i + 1]
        left_norm = normalize_header(left.get("header_text"))
        right_norm = normalize_header(right.get("header_text"))
        left_canon = str(left.get("canonical") or "ignore")
        # Skip columns already tied to a named stock group.
        if left.get("group") in _GROUP_TO_QTY and left_canon in {
            "opening_qty",
            "purchase_qty",
            "sales_qty",
            "closing_qty",
            "opening_value",
            "purchase_value",
            "sales_value",
            "closing_value",
        }:
            i += 1
            continue
        if _is_bare_qty_header(left_norm) and _is_bare_value_header(right_norm, right):
            pair_starts.append(i)
            i += 2
            continue
        i += 1

    header_blob = " ".join(
        normalize_header(c.get("header_text")) for c in prelim if isinstance(c, dict)
    )
    has_named_movement = any(
        isinstance(c, dict)
        and (
            c.get("group") in {"opening", "purchase", "sales", "closing"}
            or str(c.get("canonical") or "")
            in {
                "opening_qty",
                "purchase_qty",
                "sales_qty",
                "closing_qty",
            }
        )
        for c in prelim
    )
    has_opening_purchase_text = bool(
        re.search(
            r"\b(opening|op\s*bal|opbal|receipt|receipts|purchase|purchases|issue)\b",
            header_blob,
            re.I,
        )
    )

    # Exactly two bare QTY/VALUE pairs with no Opening/Receipt parent bands →
    # SALE + CLOSING (STOCK & SALES ANALYSIS crops often drop <SALE>/<CLOSING>).
    if len(pair_starts) == 2 and not has_named_movement and not has_opening_purchase_text:
        assigned = 0
        for gi, pi in enumerate(pair_starts):
            gname, q_field, v_field = _QTY_VALUE_SEQUENCE_GROUPS[gi + 2]  # sales, closing
            prelim[pi]["canonical"] = q_field
            prelim[pi]["group"] = gname
            prelim[pi]["is_value"] = False
            prelim[pi]["confidence"] = 0.9
            prelim[pi]["reason"] = "qty_value_sequence_sale_closing"
            prelim[pi + 1]["canonical"] = v_field
            prelim[pi + 1]["group"] = gname
            prelim[pi + 1]["is_value"] = True
            prelim[pi + 1]["confidence"] = 0.9
            prelim[pi + 1]["reason"] = "qty_value_sequence_sale_closing"
            assigned += 1
        if assigned:
            errors.append(
                {
                    "code": "QTY_VALUE_SEQUENCE_SALE_CLOSING",
                    "message": (
                        "Assigned 2 bare QTY/VALUE pairs as SALE then CLOSING "
                        "(no opening/receipt headers)"
                    ),
                    "pairs": assigned,
                }
            )
            logger.info(
                "HEADER_RESOLVER qty_value_sequence_sale_closing pairs=%s",
                assigned,
            )
            return True
        return False

    if len(pair_starts) < 3:
        return False

    labeled_closing = any(
        c.get("group") == "closing" or c.get("canonical") == "closing_qty"
        for c in prelim
    )
    # When CLOSING is already labeled separately, only claim the leading pairs.
    max_pairs = 3 if labeled_closing else 4
    assigned = 0
    for gi, pi in enumerate(pair_starts[:max_pairs]):
        if gi >= len(_QTY_VALUE_SEQUENCE_GROUPS):
            break
        gname, q_field, v_field = _QTY_VALUE_SEQUENCE_GROUPS[gi]
        if labeled_closing and gname == "closing":
            break
        prelim[pi]["canonical"] = q_field
        prelim[pi]["group"] = gname
        prelim[pi]["is_value"] = False
        prelim[pi]["confidence"] = 0.85
        prelim[pi]["reason"] = "qty_value_sequence"
        prelim[pi + 1]["canonical"] = v_field
        prelim[pi + 1]["group"] = gname
        prelim[pi + 1]["is_value"] = True
        prelim[pi + 1]["confidence"] = 0.85
        prelim[pi + 1]["reason"] = "qty_value_sequence"
        assigned += 1

    # CLOSING + empty/VALUE neighbour → closing_value when still unassigned.
    for idx, col in enumerate(prelim):
        if col.get("canonical") != "closing_qty":
            continue
        if idx + 1 >= len(prelim):
            break
        nxt = prelim[idx + 1]
        nxt_norm = normalize_header(nxt.get("header_text"))
        if nxt.get("canonical") in {"ignore", None, "value_marker"} and (
            not nxt_norm
            or _is_bare_value_header(nxt_norm, nxt)
            or nxt.get("reason") == "orphan_value"
        ):
            nxt["canonical"] = "closing_value"
            nxt["group"] = "closing"
            nxt["is_value"] = True
            nxt["confidence"] = 0.85
            nxt["reason"] = "qty_value_sequence_closing"

    if assigned:
        errors.append(
            {
                "code": "QTY_VALUE_SEQUENCE",
                "message": (
                    f"Assigned {assigned} bare QTY/VALUE pairs left-to-right "
                    "(opening/purchase/sales[/closing])"
                ),
                "pairs": assigned,
            }
        )
        return True
    return False


def _is_qf_subheader(norm: str) -> bool:
    """True for Saleable Stock Report qty sub-headers like (Q+F) / Q+F."""
    compact = re.sub(r"[^a-z0-9]+", "", (norm or "").lower())
    return compact in {"qf", "qplusf", "qtyf", "qandf"}


def _apply_qf_qty_sequence(
    prelim: List[Dict[str, Any]],
    errors: List[Dict[str, Any]],
) -> bool:
    """When parent Opn/Rec/Issue/Bal labels are lost and only (Q+F) remains.

    Maps consecutive (Q+F) columns left-to-right onto
    opening_qty → purchase_qty → sales_qty → closing_qty. Does not invent
    values — only renames columns. Default ON (STOCK_HEADER_QF_SEQUENCE).
    """
    if not _qf_qty_sequence_enabled():
        return False
    if not any(
        str(c.get("canonical") or "") in {"product_name", "pack"} for c in prelim
    ):
        return False

    idxs: List[int] = []
    for i, col in enumerate(prelim):
        norm = normalize_header(col.get("header_text"))
        canon = str(col.get("canonical") or "ignore")
        if not _is_qf_subheader(norm):
            continue
        # Remap only unlabeled (Q+F) cells — never override named Opn/Rec/etc.
        if canon not in {"ignore", "value_marker"}:
            continue
        idxs.append(i)

    if len(idxs) < 3:
        return False

    run: List[int] = []
    best: List[int] = []
    for i in idxs:
        if not run or i == run[-1] + 1:
            run.append(i)
        else:
            if len(run) > len(best):
                best = list(run)
            run = [i]
    if len(run) > len(best):
        best = list(run)
    if len(best) < 3:
        return False
    best = best[:4]

    for gi, pi in enumerate(best):
        gname, q_field = _QF_QTY_SEQUENCE_GROUPS[gi]
        prelim[pi]["canonical"] = q_field
        prelim[pi]["group"] = gname
        prelim[pi]["is_value"] = False
        prelim[pi]["confidence"] = 0.9
        prelim[pi]["reason"] = "qf_qty_sequence"

    logger.info(
        "stock_header_qf_sequence assigned=%d cols=%s",
        len(best),
        ",".join(str(prelim[i]["col_index"]) for i in best),
    )
    errors.append(
        {
            "code": "QF_QTY_SEQUENCE",
            "message": (
                f"Assigned {len(best)} (Q+F) columns left-to-right "
                "(opening/purchase/sales[/closing])"
            ),
            "cols": len(best),
        }
    )
    return True


def _merge_sl_iss_header_cells(
    header_cells: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Physically merge adjacent SL + /Iss header cells before resolve.

    Updates x_center so SL/Iss qty tokens are not AMBIGUOUS with CL.Stk.
    """
    if not header_cells:
        return header_cells
    cells = [dict(c) for c in header_cells if isinstance(c, dict)]
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(cells):
        cur = cells[i]
        nxt = cells[i + 1] if i + 1 < len(cells) else None
        left_n = normalize_header(cur.get("text") or cur.get("header_text"))
        right_raw = str(
            (nxt or {}).get("text") or (nxt or {}).get("header_text") or ""
        ).strip()
        if nxt and left_n in {"sl", "sale", "sales"} and re.fullmatch(
            r"(?i)/?\s*iss(?:ue|ued|ues)?s?", right_raw
        ):
            merged = dict(cur)
            left_text = str(cur.get("text") or cur.get("header_text") or "SL").strip()
            merged["text"] = f"{left_text}/Iss"
            if "header_text" in merged:
                merged["header_text"] = merged["text"]
            try:
                xs = [
                    float(v)
                    for v in (cur.get("x_center"), nxt.get("x_center"))
                    if v is not None
                ]
                if len(xs) == 2:
                    merged["x_center"] = (xs[0] + xs[1]) / 2.0
                x0s = [
                    float(v)
                    for v in (cur.get("x0"), nxt.get("x0"))
                    if v is not None
                ]
                x1s = [
                    float(v)
                    for v in (cur.get("x1"), nxt.get("x1"))
                    if v is not None
                ]
                if x0s:
                    merged["x0"] = min(x0s)
                if x1s:
                    merged["x1"] = max(x1s)
            except (TypeError, ValueError):
                pass
            out.append(merged)
            logger.info(
                "STOCK_HEADER_MERGE_SL_ISS_CELL %r + %r -> %r x_center=%s",
                cur.get("text"),
                nxt.get("text"),
                merged.get("text"),
                merged.get("x_center"),
            )
            i += 2
            continue
        out.append(cur)
        i += 1
    for idx, cell in enumerate(out):
        cell["col_index"] = idx
    return out



def _repair_closing_as_on_total_stock(prelim: List[Dict[str, Any]]) -> bool:
    """Map Total Stock to closing_qty only when no movement columns exist."""
    if not prelim:
        return False
    for col in prelim:
        if not isinstance(col, dict):
            continue
        canon = str(col.get("canonical") or "")
        group = str(col.get("group") or "")
        if canon in {
            "opening_qty",
            "opening_value",
            "receipts_qty",
            "receipts_value",
            "purchase_qty",
            "purchase_value",
            "sales_qty",
            "sales_value",
        } or group in {"opening", "receipts", "purchase", "sales"}:
            return False
    changed = False
    for col in prelim:
        if not isinstance(col, dict):
            continue
        norm = normalize_header(col.get("header_text"))
        compact = re.sub(r"[^a-z0-9]", "", norm)
        if compact in {"unit", "units", "uom"} or norm in {"unit", "units", "uom"}:
            if col.get("canonical") == "pack":
                col["canonical"] = "ignore"
                col["group"] = "ignore"
                col["reason"] = "closing_as_on_unit_not_pack"
                changed = True
            continue
        if compact not in {"totalstock", "totstock", "totalstk", "totstk"} and norm not in {
            "total stock",
            "tot stock",
            "total stk",
            "tot stk",
        }:
            continue
        if col.get("canonical") == "closing_qty":
            continue
        col["canonical"] = "closing_qty"
        col["group"] = "closing"
        col["reason"] = "closing_as_on_total_stock"
        col["confidence"] = max(float(col.get("confidence") or 0), 0.92)
        changed = True
    return changed


def _repair_ssa_ue_value_closing_dump(prelim: List[Dict[str, Any]]) -> bool:
    """ITEM|UE|VALUE|CLOSING|DUMP only when OPENING and RECEIPT parents are absent."""
    if not prelim or len(prelim) < 6:
        return False
    parent_blob = " ".join(
        normalize_header(c.get("header_text")) for c in prelim if isinstance(c, dict)
    )
    if re.search(r"\bopening\b", parent_blob) or re.search(r"\breceipt\b", parent_blob):
        return False
    if not re.search(r"\bclosing\b", parent_blob) or not re.search(r"\bdump\b", parent_blob):
        return False

    def _compact(col: Dict[str, Any]) -> str:
        return re.sub(r"[^a-z]", "", normalize_header(col.get("header_text")))

    pack_i = None
    for i, col in enumerate(prelim):
        if not isinstance(col, dict):
            continue
        if col.get("canonical") == "pack" or _compact(col) in {"ue", "unit", "pack", "packing"}:
            pack_i = i
            break
    if pack_i is None or pack_i + 4 >= len(prelim):
        return False
    slots = [i for i in range(pack_i + 1, len(prelim))][:4]
    if len(slots) < 4:
        return False
    sv_i, cq_i, cv_i, dq_i = slots
    changed = False

    def _set(idx: int, canonical: str, group: Optional[str], is_value: bool) -> None:
        nonlocal changed
        col = prelim[idx]
        if col.get("canonical") == canonical and col.get("group") == group:
            return
        col["canonical"] = canonical
        col["group"] = group
        col["is_value"] = is_value
        col["confidence"] = max(float(col.get("confidence") or 0.0), 0.92)
        col["reason"] = "ssa_ue_value_closing_dump"
        changed = True

    _set(sv_i, "sales_value", "sales", True)
    _set(cq_i, "closing_qty", "closing", False)
    _set(cv_i, "closing_value", "closing", True)
    _set(dq_i, "dump_qty", None, False)
    for i in range(dq_i + 1, len(prelim)):
        col = prelim[i]
        if not isinstance(col, dict):
            continue
        compact = _compact(col)
        if compact.startswith("dump") or _is_bare_qty_header(
            normalize_header(col.get("header_text"))
        ):
            if col.get("canonical") != "ignore":
                col["canonical"] = "ignore"
                col["group"] = None
                col["is_value"] = False
                col["confidence"] = 0.0
                col["reason"] = "ssa_ue_value_closing_dump_trailing"
                changed = True
    return changed


def resolve_columns(
    header_cells: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Map header cells onto CANONICAL_FIELDS.

    Each cell: {text, x_center|None, col_index, subheader_text|None}.
    """
    errors: List[Dict[str, Any]] = []
    # Caller (resolver_ready) should merge SL+/Iss first; keep a local merge so
    # direct resolve_columns users still get correct geometry.
    cells = _cells_sorted(_merge_sl_iss_header_cells(header_cells))

    # NON_MONOTONIC x_center check.
    last_x: Optional[float] = None
    last_idx: Optional[int] = None
    for cell in cells:
        x = cell.get("x_center")
        idx = int(cell.get("col_index") or 0)
        if x is not None and last_x is not None and last_idx is not None:
            if float(x) < float(last_x) and idx > last_idx:
                errors.append(
                    {
                        "code": "NON_MONOTONIC",
                        "message": f"x_center decreases at col_index={idx}",
                        "col_index": idx,
                    }
                )
                break
        if x is not None:
            last_x = float(x)
            last_idx = idx

    # First pass: group + qty/value from text/subheader.
    prelim: List[Dict[str, Any]] = []
    for cell in cells:
        text = str(cell.get("text") or "")
        sub = cell.get("subheader_text")
        sub_s = str(sub) if sub not in (None, "") else ""
        norm = normalize_header(text)
        sub_norm = normalize_header(sub_s)
        combined = normalize_header(f"{text} {sub_s}".strip())
        idx = int(cell.get("col_index") or 0)

        # Serial / row-number headers (Sr., S.No, #) — never sales_return "sr".
        # Bare mid-table "SR" is a qty column (Sale / Sale-Ret), not a row index.
        compact_hdr = re.sub(r"\s+", "", norm)
        raw_stripped = text.strip()
        is_serial_header = bool(
            re.match(
                r"^(?:#|s\.?\s*no\.?|sl\.?\s*no\.?|sr\.?\s*no\.?|s\.?\s*r\.?\s*no\.?|no\.?)$",
                raw_stripped,
                re.I,
            )
            or re.match(r"^s\.?r\.$", raw_stripped, re.I)  # "Sr." / "S.R."
        )
        if is_serial_header:
            prelim.append(
                {
                    "col_index": idx,
                    "header_text": text,
                    "subheader_text": sub_s or None,
                    "group": None,
                    "canonical": "ignore",
                    "confidence": 0.0,
                    "is_value": False,
                    "reason": "serial_number_header",
                }
            )
            continue

        # SALES + LAST (or bare LAST under the SALES band) is last-month history.
        if (
            (norm in {"sales", "sale"} and sub_norm == "last")
            or combined in {"sales last", "sale last"}
            or norm == "last"
        ):
            prelim.append(
                {
                    "col_index": idx,
                    "header_text": text,
                    "subheader_text": sub_s or None,
                    "group": "lms",
                    "canonical": "lms",
                    "confidence": 0.95,
                    "is_value": False,
                    "reason": "sales_last_lms",
                }
            )
            logger.info(
                "STOCK_HEADER_SALES_LAST_LMS col_index=%s text=%r sub=%r -> lms",
                idx,
                text,
                sub_s,
            )
            continue

        # LASTMON SALE often glues the Receipts band arrow into the same cell
        # ("LASTMON SALE <-----Receipts----->") which would otherwise match
        # purchase via "receipts". LASTMON always wins → lms.
        if re.search(r"\blast\s*mon\b|\blastmon\b", combined, re.I) or re.search(
            r"\blast\s*mon\b|\blastmon\b", norm, re.I
        ):
            prelim.append(
                {
                    "col_index": idx,
                    "header_text": text,
                    "subheader_text": sub_s or None,
                    "group": "lms",
                    "canonical": "lms",
                    "confidence": 0.96,
                    "is_value": False,
                    "reason": "lastmon_sale_lms",
                }
            )
            logger.info(
                "STOCK_HEADER_LASTMON_LMS col_index=%s text=%r sub=%r -> lms",
                idx,
                text,
                sub_s,
            )
            continue

        # ADJMT / ADJMT STOCK sits between sales and closing — not closing stock.
        if (
            compact_hdr in {"adjmt", "adjmtstock"}
            or combined in {"adjmt", "adjmt stock", "adjustment", "adjustment stock"}
            or norm in {"adjmt", "adjustment"}
        ):
            prelim.append(
                {
                    "col_index": idx,
                    "header_text": text,
                    "subheader_text": sub_s or None,
                    "group": "others",
                    "canonical": "other_outward_qty",
                    "confidence": 0.95,
                    "is_value": False,
                    "reason": "adjmt_stock",
                }
            )
            logger.info(
                "STOCK_HEADER_ADJMT_STOCK col_index=%s text=%r sub=%r -> other_outward_qty",
                idx,
                text,
                sub_s,
            )
            continue

        # Medica IN/OT (or IN/OUT) is a dedicated transfer column — not purchase "in".
        if compact_hdr in {"inot", "inout"} or norm in {"in ot", "in out"}:
            if _medica_in_ot_as_free_in_enabled():
                logger.info(
                    "MEDICA_IN_OT_FREE_IN header resolved col_index=%s text=%r -> free_in_qty",
                    idx,
                    text,
                )
                prelim.append(
                    {
                        "col_index": idx,
                        "header_text": text,
                        "subheader_text": sub_s or None,
                        "group": None,
                        "canonical": "free_in_qty",
                        "confidence": 0.9,
                        "is_value": False,
                        "reason": "medica_in_ot",
                    }
                )
                continue
            prelim.append(
                {
                    "col_index": idx,
                    "header_text": text,
                    "subheader_text": sub_s or None,
                    "group": None,
                    "canonical": "ignore",
                    "confidence": 0.0,
                    "is_value": False,
                    "reason": "medica_in_ot",
                }
            )
            continue

        # M.EXP / Expiry / Expiry Date columns are dates, not expiry_damage qty.
        # Bare NEAREXP beside OPENING/PURCHASE/LMS is a qty column (handled via
        # expiry_damage aliases). BATCH/MRP detail tables use EXPIRY as a date.
        if compact_hdr in {
            "mexp",
            "mexpiry",
            "shexp",
            "expirydate",
            "expdate",
            "expdt",
            "expirystock",
        } or norm in {
            "m exp",
            "sh exp",
            "expiry",
            "expiry date",
            "exp date",
            "exp dt",
            "expiry stock",
        }:
            prelim.append(
                {
                    "col_index": idx,
                    "header_text": text,
                    "subheader_text": sub_s or None,
                    "group": None,
                    "canonical": "ignore",
                    "confidence": 0.0,
                    "is_value": False,
                    "reason": "date_or_near_expiry",
                }
            )
            continue

        group, conf, reason = _pick_group(combined if sub_norm else norm)
        if group is None and sub_norm:
            group, conf, reason = _pick_group(norm)

        is_value = False
        if group and group.startswith("direct:"):
            canonical = group.split(":", 1)[1]
            is_value = True
            group = {
                "opening_value": "opening",
                "purchase_value": "purchase",
                "sales_value": "sales",
                "closing_value": "closing",
            }.get(canonical)
        elif group == "rate":
            canonical = "rate"
            is_value = False
        elif group == "non_stock_qty":
            canonical = "ignore"
            is_value = False
            logger.info(
                "STOCK_HEADER_IGNORE_NON_QTY ignored header col_index=%s text=%r",
                idx,
                text,
            )
        elif group in {"product_name", "product_code", "pack", "batch", "lms"}:
            canonical = group
        elif group == "value_marker":
            canonical = "value_marker"  # inherit later
            is_value = True
            conf = min(conf, 0.8)
        elif group == "sample":
            canonical = "free_out_qty"
        elif group == "order":
            canonical = "order_qty"
        elif group == "free":
            canonical = "free"  # neighbour pass
        elif group == "total":
            canonical = "total_qty"
        elif group in _GROUP_TO_QTY:
            # Qty vs value from markers on header or subheader.
            valueish = _has_value_marker(norm) or _has_value_marker(sub_norm)
            # Explicit qty subheader wins over bare group.
            if sub_norm in {"qty", "quantity", "qnty"}:
                valueish = False
            if sub_norm in {"value", "val", "amt", "amount"}:
                valueish = True
            # "Opening sto Value" is a qty column with glued Value OCR, not opening_value.
            if valueish and group and _glued_stock_header_prefers_qty(norm, group):
                valueish = False
                reason = (f"{reason}|glued_stock_qty" if reason else "glued_stock_qty")
                logger.info(
                    "STOCK_HEADER_IGNORE_NON_QTY glued stock header prefers qty "
                    "col_index=%s text=%r",
                    idx,
                    text,
                )
            if valueish and group in _GROUP_TO_VALUE:
                canonical = _GROUP_TO_VALUE[group]
                is_value = True
            else:
                canonical = _GROUP_TO_QTY[group]
                is_value = False
        else:
            canonical = "ignore"
            conf = 0.0
            reason = "unknown"

        # Medica IN/OT handled above.

        # Glued "IN/OT STOCK" is one header cell: it cannot be split into two
        # columns here, so STOCK stays closing_qty and the glue is logged.
        if (
            compact_hdr in {"inotstock", "inoutstock"}
            and canonical == "closing_qty"
            and _medica_in_ot_as_free_in_enabled()
        ):
            reason = f"{reason}|medica_in_ot_glued" if reason else "medica_in_ot_glued"
            logger.warning(
                "MEDICA_IN_OT_FREE_IN glued header col_index=%s text=%r kept as "
                "closing_qty (IN/OT part cannot be split from one header cell)",
                idx,
                text,
            )

        # Bare "stock" / "stk" (Medica STOCK or Op|Pur|Sale|Stk|Rate) → closing_qty.
        if (canonical == "ignore" or group == "closing") and norm in {"stock", "stk"}:
            canonical = "closing_qty"
            group = "closing"
            conf = max(float(conf), 0.85)
            reason = "medica_stock" if norm == "stock" else "bare_stk_closing"
        entry = {
            "col_index": idx,
            "header_text": text,
            "subheader_text": sub_s or None,
            "group": group,
            "canonical": canonical,
            "confidence": float(conf),
            "is_value": is_value,
            "reason": reason,
        }
        # Keep geometry on the resolved column so SL/Iss merges and Rate/CL.Val
        # bands are not remapped from a stale unmerged header_cells list.
        if cell.get("x_center") is not None:
            entry["x_center"] = cell.get("x_center")
        if cell.get("x0") is not None:
            entry["x0"] = cell.get("x0")
        if cell.get("x1") is not None:
            entry["x1"] = cell.get("x1")
        prelim.append(entry)

    # Inherit bare Value columns from the qty column immediately to the left.
    for i, col in enumerate(prelim):
        if col["canonical"] != "value_marker":
            continue
        if i == 0:
            col["canonical"] = "ignore"
            col["reason"] = "orphan_value"
            col["confidence"] = 0.0
            continue
        left = prelim[i - 1]
        left_group = left.get("group")
        if left_group in _GROUP_TO_VALUE:
            col["canonical"] = _GROUP_TO_VALUE[left_group]
            col["group"] = left_group
            col["is_value"] = True
            col["confidence"] = 0.8
            col["reason"] = "inherit_left_qty"
        elif left["canonical"] in _GROUP_TO_VALUE.values():
            # Left already a value — still try group.
            for g, vfield in _GROUP_TO_VALUE.items():
                if left["canonical"] == _GROUP_TO_QTY.get(g) or left["canonical"] == vfield:
                    col["canonical"] = vfield
                    col["group"] = g
                    col["is_value"] = True
                    col["confidence"] = 0.8
                    col["reason"] = "inherit_left_qty"
                    break
            else:
                col["canonical"] = "ignore"
                col["reason"] = "orphan_value"
                col["confidence"] = 0.0
        else:
            # Amt right of Cls → closing_value even if left is closing_qty.
            if left_group == "closing" or left["canonical"] == "closing_qty":
                col["canonical"] = "closing_value"
                col["group"] = "closing"
                col["is_value"] = True
                col["confidence"] = 0.8
                col["reason"] = "inherit_left_qty"
            else:
                # Opening|In|Out|Balance|Unit|Rate|Value — bare Value sits
                # after Rate/Unit, not beside Balance. Walk left past
                # rate/pack/ignore to the closing qty band.
                closing_anchor = False
                for j in range(i - 1, -1, -1):
                    prev = prelim[j]
                    pc = str(prev.get("canonical") or "")
                    pg = prev.get("group")
                    if pc in {"rate", "pack", "ignore", ""}:
                        continue
                    if pg == "closing" or pc == "closing_qty":
                        closing_anchor = True
                    break
                if closing_anchor:
                    col["canonical"] = "closing_value"
                    col["group"] = "closing"
                    col["is_value"] = True
                    col["confidence"] = 0.85
                    col["reason"] = "trailing_value_after_closing"
                    logger.info(
                        "STOCK_HEADER_TRAILING_VALUE_AFTER_CLOSING "
                        "col_index=%s left=%r -> closing_value",
                        col.get("col_index"),
                        left.get("header_text"),
                    )
                else:
                    col["canonical"] = "ignore"
                    col["reason"] = "orphan_value"
                    col["confidence"] = 0.0

    # Repeated bare STOCK → first opening, last closing (before free/dedupe).
    _apply_multi_stock_sequence(prelim, errors)

    # Free / scheme direction from neighbours (or PUR/SALE in the header text).
    for i, col in enumerate(prelim):
        if col["canonical"] != "free" and col.get("group") != "free":
            continue
        hdr_free = normalize_header(col.get("header_text"))
        left_group = prelim[i - 1].get("group") if i > 0 else None
        right_group = prelim[i + 1].get("group") if i + 1 < len(prelim) else None
        left_canon = prelim[i - 1]["canonical"] if i > 0 else None
        # Pur. | QtyPur. | Free: glued QtyPur. is ignore; look one cell further.
        if (
            left_canon == "ignore"
            and i >= 2
            and _free_skip_ignore_neighbour_enabled()
        ):
            left_group = prelim[i - 2].get("group") or left_group
            left_canon = prelim[i - 2].get("canonical") or left_canon
            logger.info(
                "STOCK_HEADER_FREE_SKIP_IGNORE col_index=%s via=%s",
                col.get("col_index"),
                prelim[i - 2].get("header_text"),
            )
        if re.search(r"\b(?:pur|purchase|rec|receipt)\b", hdr_free):
            col["canonical"] = "free_in_qty"
            col["confidence"] = 0.75
            col["reason"] = "free_header_purchase"
        elif re.search(r"\b(?:sale|sales)\b", hdr_free):
            col["canonical"] = "free_out_qty"
            col["confidence"] = 0.75
            col["reason"] = "free_header_sales"
        elif left_group == "purchase" or left_canon in {
            "purchase_qty",
            "purchase_value",
            "free_in_qty",
        }:
            col["canonical"] = "free_in_qty"
            col["confidence"] = 0.6
            col["reason"] = "neighbour"
        elif left_group == "purchase_return" or left_canon in {
            "purchase_return_qty",
        }:
            # FREE after P.RETURN is return-free. Do not steal free_out from
            # the FREE column that sits after SALE (right neighbour is SALE).
            col["canonical"] = "ignore"
            col["confidence"] = 0.5
            col["reason"] = "return_free"
            logger.info(
                "STOCK_HEADER_RETURN_FREE ignored col_index=%s text=%r",
                col.get("col_index"),
                col.get("header_text"),
            )
        elif left_group == "sales" or left_canon in {
            "sales_qty",
            "sales_value",
            "free_out_qty",
        }:
            col["canonical"] = "free_out_qty"
            col["confidence"] = 0.6
            col["reason"] = "neighbour"
        elif left_group == "sales_return" or left_canon in {
            "sales_return_qty",
        }:
            col["canonical"] = "ignore"
            col["confidence"] = 0.5
            col["reason"] = "return_free"
            logger.info(
                "STOCK_HEADER_RETURN_FREE ignored col_index=%s text=%r",
                col.get("col_index"),
                col.get("header_text"),
            )
        elif right_group == "purchase":
            col["canonical"] = "free_in_qty"
            col["confidence"] = 0.6
            col["reason"] = "neighbour"
        elif right_group == "sales":
            col["canonical"] = "free_out_qty"
            col["confidence"] = 0.6
            col["reason"] = "neighbour"
        else:
            col["canonical"] = "ignore"
            col["confidence"] = 0.0
            col["reason"] = "AMBIGUOUS_FREE"
            errors.append(
                {
                    "code": "AMBIGUOUS_FREE",
                    "message": f"Free/scheme column at col_index={col['col_index']} has no purchase/sales neighbour",
                    "col_index": col["col_index"],
                }
            )

    # Total kept when it sits between opening/purchase and sales/closing.
    groups_in_order = [c.get("group") for c in prelim]
    for i, col in enumerate(prelim):
        if col["canonical"] != "total_qty" and col.get("group") != "total":
            continue
        left_groups = {g for g in groups_in_order[:i] if g}
        right_groups = {g for g in groups_in_order[i + 1 :] if g}
        has_left = bool(left_groups & {"opening", "purchase"})
        has_right = bool(right_groups & {"sales", "closing"})
        if has_left and has_right:
            col["canonical"] = "total_qty"
            col["reason"] = col.get("reason") or "total_between"
        else:
            col["canonical"] = "ignore"
            col["confidence"] = 0.0
            col["reason"] = "total_not_between"

    # Bare "SR" between purchase and closing with no SALE column → sales_qty.
    # Stock grids often label the sale column SR when SALE is absent.
    has_sales_qty = any(c.get("canonical") == "sales_qty" for c in prelim)
    if not has_sales_qty:
        for i, col in enumerate(prelim):
            if col.get("canonical") != "sales_return_qty":
                continue
            hdr_norm = normalize_header(str(col.get("header_text") or ""))
            hdr_compact = re.sub(r"\s+", "", hdr_norm)
            if hdr_compact not in {"sr", "sret"} and hdr_norm not in {"s r", "s.r"}:
                continue
            left_groups = {c.get("group") for c in prelim[:i] if c.get("group")}
            right_groups = {c.get("group") for c in prelim[i + 1 :] if c.get("group")}
            if not (left_groups & {"opening", "purchase"} and right_groups & {"closing"}):
                continue
            col["canonical"] = "sales_qty"
            col["group"] = "sales"
            col["is_value"] = False
            col["confidence"] = max(float(col.get("confidence") or 0.0), 0.85)
            col["reason"] = "sr_as_sales_no_sale_col"

    # Bare QTY/VALUE pairs (parent OPENING/RECEIPT/ISSUE headers lost): assign
    # left-to-right opening → purchase → sales → closing. Geometry/order only.
    _apply_bare_qty_value_sequence(prelim, errors)
    # Saleable Stock Report: parent Opn/Rec/Issue/Bal lost; only (Q+F) remains.
    _apply_qf_qty_sequence(prelim, errors)
    # Group Wise Sales: Op/Purchase/Free/Ret/Sales Qty/Cl.Stock (before dedup).
    _apply_group_wise_sales_sequence(prelim, errors)
    # Group Wise OpValue: Purchase|Free|Value|Sales|Free|Value mid columns.
    _apply_group_wise_opvalue_sequence(prelim, errors)
    # LstSL|Open|Recd|Sales|Close: Close misread as Open. after Sales.
    _apply_lstsl_close_after_sales(prelim, errors)
    # Stock Report: L.Sales|Cur.Sls → lms|sales_qty (never L.Sales as period sales).
    _apply_l_sales_cur_sls_pair(prelim, errors)
    # Sales|L.M.S.|Purc.|SALES|SALES|Closing — truncated return/free labels.
    _apply_lms_sales_return_sales_free_sequence(prelim, errors)

    # SALE+FREE|CL STCK|ORDER VALUE: ORDER VALUE is closing stock money.
    _promote_order_value_after_closing(prelim)
    # LASTMON|OPEN with collapsed Receipts/Issues parent bands (no COMP/SALE).
    _apply_lastmon_open_comp_band_sequence(prelim, errors)

    # Op.Stk / SL/Iss / CL.Stk: glued "SL" + "/Iss" is one sales_qty band.
    _coalesce_sl_iss_qty_headers(prelim)
    # Receipt|Receipt/Pur and Closing|Closing Bala: right column is VALUE.
    _promote_adjacent_same_group_qty_to_value(prelim)
    # Stock and Sale: Closing | Purchase | Sale | Stock → value triad.
    _promote_trailing_purchase_sale_stock_values(prelim)

    # Name + Product both → product_name: keep Product (SKU), demote Name.
    _apply_prefer_product_over_name(prelim, errors)
    # Item | Item Name → product_code | product_name (Months SS Report family).
    _apply_item_code_before_name(prelim, errors)
    # Product | Product Name adjacent → left is product_code, right stays product_name.
    _apply_product_before_product_name_as_code(prelim, errors)

    # Sales|Sales|Sales Value → free_out between sales_qty and sales_value.
    _promote_sales_free_before_value(prelim)
    # Op-St.|amount, Receipt|amount, Sale|amount, Cl. Stock|AMOUNT.
    _promote_movement_value_followers(prelim)
    # Closing parent band sat on the sales value; the following Qty is closing.
    _repair_closing_band_on_sales_value(prelim)
    _repair_ssa_ue_value_closing_dump(prelim)
    _repair_closing_as_on_total_stock(prelim)

    # Deduplicate canonical fields: keep higher confidence.
    # lms may appear twice (Previous Last Sale | Previous Sale) — both history.
    best: Dict[str, int] = {}
    for i, col in enumerate(prelim):
        canon = col["canonical"]
        if canon in {"ignore", None, "lms"}:
            continue
        if canon not in best:
            best[canon] = i
            continue
        j = best[canon]
        if col["confidence"] > prelim[j]["confidence"]:
            prelim[j]["canonical"] = "ignore"
            prelim[j]["reason"] = "DUPLICATE_CANONICAL"
            errors.append(
                {
                    "code": "DUPLICATE_CANONICAL",
                    "message": f"Duplicate {canon} at col_index={prelim[j]['col_index']}; keeping col_index={col['col_index']}",
                    "col_index": prelim[j]["col_index"],
                    "canonical": canon,
                }
            )
            best[canon] = i
        else:
            col["canonical"] = "ignore"
            col["reason"] = "DUPLICATE_CANONICAL"
            errors.append(
                {
                    "code": "DUPLICATE_CANONICAL",
                    "message": f"Duplicate {canon} at col_index={col['col_index']}; keeping col_index={prelim[j]['col_index']}",
                    "col_index": col["col_index"],
                    "canonical": canon,
                }
            )

    columns = []
    for c in prelim:
        col_out = {
            "col_index": c["col_index"],
            "header_text": c["header_text"],
            "canonical": c["canonical"] if c["canonical"] in CANONICAL_FIELDS else "ignore",
            "confidence": float(c["confidence"]),
            "is_value": bool(c["is_value"]),
            "reason": c["reason"],
        }
        if c.get("x_center") is not None:
            col_out["x_center"] = c.get("x_center")
        if c.get("x0") is not None:
            col_out["x0"] = c.get("x0")
        if c.get("x1") is not None:
            col_out["x1"] = c.get("x1")
        columns.append(col_out)

    resolved = {c["canonical"] for c in columns if c["canonical"] != "ignore"}
    # Usable when at least two of the four core qty columns are present.
    # closing_qty is optional (phone crops often omit it).
    _CORE_QTY = {"opening_qty", "purchase_qty", "sales_qty", "closing_qty"}
    if len(resolved & _CORE_QTY) < 2:
        errors.append(
            {
                "code": "MISSING_CORE_COLUMNS",
                "message": (
                    "Need at least two of opening_qty/purchase_qty/sales_qty/closing_qty"
                ),
                "resolved": sorted(resolved),
            }
        )

    return {"columns": columns, "errors": errors}


def _trailing_sales_closing_money_enabled() -> bool:
    return os.getenv(
        "STOCK_HEADER_TRAILING_SALES_CLOSING_MONEY", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


_MONEY_TEXT = re.compile(
    r"^-?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?$|^-?\d+\.\d{1,2}$"
)


def _fill_trailing_sales_closing_money(
    row_tokens: Sequence[Dict[str, Any]],
    columns: Sequence[Dict[str, Any]],
    fields: Dict[str, Optional[str]],
) -> None:
    """Fill / correct sales_value/closing_value from money right of closing qty.

    Tight Sal Val / Stk.Valu / Order bands can swap amounts or push Stk.Valu
    into order_qty. When both value columns exist, assign trailing money
    left-to-right onto those fields from printed tokens only.
    """
    if not _trailing_sales_closing_money_enabled() or not isinstance(fields, dict):
        return
    if "sales_value" not in fields or "closing_value" not in fields:
        return

    closing_qty_x = None
    for col in columns:
        if not isinstance(col, dict) or col.get("x_center") is None:
            continue
        if str(col.get("canonical") or "") == "closing_qty":
            closing_qty_x = float(col["x_center"])
            break
    if closing_qty_x is None:
        return

    money: List[Tuple[float, str]] = []
    for tok in row_tokens:
        if not isinstance(tok, dict) or tok.get("x") is None:
            continue
        text = str(tok.get("text") or "").strip()
        if not _MONEY_TEXT.match(text):
            continue
        x = float(tok["x"])
        if x <= closing_qty_x + 0.001:
            continue
        money.append((x, text))
    money.sort(key=lambda item: item[0])
    if not money:
        return

    if len(money) == 2:
        sales_t, closing_t = money[0][1], money[1][1]
        # A qty printed just right of the closing header (57.00) matches the
        # money pattern. Never write that qty over a real sales/closing value.
        _qty_fields = (
            "opening_qty",
            "purchase_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
        )

        def _same_qty(raw: str) -> bool:
            try:
                num = float(str(raw).replace(",", ""))
            except (TypeError, ValueError):
                return False
            for key in _qty_fields:
                other = fields.get(key)
                if other in (None, ""):
                    continue
                try:
                    if abs(num - float(str(other).replace(",", ""))) < 0.011:
                        return True
                except (TypeError, ValueError):
                    continue
            return False

        if _same_qty(sales_t) or _same_qty(closing_t):
            logger.info(
                "STOCK_HEADER_TRAILING_SALES_CLOSING_MONEY skip_qty_token "
                "sales=%s closing=%s was_sales=%s was_closing=%s",
                sales_t,
                closing_t,
                fields.get("sales_value"),
                fields.get("closing_value"),
            )
            return
        if (
            fields.get("sales_value") != sales_t
            or fields.get("closing_value") != closing_t
        ):
            logger.info(
                "STOCK_HEADER_TRAILING_SALES_CLOSING_MONEY pair sales=%s closing=%s "
                "was_sales=%s was_closing=%s",
                sales_t,
                closing_t,
                fields.get("sales_value"),
                fields.get("closing_value"),
            )
        fields["sales_value"] = sales_t
        fields["closing_value"] = closing_t
        order_raw = fields.get("order_qty")
        if isinstance(order_raw, str) and order_raw.strip() in {sales_t, closing_t}:
            fields["order_qty"] = None
        return

    need_sales = fields.get("sales_value") in (None, "")
    need_closing = fields.get("closing_value") in (None, "")
    if not need_sales and not need_closing:
        order_raw = fields.get("order_qty")
        if isinstance(order_raw, str) and _MONEY_TEXT.match(order_raw.strip()):
            if order_raw.strip() in {
                str(fields.get("sales_value") or "").strip(),
                str(fields.get("closing_value") or "").strip(),
            }:
                fields["order_qty"] = None
        return

    order_raw = fields.get("order_qty")
    if (
        need_closing
        and isinstance(order_raw, str)
        and _MONEY_TEXT.match(order_raw.strip())
    ):
        fields["closing_value"] = order_raw.strip()
        fields["order_qty"] = None
        need_closing = False
        logger.info(
            "STOCK_HEADER_TRAILING_SALES_CLOSING_MONEY reclaim_order=%s",
            order_raw.strip(),
        )

    slots: List[str] = []
    if need_sales:
        slots.append("sales_value")
    if need_closing:
        slots.append("closing_value")
    if not slots:
        return

    claimed = {
        str(fields.get("sales_value") or "").strip(),
        str(fields.get("closing_value") or "").strip(),
    }
    unused = []
    for _x, text in money:
        if text in claimed:
            continue
        try:
            num = float(str(text).replace(",", ""))
        except (TypeError, ValueError):
            num = None
        qty_hit = False
        if num is not None:
            for key in (
                "opening_qty",
                "purchase_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
            ):
                other = fields.get(key)
                if other in (None, ""):
                    continue
                try:
                    if abs(num - float(str(other).replace(",", ""))) < 0.011:
                        qty_hit = True
                        break
                except (TypeError, ValueError):
                    continue
        if qty_hit:
            continue
        unused.append(text)
    for canon, text in zip(slots, unused):
        fields[canon] = text
        logger.info(
            "STOCK_HEADER_TRAILING_SALES_CLOSING_MONEY %s=%s",
            canon,
            text,
        )


def assign_cells(
    row_tokens: List[Dict[str, Any]],
    columns: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Assign row tokens to resolved columns.

    Cell-index mode: tokens with col_index (or columns without geometry).
    Geometry mode: tokens with x; columns must carry x_center.
    """
    errors: List[Dict[str, Any]] = []
    fields: Dict[str, Optional[str]] = {
        c["canonical"]: None
        for c in columns
        if c.get("canonical") and c["canonical"] != "ignore"
    }

    # Attach x_center onto columns if present in the column dict.
    col_by_index = {int(c["col_index"]): c for c in columns}
    has_geometry = any(
        t.get("x") is not None for t in row_tokens if isinstance(t, dict)
    ) and any(c.get("x_center") is not None for c in columns)

    if not has_geometry:
        # Direct by col_index.
        for token in row_tokens:
            if not isinstance(token, dict):
                continue
            idx = token.get("col_index")
            if idx is None:
                continue
            col = col_by_index.get(int(idx))
            if not col or col.get("canonical") == "ignore":
                continue
            canon = col["canonical"]
            raw = token.get("text")
            raw_s = None if raw is None else str(raw)
            if fields.get(canon) is not None and raw_s not in (None, ""):
                fields[canon] = None
                errors.append(
                    {
                        "code": "CELL_COLLISION",
                        "message": f"Two tokens for {canon}",
                        "col_index": int(idx),
                    }
                )
            else:
                fields[canon] = raw_s
        _rehome_shifted_sale_free_return(fields, columns=columns)
        return {"fields": fields, "errors": errors}

    # Geometry assignment.
    # Optionally keep ignore columns as absorbers so Rate/NRV tokens do not
    # spill into neighbouring opening/closing bands. Date/expiry ignore columns
    # always absorb — otherwise Op.Value|Expiry|Pur.Qnt bands collapse and
    # amounts land in the wrong movement field.
    absorb_ignore = _absorb_ignore_geometry_enabled()
    absorb_interior = _absorb_interior_ignore_enabled()
    kept_xs: List[float] = []
    if absorb_interior and not absorb_ignore:
        for c in columns:
            if c.get("x_center") is None:
                continue
            canon = str(c.get("canonical") or "ignore")
            if canon != "ignore":
                kept_xs.append(float(c["x_center"]))
    interior_lo = min(kept_xs) if kept_xs else None
    interior_hi = max(kept_xs) if kept_xs else None
    centers: List[Tuple[int, float, str]] = []
    date_ignore_absorbers = 0
    interior_ignore_absorbers = 0
    for c in columns:
        if c.get("x_center") is None:
            continue
        canon = str(c.get("canonical") or "ignore")
        reason = str(c.get("reason") or "")
        xc = float(c["x_center"])
        is_date_ignore = canon == "ignore" and reason == "date_or_near_expiry"
        is_serial_ignore = canon == "ignore" and reason == "serial_number_header"
        # Company/stockist Name left of Product must absorb (ZEAL / HIMALAYA-).
        is_name_before_product = (
            canon == "ignore" and reason == "name_before_product"
        )
        hdr_norm = normalize_header(c.get("header_text") or c.get("text"))
        is_code_ignore = canon == "ignore" and hdr_norm in {
            "code",
            "item code",
            "product code",
            "sku",
            "itemcode",
            "prod code",
        }
        is_interior_ignore = (
            canon == "ignore"
            and not absorb_ignore
            and not is_date_ignore
            and not is_serial_ignore
            and not is_name_before_product
            and not is_code_ignore
            and interior_lo is not None
            and interior_hi is not None
            and interior_lo < xc < interior_hi
        )
        # Transit / Transit.Val sit right of CL.Value; dropping them spills 0.00
        # into closing_value and CELL_COLLISION-nulls the printed amount.
        is_trailing_ignore = (
            canon == "ignore"
            and not absorb_ignore
            and not is_date_ignore
            and not is_serial_ignore
            and not is_name_before_product
            and not is_code_ignore
            and not is_interior_ignore
            and interior_hi is not None
            and xc > interior_hi
            and _absorb_interior_ignore_enabled()
        )
        if (
            canon == "ignore"
            and not absorb_ignore
            and not is_date_ignore
            and not is_serial_ignore
            and not is_name_before_product
            and not is_code_ignore
        ):
            if is_interior_ignore or is_trailing_ignore:
                interior_ignore_absorbers += 1
            else:
                continue
        if is_date_ignore:
            date_ignore_absorbers += 1
        centers.append((int(c["col_index"]), xc, canon))
    centers.sort(key=lambda t: t[1])
    if absorb_ignore or date_ignore_absorbers or interior_ignore_absorbers:
        logger.info(
            "STOCK_HEADER_ABSORB_IGNORE_GEOMETRY centers=%s ignore_absorbers=%s "
            "date_ignore=%s interior_ignore=%s flag=%s",
            len(centers),
            sum(1 for _i, _x, c in centers if c == "ignore"),
            date_ignore_absorbers,
            interior_ignore_absorbers,
            absorb_ignore,
        )
    if len(centers) < 2:
        pitch = 50.0
    else:
        gaps = [centers[i + 1][1] - centers[i][1] for i in range(len(centers) - 1)]
        pitch = float(median(gaps)) if gaps else 50.0
        if pitch <= 0:
            pitch = 50.0

    # Midpoint bands (default ON). Kill switch STOCK_HEADER_COLUMN_BANDS=false
    # restores nearest-centre assign for rollback without code revert.
    if _column_bands_enabled():
        result = _assign_cells_by_column_bands(
            row_tokens,
            centers,
            pitch,
            fields,
            peel_serial=_row_has_serial_header(columns),
        )
        _fill_trailing_sales_closing_money(
            row_tokens, columns, result.get("fields") or fields
        )
        return result

    # Legacy nearest-centre assign (flag off).
    # Map col_index -> list of assigned token texts (detect collisions).
    bucket: Dict[int, List[str]] = {idx: [] for idx, _x, _c in centers}
    ambiguous_canons: set = set()

    for token in row_tokens:
        if not isinstance(token, dict) or token.get("x") is None:
            continue
        tx = float(token["x"])
        raw = str(token.get("text") or "")
        # Distances to each column centre.
        dists = [(abs(tx - x), idx, canon) for idx, x, canon in centers]
        dists.sort(key=lambda d: d[0])
        if not dists:
            errors.append({"code": "UNASSIGNED_TOKEN", "message": raw, "x": tx})
            continue
        best_dist, best_idx, best_canon = dists[0]
        if best_dist > 0.65 * pitch:
            errors.append(
                {
                    "code": "UNASSIGNED_TOKEN",
                    "message": raw,
                    "x": tx,
                    "nearest_col": best_idx,
                }
            )
            continue
        if len(dists) >= 2:
            second = dists[1][0]
            if abs(best_dist - second) < 0.10 * pitch:
                errors.append(
                    {
                        "code": "AMBIGUOUS_CELL",
                        "message": raw,
                        "x": tx,
                        "cols": [dists[0][1], dists[1][1]],
                    }
                )
                for _d, _i, amb_canon in dists[:2]:
                    if amb_canon == "ignore":
                        continue
                    ambiguous_canons.add(amb_canon)
                    fields[amb_canon] = None
                continue
        bucket[best_idx].append(raw)

    for idx, _x, canon in centers:
        if canon == "ignore":
            continue
        if canon in ambiguous_canons:
            fields[canon] = None
            continue
        _finalize_qty_bucket(bucket.get(idx) or [], canon, fields, errors, idx)

    _rehome_shifted_sale_free_return(fields, columns=columns)
    return {"fields": fields, "errors": errors}


def _sale_shift_from_free_return_enabled() -> bool:
    """STOCK_HEADER_SALE_SHIFT_FROM_FREE_RET — Sale Qty under Free, Value under Ret.

    Default ON. Months SS Report prints Sale Qty/Value right-shifted onto
    Sale F.Qty / Sale Ret when Free/Ret are blank. Remaps headers only.
    Kill switch: STOCK_HEADER_SALE_SHIFT_FROM_FREE_RET=false.
    """
    return os.getenv(
        "STOCK_HEADER_SALE_SHIFT_FROM_FREE_RET", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}


# Analysis-grid chrome that coexists with real Sale Free / Sale Return slots.
# Months SS Report shift (Sale F.Qty|Sale Ret only) does not print these.
_SALE_FREE_RETURN_ANALYSIS_CANONS = frozenset(
    {
        "purchase_return_qty",
        "other_outward_qty",
        "free_in_qty",
    }
)


def _rehome_shifted_sale_free_return(
    fields: Dict[str, Optional[str]],
    columns: Optional[Sequence[Dict[str, Any]]] = None,
) -> bool:
    """Move free_out→sales_qty and sales_return→sales_value when sale cols empty.

    Skip when a real sales_qty column exists (Sale / Sale *), or when the sheet
    is a Sale*|Sale Free|Sale Return analysis grid (Purchase Free / Purchase
    Return / Others chrome). Blank Sale cells on those grids must not promote
    Sale Return into sales_value — even if Vision dropped the Sale* header.
    """
    if not _sale_shift_from_free_return_enabled() or not isinstance(fields, dict):
        return False
    if fields.get("sales_qty") not in (None, ""):
        return False
    if fields.get("sales_value") not in (None, ""):
        return False
    if columns:
        canons = {
            col.get("canonical")
            for col in columns
            if isinstance(col, dict)
        }
        if "sales_qty" in canons:
            logger.info(
                "STOCK_HEADER_SALE_SHIFT_FROM_FREE_RET skipped "
                "reason=explicit_sales_qty_column"
            )
            return False
        if canons & _SALE_FREE_RETURN_ANALYSIS_CANONS:
            logger.info(
                "STOCK_HEADER_SALE_SHIFT_FROM_FREE_RET skipped "
                "reason=analysis_grid_free_return_chrome"
            )
            return False
    free = fields.get("free_out_qty")
    sret = fields.get("sales_return_qty")
    if free in (None, "") or sret in (None, ""):
        return False
    free_n = parse_number(free)
    sret_n = parse_number(sret)
    if free_n is None or sret_n is None:
        return False
    sret_raw = str(sret).replace(",", "")
    looks_like_money = bool(re.search(r"\.\d", sret_raw)) or (
        abs(sret_n) >= 100 and abs(sret_n) > abs(free_n)
    )
    if not looks_like_money:
        return False
    fields["sales_qty"] = free
    fields["sales_value"] = sret
    fields["free_out_qty"] = None
    fields["sales_return_qty"] = None
    logger.info(
        "STOCK_HEADER_SALE_SHIFT_FROM_FREE_RET sales_qty=%r sales_value=%r",
        free,
        sret,
    )
    return True


# Consecutive Greek τ..ύ (U+03C4..U+03CD) are a common PDF ToUnicode miss
# for digits 0-9. Mapping is codepoint - 0x03C4; no-op when absent.
_PSEUDO_DIGIT_START = 0x03C4
_PSEUDO_DIGIT_END = 0x03CD


_CID_GLYPH_RE = re.compile(r"\(cid:\d+\)", re.I)


def decode_pdf_pseudo_digits(text: Any) -> str:
    """Map PDF pseudo-digit Greek letters τ..ύ onto ASCII 0-9.

    Also strips pdfplumber ``(cid:N)`` glyph placeholders (often a newline).
    """
    raw = "" if text is None else str(text)
    if not raw:
        return raw
    original = raw
    raw = _CID_GLYPH_RE.sub("", raw)
    out: List[str] = []
    changed = raw != original
    for ch in raw:
        cp = ord(ch)
        if _PSEUDO_DIGIT_START <= cp <= _PSEUDO_DIGIT_END:
            out.append(chr(ord("0") + (cp - _PSEUDO_DIGIT_START)))
            changed = True
        else:
            out.append(ch)
    return "".join(out) if changed else original


def decode_pdf_word_tokens(words: Any) -> Any:
    """Decode pseudo-digits on pdfplumber/fitz word tokens. Other shapes pass through."""
    if not words:
        return words
    decoded: List[Any] = []
    for word in words:
        if isinstance(word, dict):
            item = dict(word)
            if "text" in item:
                item["text"] = decode_pdf_pseudo_digits(item.get("text"))
            decoded.append(item)
        elif isinstance(word, (list, tuple)) and len(word) > 4:
            seq = list(word)
            seq[4] = decode_pdf_pseudo_digits(seq[4])
            decoded.append(tuple(seq) if isinstance(word, tuple) else seq)
        else:
            decoded.append(word)
    return decoded


def _peel_trailing_expiry_enabled() -> bool:
    """STOCK_PARSE_PEEL_TRAILING_EXPIRY — peel date glued onto amount cells.

    Default ON. Vision often merges CLOSING VALUE + EXPIRY into one cell
    ("81.56 01-Nov-28"). Digits are kept; the date token is dropped.
    """
    return os.getenv(
        "STOCK_PARSE_PEEL_TRAILING_EXPIRY", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _eu_decimal_comma_enabled() -> bool:
    """STOCK_PARSE_EU_DECIMAL_COMMA — treat NNNN,DD as decimal (not thousands).

    Default ON. OCR/Vision often emits 4814,00 for printed 4814.00; stripping
    the comma alone yields 481400. Indian 1,234 / 1,23,456 stay thousands.
    Kill switch: STOCK_PARSE_EU_DECIMAL_COMMA=false.
    """
    return os.getenv(
        "STOCK_PARSE_EU_DECIMAL_COMMA", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _dollar_as_five_ocr_enabled() -> bool:
    """STOCK_PARSE_DOLLAR_AS_FIVE — \"$952\" OCR of 5952 (5→$).

    Default ON. Months SS Report Closing Amt sometimes prints \"$952\" next to
    a clean 5952 Stock Amt; bare \"$\" strip would keep the wrong 952.
    Kill switch: STOCK_PARSE_DOLLAR_AS_FIVE=false.
    """
    return os.getenv(
        "STOCK_PARSE_DOLLAR_AS_FIVE", "true"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


_TRAILING_EXPIRY_AFTER_AMOUNT = re.compile(
    r"^(?P<num>-?\d{1,3}(?:,\d{2,3})*(?:\.\d+)?|-?\d+(?:\.\d+)?)\s+"
    r"(?:"
    r"\d{1,2}[-/](?:[A-Za-z]{3}|\d{1,2})(?:[-/]\d{2,4})?"  # 01-Nov-28 / 01/12/28
    r"|"
    r"\d{1,2}/\d{4}"  # MM/YYYY e.g. 11/2028 on STOCK REPORT Cl.Value
    r")\s*$"
)

# Single comma + 1–2 fraction digits, no other separators → decimal comma.
_EU_DECIMAL_COMMA = re.compile(r"^(-?\d+),(\d{1,2})$")
# Unseparated 4+ digit prefix + 4+ decimal tail (e.g. "5505,75000") or leading
# "0," (e.g. "0,7500"): never valid Indian/Western thousands grouping.
_EU_DECIMAL_COMMA_LONG = re.compile(r"^(?:(-?\d{4,}),(\d{4,})|(-?0),(\d{3,}))$")

# Footer chrome: "N indicates Non Moving Stock" / "E stands for Short Expiry".
# Qty cells print as "16 N" / "16N" / "3 E" — peel the letter, keep the qty.
_STOCK_STATUS_MARKER_RE = re.compile(
    r"^(?P<num>.+?)\s*(?P<marker>[EN])\s*$",
    re.I,
)


def parse_qty_with_stock_marker(
    raw: Any, *, allow_internal_spaces: bool = False
) -> Tuple[Optional[float], Optional[str]]:
    """Parse a qty cell that may carry a trailing non-moving / short-expiry marker.

    Returns ``(qty, marker)`` where marker is ``\"N\"`` / ``\"E\"`` or None.
    Never invents a qty — unreadable cells return ``(None, None)``.
    """
    if raw is None or isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        return float(raw), None
    text = decode_pdf_pseudo_digits(str(raw).strip())
    if not text:
        return None, None
    marker: Optional[str] = None
    # Do not treat unit "NOs"/"Nos" as the N marker — unit peel runs in parse_number.
    if not re.search(r"(?i)\b(?:nos?|pcs?|units?|qty|qnty)\.?$", text):
        m = _STOCK_STATUS_MARKER_RE.match(text)
        if m and not re.search(r"[A-Za-z]", m.group("num")):
            marker = m.group("marker").upper()
            text = m.group("num").strip()
    qty = parse_number(text, allow_internal_spaces=allow_internal_spaces)
    if qty is None:
        return None, None
    return float(qty), marker


def parse_number(raw: Any, *, allow_internal_spaces: bool = False) -> Optional[float]:
    """Parse a printed quantity/amount into float|None.

    Handles Indian grouping, accounting negatives, dashes/nil as None,
    and 0 / 0.00 as 0.0. Internal spaces only when allow_internal_spaces.
    Also peels trailing stock-status markers (``16 N`` / ``3E``) so closing
    qty is never marked missing when the digit is printed.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = decode_pdf_pseudo_digits(str(raw).strip())
    if not text:
        return None
    lower = text.lower()
    if lower in {"-", "--", "—", "nil", "n/a", "na", "none", "null", "."}:
        return None

    negative = False
    # Tally Stock Category Summary: (-)232 / (-)2,232.83 (minus before digits).
    tally_neg = re.match(r"^\(-\)\s*(.+)$", text)
    if tally_neg:
        negative = True
        text = tally_neg.group(1).strip()
    elif text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    elif text.endswith("-") and not text.startswith("-"):
        negative = True
        text = text[:-1].strip()

    # Qty cells often glue the unit: "1,344 NOs" / "559 Nos" / "14 PCS".
    unit_glued = re.match(
        r"^(.+?)\s+(?:NOs?|NOS|Nos|pcs|PCS|Pcs|pc|units?|qty|qnty)\.?$",
        text,
        re.I,
    )
    if unit_glued:
        text = unit_glued.group(1).strip()
    else:
        # Non-moving / short-expiry marker after the digit (not a unit).
        marker_glued = _STOCK_STATUS_MARKER_RE.match(text)
        if marker_glued and not re.search(r"[A-Za-z]", marker_glued.group("num")):
            text = marker_glued.group("num").strip()

    # Peel BEFORE digit-space collapse — otherwise "81.56 01-Nov-28" becomes
    # "81.5601-Nov-28" and fails. Pipe gutter peel handles "|" forms below.
    if _peel_trailing_expiry_enabled():
        peeled = _TRAILING_EXPIRY_AFTER_AMOUNT.match(text)
        if peeled:
            logger.info(
                "STOCK_PARSE_PEEL_TRAILING_EXPIRY raw=%r num=%s",
                text[:48],
                peeled.group("num"),
            )
            text = peeled.group("num")

    if allow_internal_spaces:
        # OCR space standing in for a decimal point: "28 00"→28.00, "176 51"→176.51.
        # Only when the right side is exactly 2 digits (paisa / Primary_qty style).
        # Do NOT collapse "1 234" (3+ digit group) this way.
        dec_space = re.fullmatch(r"(-?\d+)\s+(\d{2})", text)
        if dec_space:
            text = f"{dec_space.group(1)}.{dec_space.group(2)}"
        else:
            text = re.sub(r"(?<=\d)\s+(?=\d)", "", text)

    # Strip currency markers.
    text = text.replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    # OCR: leading "$" on a 3-digit integer is often a misread "5" ("$952"→5952).
    # Real currency "$12.50" / "$1234" is handled by stripping "$" below.
    if _dollar_as_five_ocr_enabled():
        dollar_ocr = re.fullmatch(r"\$(\d{3})$", text)
        if dollar_ocr:
            repaired = f"5{dollar_ocr.group(1)}"
            logger.info(
                "STOCK_PARSE_DOLLAR_AS_FIVE raw=%r -> %s", text[:48], repaired
            )
            text = repaired
    text = text.replace("$", "").strip()
    # OCR/European decimal comma BEFORE thousands strip: "4814,00" → "4814.00".
    # Do not touch Indian thousands ("1,234", "1,23,456") or mixed "4,814.00".
    if _eu_decimal_comma_enabled():
        eu = _EU_DECIMAL_COMMA.fullmatch(text)
        if eu:
            logger.info(
                "STOCK_PARSE_EU_DECIMAL_COMMA raw=%r -> %s.%s",
                text[:48],
                eu.group(1),
                eu.group(2),
            )
            text = f"{eu.group(1)}.{eu.group(2)}"
        else:
            eu_long = _EU_DECIMAL_COMMA_LONG.fullmatch(text)
            if eu_long:
                int_p = eu_long.group(1) if eu_long.group(1) is not None else eu_long.group(3)
                frac_p = eu_long.group(2) if eu_long.group(2) is not None else eu_long.group(4)
                logger.info(
                    "STOCK_PARSE_EU_DECIMAL_COMMA raw=%r -> %s.%s",
                    text[:48],
                    int_p,
                    frac_p,
                )
                text = f"{int_p}.{frac_p}"
    text = text.replace(",", "")
    # Pipe-ruled PDFs glue gutters / expiry onto amounts ("33.00|", "1884.14|05/2029|").
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    # Multiple dots where thousands commas were read as dots:
    # "99.595.10" -> "99595.10", "1.664." -> "1664", "1.23.456.78" -> "123456.78".
    if text.count(".") >= 2:
        multi_dot = re.fullmatch(
            r"(-?(?:\d{1,2}\.)*\d{1,3}(?:\.\d{3})+)\.(\d{1,2})?",
            text,
        )
        if multi_dot:
            int_part = multi_dot.group(1).replace(".", "")
            frac_part = multi_dot.group(2)
            rebuilt = f"{int_part}.{frac_part}" if frac_part else int_part
            logger.info(
                "STOCK_PARSE_MULTI_DOT_THOUSANDS raw=%r -> %s",
                text[:48],
                rebuilt,
            )
            text = rebuilt
    # Vision/OCR often truncates money as "9,877." / "3,123." — trailing dot,
    # no fraction digits. Keep the printed integer part; never invent decimals.
    if re.fullmatch(r"-?\d+\.", text):
        text = text[:-1]
    if not text:
        return None
    sci = re.fullmatch(r"-?\d+(?:\.\d+)?[eE][+-]\d{1,3}", text)
    if sci:
        try:
            value = float(text)
        except ValueError:
            return None
        if abs(value) < 1e-6:
            return 0.0
        return -abs(value) if negative else value
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if negative:
        value = -abs(value)
    return value
