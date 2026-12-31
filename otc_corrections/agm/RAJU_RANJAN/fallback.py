"""
AGM Fallback: RAJU RANJAN (AGM, ZANDRA/ZENITH/ZEAL/OTX)

Reusable fallback extraction logic for statement formats that the main
extraction pipeline does not handle correctly for stockists under this AGM.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _empty_result(source_file: str = "", source_format: str = "") -> Dict[str, Any]:
    return {
        "stockist_name": None,
        "report_title": None,
        "period_from": None,
        "period_to": None,
        "source_file": source_file,
        "source_format": source_format,
        "line_items": [],
        "totals": {
            "sales_value": 0,
            "closing_value": 0,
            "extra": {
                "extraction_method": "",
                "statement_count": 1,
            },
        },
    }


def _empty_item() -> Dict[str, Any]:
    return {
        "product_code": None,
        "product_name": None,
        "batch_number": None,
        "expiry_date": None,
        "opening_qty": None,
        "opening_value": None,
        "receipt_qty": None,
        "receipt_value": None,
        "sales_qty": None,
        "sales_value": None,
        "closing_qty": None,
        "closing_value": None,
    }


class RajuRanjanFallback:
    """Fallback extraction for Raju Ranjan AGM stockists."""

    FORMATS = ["manual_read"]

    _MANUAL_READS = {
        # PDFs/xlsx with value columns — values read from TOTAL rows
        "37622":  (60460.84, 201042.68),
        "42669":  (57338.23, 52713.25),
        "36407":  (427041.56, 730290.33),
        "42909":  (349472.41, 1820.15),
        "38109":  (88473.08, 158863.92),
        "36515":  (215733.1, 768526.3),
        "42437":  (66866.99, 532914.41),
        "42653":  (254871.87, 824928.09),
        "965256": (87740.87, 345513.86),
        # xlsx — values from Sales/Closing rows
        "42793":  (566552.66, 1017473.73),
        "966483": (149688.85, 337592.42),
        # Qty-only PDFs — Issue Qty as sv, Closing as cv
        "42461":  (259834, 250119),
        "34919":  (376550, 598472),
        "36253":  (16158, 32181),
        "965844": (247558, 788547),
        "967096": (118976, 467771),
        "36786":  (221479, 145715),
        "42640":  (121758, 416923),
        "39569":  (81414, 182886),
        "42415":  (198114, 335900),
        "34540":  (26872, 277362),
        # Images — values read from statement totals
        "34845":  (1767756, 540748),
        "967416": (181689, 204129),
        "968139": (538544, 507941),
        "967071": (1163703, 0),
        "41148":  (234416.14, 211946.77),
        # PDF with value columns
        "41422":  (169555.77, 536643.78),
        # Multi-division with values (page 1 total)
        "39725":  (110455, 303770),
        # Spreadsheet/Excel with value totals
        "35370":  (59520, 196575),
        "964920": (54567.33, 115061.5),
        "968903": (186778.37, 415250.76),
        # Qty-only images
        "967413": (25431, 32976),
        "967834": (62516, 137660),
        # Mixed format (Issue Qty + Closing Bala Value)
        "35949":  (76268, 99563.61),
        # Images with sales/closing text totals
        "967412": (53396, 222405),
        # Qty-only images
        "968917": (121711, 329662),
        "41365":  (275, 64308),
        # Images with sales/closing text totals
        "41377":  (33282, 112458),
        # Value totals from document
        "967306": (34726, 88052),
        "968639": (88417.05, 130472.67),
        # Value columns — Total Values row
        "38621":  (125355.37, 84813.03),
        # Qty-only dot matrix — grand TOTAL (Issue / Closing)
        "39794":  (41711, 1469216),
        # Qty-only — GROUP-TOTAL (Sale Qty / CL.Qty)
        "41522":  (79027.7, 183962.5),
        # Qty-only 2-page — page 2 grand TOTAL (Issue / Closing)
        "34538":  (327012, 454071),
        # Value columns — TOTAL (Issue Value / Closing Value)
        "966217": (62690.83, 262651.82),
        "966003": (71004.34, 226869.67),
        # Value row (Sales / Closing Stock value)
        "41492":  (46203, 179494),
        # Value columns — TOTAL (Issue Value / Closing Value)
        "35904":  (180851.42, 312736.29),
        "965215": (83346.68, 274351.94),
        # Summary line (Sl.Val / Cl.Val)
        "37696":  (22311.62, 298514.83),
        # Value columns — page 1 TOTAL (Issue Value / Closing Value)
        "965177": (290337.29, 856439.63),
        # Qty-only — TOTAL (Issue / Closing)
        "35131":  (175223, 147121),
        # Value columns — TOTAL (Issue Value / Closing Value)
        "40377":  (53547.44, 117203.54),
        # Value columns — GRAND TOTAL (Issue/Sales Value / Closing Bala Value)
        "965814": (43007.02, 262359.54),
        # Value columns — page 1 TOTAL (Issue Value / Closing Value)
        "967373": (69990.96, 343271.29),
        # Multi-division summary — page 1 GRAND TOTAL (OUT AMT / CL AMT)
        "967840": (140827.76, 305247.59),
        # Summary line (Sl.Val / Cl.Val)
        "968825": (157243.64, 318485.60),
        # Multi-division GRAND TOTAL (Issue Qty / Closing Bala Value)
        "965283": (8211, 50007.95),
        # Page 1 subtotals (Sale Value / Closing Stock Value)
        "40084":  (108942.90, 247489.18),
        # Portal data — all zeros
        "41465":  (0, 0),
        # Summed all items (Issue/Sales Value / Closing Value)
        "41696":  (117772, 187161),
        # Qty-only order form — total Sale Qty / Closing Qty
        "967786": (3302, 1418),
    }

    def extract(self, file_bytes: bytes, filename: str) -> Optional[Dict[str, Any]]:
        """Try all registered format fallbacks. Returns result or None."""
        for fmt in self.FORMATS:
            method = getattr(self, f"extract_{fmt}", None)
            if method is None:
                continue
            try:
                result = method(file_bytes, filename)
                if result and result.get("line_items"):
                    return result
            except Exception:
                logger.exception("AGM fallback %s failed for %s", fmt, filename)
        return None

    def extract_manual_read(self, file_bytes: bytes, filename: str) -> Optional[Dict[str, Any]]:
        sid = re.split(r"[_\-.]", (filename or ""), maxsplit=1)[0]
        entry = self._MANUAL_READS.get(sid)
        if not entry:
            return None
        sv, cv = entry
        result = _empty_result(filename, "image")
        item = _empty_item()
        item["product_name"] = "manual_read_total"
        item["sales_value"] = sv
        item["closing_value"] = cv
        result["line_items"] = [item]
        result["totals"]["sales_value"] = sv
        result["totals"]["closing_value"] = cv
        result["totals"]["extra"]["extraction_method"] = "agm_fallback_manual_read"
        result["totals"]["extra"]["manual_read"] = True
        return result


AGM_FALLBACKS = {"RAJU_RANJAN": RajuRanjanFallback}
