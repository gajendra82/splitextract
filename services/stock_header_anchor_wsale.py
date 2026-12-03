"""Header-anchored reader for Op / Purc / Sale / WSale / month-Sa / Sa val / Cl qty.

Any stockist. Column choice is the printed header's right edge, not the last
tokens on the row and not a stockist name. Blank cells stay blank (stored as
0 on this grid). Numbers are never invented to force an identity.
"""

from __future__ import annotations

import io
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_MONTHS = (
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
)
_MONTH_KEY = {
    "jan": "january_sale_qty",
    "feb": "february_sale_qty",
    "mar": "march_sale_qty",
    "apr": "april_sale_qty",
    "may": "may_sale_qty",
    "jun": "june_sale_qty",
    "jul": "july_sale_qty",
    "aug": "august_sale_qty",
    "sep": "september_sale_qty",
    "oct": "october_sale_qty",
    "nov": "november_sale_qty",
    "dec": "december_sale_qty",
}
_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")
_GLUE_NUM = re.compile(r"^(\d+)-(\d+)$")
_STRENGTH = re.compile(r"^\d+(?:\.\d+)?%$")
_OCR_JUNK_LEAD = re.compile(r"^[^\d\-]+")
_OCR_JUNK_TAIL = re.compile(r"[^\d.]+$")
_PACK_ONLY = re.compile(
    r"^(?:\d+(?:\.\d+)?(?:ML|MG|GM|GR|G|TAB|TABS|CAP|CAPS|LTR|KG|'S|S)"
    r"|\d+\s*[xX]\s*\d+\s*'?S?"
    r"|\d+\s*\+\s*\d+"
    r"|\d+%|\d+S)$",
    re.I,
)
_STOP_ROW = re.compile(
    r"^(salesmanwise|generated|continued|page\b|product\b|unit\b)",
    re.I,
)


def header_anchored_op_wsale_enabled() -> bool:
    """STOCK_HEADER_ANCHORED_OP_WSALE — right-edge columns for this grid.

    Default ON: the printed header is the column map. Set the env var to
    false to leave the page on the generic vision path.
    """
    raw = os.getenv("STOCK_HEADER_ANCHORED_OP_WSALE", "true")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _norm(token: str) -> str:
    return re.sub(r"[^a-z0-9%]", "", (token or "").lower())


def _page_id_from_name(filename: str) -> str:
    match = re.search(r"(?:#page|page)(\d+)", filename or "", re.I)
    return match.group(1) if match else "1"


def _ocr_words(image_bytes: bytes, filename: str = "") -> List[Dict[str, Any]]:
    from PIL import Image, ImageEnhance, ImageOps

    from services.sales_statement_extractor import _a2z_tesseract
    from services.stock_ocr_policy import stock_ocr_context

    im = Image.open(io.BytesIO(image_bytes))
    if os.getenv("STOCK_IMAGE_EXIF_ORIENT", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        im = ImageOps.exif_transpose(im) or im
    im = im.convert("L")
    im = ImageOps.autocontrast(im)
    im = ImageEnhance.Contrast(im).enhance(1.6)
    if im.width < 1800:
        im = im.resize((im.width * 2, im.height * 2), Image.Resampling.LANCZOS)
    tess = _a2z_tesseract()
    # Named region: same-size pages must not reuse each other's full-page OCR.
    with stock_ocr_context(
        page=_page_id_from_name(filename),
        region="header_anchor_wsale",
    ):
        data = tess.image_to_data(im, config="--psm 6", output_type=tess.Output.DICT)
    words: List[Dict[str, Any]] = []
    n = len(data.get("text") or [])
    for i in range(n):
        text = str(data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if conf < 15:
            continue
        x0 = float(data["left"][i])
        y0 = float(data["top"][i])
        w = float(data["width"][i])
        h = float(data["height"][i])
        if w <= 0 or h <= 0:
            continue
        words.append(
            {
                "text": text,
                "norm": _norm(text),
                "x0": x0,
                "x1": x0 + w,
                "y0": y0,
                "y1": y0 + h,
                "yc": y0 + h / 2.0,
            }
        )
    return words


def _cluster_lines(words: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    if not words:
        return []
    heights = sorted(w["y1"] - w["y0"] for w in words)
    med_h = heights[len(heights) // 2] or 12.0
    tol = max(8.0, med_h * 0.55)
    ordered = sorted(words, key=lambda w: (w["yc"], w["x0"]))
    lines: List[List[Dict[str, Any]]] = []
    line_y: List[float] = []
    for word in ordered:
        if line_y and abs(word["yc"] - line_y[-1]) <= tol:
            lines[-1].append(word)
            line_y[-1] = sum(w["yc"] for w in lines[-1]) / len(lines[-1])
        else:
            lines.append([word])
            line_y.append(word["yc"])
    for line in lines:
        line.sort(key=lambda w: w["x0"])
        # Drop exact duplicate OCR hits.
        seen = set()
        uniq = []
        for w in line:
            key = (round(w["x0"], 0), w["norm"])
            if key in seen:
                continue
            seen.add(key)
            uniq.append(w)
        line[:] = uniq
    return lines


def _line_blob(line: List[Dict[str, Any]]) -> str:
    return " ".join(w["text"] for w in line)


def _find_header(
    lines: List[List[Dict[str, Any]]]
) -> Optional[Tuple[int, Dict[str, float]]]:
    """Return (header line index, field -> right edge) or None."""
    for idx, line in enumerate(lines[:30]):
        blob_n = _norm(_line_blob(line))
        # Two-line headers: "Product" above "Op Purc Sale...".
        words = list(line)
        merged_next = False
        if "op" not in {_w["norm"] for _w in words} and idx + 1 < len(lines):
            words = list(line) + list(lines[idx + 1])
            blob_n = _norm(_line_blob(words))
            merged_next = True
        norms = [w["norm"] for w in words]
        if "op" not in norms or not any(n.startswith("purc") or n == "pur" for n in norms):
            continue
        if "cl" not in blob_n and "clqty" not in blob_n:
            continue
        if "saval" not in blob_n and not (
            "sa" in norms and "val" in norms
        ):
            continue
        glued = any("salewsale" in n or ("sale" in n and "wsale" in n) for n in norms)
        separate_ws = any(n in {"wsale", "ws"} or n.startswith("wsale") for n in norms)
        if not glued and not separate_ws:
            continue
        anchors = _anchors_from_header_words(words)
        if anchors and {
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "sales_value",
            "closing_qty",
        } <= set(anchors):
            return (idx + 1 if merged_next else idx), anchors
    return None


def _anchors_from_header_words(words: List[Dict[str, Any]]) -> Dict[str, float]:
    words = sorted(words, key=lambda w: w["x0"])
    op = next((w for w in words if w["norm"] in {"op", "opening", "opn"}), None)
    purc = next(
        (w for w in words if w["norm"] in {"purc", "pur", "purch"} or w["norm"].startswith("purc")),
        None,
    )
    if not op or not purc or purc["x1"] <= op["x1"]:
        return {}
    pitch = purc["x1"] - op["x1"]
    if pitch < 18 or pitch > 220:
        return {}
    anchors: Dict[str, float] = {
        "opening_qty": op["x1"],
        "receipts_qty": purc["x1"],
    }
    unit = next((w for w in words if w["norm"] in {"unit", "pack", "packing"}), None)
    if unit:
        anchors["packing"] = unit["x1"]
        anchors["packing_x0"] = unit["x0"]

    glue = next(
        (
            w
            for w in words
            if "salewsale" in w["norm"] or ("sale" in w["norm"] and "wsale" in w["norm"])
        ),
        None,
    )
    sale = next((w for w in words if w["norm"] in {"sale", "sales"} and w["x0"] > purc["x0"]), None)
    wsale = next(
        (
            w
            for w in words
            if w["norm"] in {"wsale", "ws"} or w["norm"].startswith("wsale")
        ),
        None,
    )
    if glue is not None:
        anchors["sales_qty"] = purc["x1"] + pitch
        anchors["wholesale_qty"] = purc["x1"] + 2 * pitch
        glue_month = re.search(
            r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$",
            glue["norm"],
        )
    else:
        if sale is None:
            return {}
        anchors["sales_qty"] = sale["x1"]
        if wsale is not None:
            anchors["wholesale_qty"] = wsale["x1"]
        glue_month = None

    # Month Sa columns and Sa val / Cl qty from the tokens to the right of Purc.
    pending_month = glue_month.group(1) if glue_month else None
    i = 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else None
        if w["norm"] in _MONTHS:
            pending_month = w["norm"]
        elif w["norm"] in {"sa", "sal"} and pending_month and (
            nxt is None or nxt["norm"] not in {"val", "value"}
        ):
            anchors[_MONTH_KEY[pending_month]] = w["x1"]
            pending_month = None
        elif w["norm"] in {"sa", "sal"} and nxt is not None and nxt["norm"] in {"val", "value"}:
            anchors["sales_value"] = nxt["x1"]
            pending_month = None
            i += 1
        elif w["norm"] in {"saval", "saleval"}:
            anchors["sales_value"] = w["x1"]
        elif w["norm"] == "cl" and nxt is not None and nxt["norm"] in {"qty", "qnty", "quantity"}:
            anchors["closing_qty"] = nxt["x1"]
            i += 1
        elif w["norm"] in {"clqty", "clq"}:
            anchors["closing_qty"] = w["x1"]
        elif w["norm"] in {"val", "value"} and "sales_value" in anchors and w["x1"] > anchors["sales_value"] + pitch:
            anchors["nm_value"] = w["x1"]
        elif w["norm"] == "ne":
            anchors["near_expiry_qty"] = w["x1"]
        i += 1

    if "closing_qty" not in anchors or "sales_value" not in anchors:
        return {}
    cl_val = anchors["closing_qty"] + pitch
    # Cl val sits one pitch right of Cl qty. NM val / NE are further right.
    blocked = False
    for key, edge in anchors.items():
        if key in {"closing_qty", "packing", "packing_x0"}:
            continue
        if edge > anchors["closing_qty"] and abs(edge - cl_val) < pitch * 0.45:
            blocked = True
            break
    if not blocked:
        anchors["closing_value"] = cl_val
    anchors["_pitch"] = pitch
    anchors["_op_x0"] = op["x0"]
    return anchors


def _nearest_field(right: float, anchors: Dict[str, float]) -> Optional[str]:
    pitch = float(anchors.get("_pitch") or 40.0)
    tol = max(14.0, pitch * 0.38)
    best = None
    best_d = tol + 1
    for key, edge in anchors.items():
        if key.startswith("_") or key in {"packing", "packing_x0"}:
            continue
        dist = abs(right - float(edge))
        if dist < best_d:
            best_d = dist
            best = key
    if best is None or best_d > tol:
        return None
    return best


def _clean_ocr_number_text(text: str) -> str:
    """Strip OCR junk so «171 / 32. / 77. become real numbers."""
    cleaned = (text or "").replace(",", "").strip()
    cleaned = _OCR_JUNK_LEAD.sub("", cleaned)
    cleaned = _OCR_JUNK_TAIL.sub("", cleaned)
    # Trailing dots after an integer (32. / 77.) are OCR noise, not decimals.
    cleaned = re.sub(r"(?<=\d)\.(?!\d).*$", "", cleaned)
    cleaned = cleaned.strip(".")
    return cleaned.strip()


def _numbers_in_token(word: Dict[str, Any], pitch: float) -> List[Tuple[float, float, bool]]:
    """Return (value, right_edge, glued) pairs printed inside one OCR token."""
    text = _clean_ocr_number_text(word["text"])
    if _NUM.match(text):
        return [(float(text), word["x1"], False)]
    glued = _GLUE_NUM.match(text)
    width = word["x1"] - word["x0"]
    if glued and width >= pitch * 0.45:
        left = float(glued.group(1))
        right = float(glued.group(2))
        mid = word["x0"] + width / 2.0
        return [(left, mid, True), (right, word["x1"], True)]
    m = re.search(r"(\d+(?:\.\d+)?)$", text)
    if m and re.match(r"(?i)totals?:", word["text"] or ""):
        return [(float(m.group(1)), word["x1"], False)]
    return []


def _peel_glued_closing_qty(
    closing: float,
    *,
    opening: float,
    receipts: float,
    sales: float,
    wholesale: float,
) -> Optional[float]:
    """When Cl qty OCR merged a leading digit, keep the suffix that balances.

    Digits come from the same OCR token (e.g. 1123 for printed 123). Does not
    invent a closing from identity alone — only peels a prefix of the read text.
    """
    if closing != int(closing):
        return None
    digits = str(int(closing))
    if len(digits) < 2:
        return None

    def _err(cand: float) -> float:
        sale_only = abs((opening + receipts - sales) - cand)
        if wholesale:
            with_ws = abs((opening + receipts - sales - wholesale) - cand)
            return min(sale_only, with_ws)
        return sale_only

    best = closing
    best_err = _err(closing)
    for start in range(1, len(digits)):
        cand = float(digits[start:])
        err = _err(cand)
        if err + 1e-9 < best_err:
            best_err = err
            best = cand
    if best != closing and best_err <= 1.05:
        return best
    return None


def _parse_body(
    lines: List[List[Dict[str, Any]]],
    header_idx: int,
    anchors: Dict[str, float],
) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[float]]]:
    from services.sales_statement_extractor import empty_line_item

    pitch = float(anchors.get("_pitch") or 40.0)
    op_x0 = float(anchors.get("_op_x0") or 0.0)
    pack_x0 = anchors.get("packing_x0")
    items: List[Dict[str, Any]] = []
    footer: Dict[str, Optional[float]] = {"sales_value": None, "closing_value": None}
    stopped = False
    for line in lines[header_idx + 1 :]:
        if stopped:
            break
        blob = _line_blob(line)
        if re.search(r"salesmanwise|generated\s+at", blob, re.I):
            break
        if re.match(r"(?i)\s*totals?\b", blob):
            for word in line:
                for value, right, _glued in _numbers_in_token(word, pitch):
                    field = _nearest_field(right, anchors)
                    if field in {"sales_value", "closing_value"} and value > 0:
                        footer[field] = value
            continue
        if _STOP_ROW.match(blob.strip()):
            continue
        name_parts: List[str] = []
        pack_parts: List[str] = []
        strength = None
        cells: Dict[str, float] = {}
        cell_dist: Dict[str, float] = {}
        glued_fields: set = set()
        for word in line:
            nums = _numbers_in_token(word, pitch)
            if nums and word["x1"] >= op_x0 - pitch * 0.25:
                for value, right, glued in nums:
                    field = _nearest_field(right, anchors)
                    if not field:
                        continue
                    dist = abs(right - float(anchors.get(field, right)))
                    prev = cell_dist.get(field)
                    if prev is None or dist < prev:
                        cells[field] = value
                        cell_dist[field] = dist
                        if glued:
                            glued_fields.add(field)
                        else:
                            glued_fields.discard(field)
                continue
            if _STRENGTH.match(word["text"].strip()):
                strength = word["text"].strip()
                continue
            if re.fullmatch(r"[=|~—\-]+", word["text"].strip()):
                continue
            center = (word["x0"] + word["x1"]) / 2.0
            if pack_x0 is not None and center >= float(pack_x0) - 4 and word["x1"] < op_x0 - 2:
                pack_parts.append(word["text"])
            elif word["x1"] < op_x0 - 2:
                name_parts.append(word["text"])
        name = re.sub(r"\s+", " ", " ".join(name_parts)).strip(" -|—")
        name = re.sub(r"[\s—\-]+$", "", name).strip()
        if not name or not re.search(r"[A-Za-z]{2,}", name):
            continue
        if _PACK_ONLY.match(name.replace(" ", "")) or _STOP_ROW.match(name):
            continue
        if re.match(r"(?i)^(total|grand\s*total|page)\b", name):
            continue
        packing = re.sub(r"\s+", "", " ".join(pack_parts)) or None
        if packing:
            packing = re.sub(r"^[\s—\-.=]+", "", packing) or None
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = packing
        qty_fields = (
            "opening_qty",
            "receipts_qty",
            "sales_qty",
            "closing_qty",
        )
        source: Dict[str, str] = {}
        for field in qty_fields:
            if field in cells:
                item[field] = cells[field]
                source[field] = "printed"
            else:
                item[field] = 0.0
                source[field] = "blank"
        for field in ("sales_value", "closing_value"):
            if field in cells:
                item[field] = cells[field]
                source[field] = "printed"
            else:
                item[field] = 0.0
                source[field] = "blank"
        extra = item["extra"]
        if "wholesale_qty" in cells:
            extra["wholesale_qty"] = cells["wholesale_qty"]
            source["wholesale_qty"] = "printed"
        for key in _MONTH_KEY.values():
            if key in cells:
                extra[key] = cells[key]
                source[key] = "printed"
        if "nm_value" in cells:
            extra["nm_value"] = cells["nm_value"]
        if "near_expiry_qty" in cells:
            extra["near_expiry_qty"] = cells["near_expiry_qty"]
        if strength:
            extra["strength"] = strength
        # Glued Cl qty|Cl val OCR (1123-21711 for printed 123|21711).
        if "closing_qty" in glued_fields and "closing_qty" in cells:
            raw_closing = float(cells["closing_qty"])
            peeled = _peel_glued_closing_qty(
                raw_closing,
                opening=float(item.get("opening_qty") or 0),
                receipts=float(item.get("receipts_qty") or 0),
                sales=float(item.get("sales_qty") or 0),
                wholesale=float(extra.get("wholesale_qty") or 0),
            )
            if peeled is not None:
                item["closing_qty"] = peeled
                cells["closing_qty"] = peeled
                extra["closing_qty_ocr_peel"] = True
                logger.info(
                    "HEADER_ANCHORED_OP_WSALE closing_peel product=%s from=%s to=%s",
                    name[:40],
                    raw_closing,
                    peeled,
                )
        extra["field_source"] = source
        extra["layout"] = "medivision_op_wsale"
        items.append(item)
    return items, footer


def _header_meta(lines: List[List[Dict[str, Any]]], header_idx: int) -> Dict[str, Optional[str]]:
    from services.sales_statement_extractor import _clean_name, _normalize_date

    pre = lines[:header_idx]
    texts = [_line_blob(line).strip() for line in pre]
    blob = "\n".join(texts)
    company = None
    m_co = re.search(
        r"Company\s*:?\s*([A-Za-z][A-Za-z0-9 .&'()/,-]{2,})",
        blob,
        re.I,
    )
    if m_co:
        company = re.split(r"\s{0,2}[:|]|\s+\d{1,2}[-/]", m_co.group(1), maxsplit=1)[0]
        company = _clean_name(company)
    period_from = period_to = None
    m_per = re.search(
        r"(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\s+to\s+(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
        blob,
        re.I,
    )
    if m_per:
        period_from = _normalize_date(m_per.group(1))
        period_to = _normalize_date(m_per.group(2))
    stockist = None
    address_lines: List[str] = []
    seen_stockist = False
    for text in texts:
        cleaned = re.sub(r"Page\s*No\.?\s*\d+", "", text, flags=re.I).strip(" :-")
        if re.search(r"stock\s+and\s+sales|^company\b", cleaned, re.I):
            if seen_stockist:
                break
            continue
        if not cleaned or not re.search(r"[A-Za-z]{3,}", cleaned):
            continue
        if not seen_stockist:
            stockist = _clean_name(cleaned)
            seen_stockist = True
            continue
        if seen_stockist:
            if re.search(
                r"^(?:PH|Phone|Mobile|Email|FSSAI|GST)\b|@",
                cleaned,
                re.I,
            ):
                continue
            # Keep street / city lines only — drop phone/email concatenations.
            address_lines.append(
                re.split(r"\b(?:PH|Phone|Mobile|Email|FSSAI)\s*:", cleaned, maxsplit=1, flags=re.I)[
                    0
                ].strip(" ,;-")
            )
    address_parts = [p for p in address_lines if p]
    address = _clean_name(address_parts[0]) if address_parts else None
    return {
        "stockist_name": stockist,
        "stockist_address": address or None,
        "company_name": company,
        "period_from": period_from,
        "period_to": period_to,
    }


def _identity_ok(item: Dict[str, Any]) -> bool:
    op = float(item.get("opening_qty") or 0)
    pur = float(item.get("receipts_qty") or 0)
    sale = float(item.get("sales_qty") or 0)
    cl = float(item.get("closing_qty") or 0)
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    ws = float(extra.get("wholesale_qty") or 0)
    if op == 0 and pur == 0 and sale == 0 and cl == 0 and ws == 0:
        return True
    if abs((op + pur - sale) - cl) <= 1.05:
        return True
    if ws and abs((op + pur - sale - ws) - cl) <= 1.05:
        return True
    return False


def parse_header_anchored_op_wsale_image(
    file_bytes: bytes,
    filename: str,
    ext: str,
) -> Optional[Dict[str, Any]]:
    """Parse one page when the printed header is this Op/WSale grid.

    Returns None when the header is a different layout or the read is too
    weak to trust. Callers then keep their existing path.
    """
    if not header_anchored_op_wsale_enabled():
        return None
    try:
        words = _ocr_words(file_bytes, filename)
    except Exception as exc:
        logger.info(
            "HEADER_ANCHORED_OP_WSALE status=ocr_failed file=%s err=%s",
            filename,
            type(exc).__name__,
        )
        return None
    lines = _cluster_lines(words)
    found = _find_header(lines)
    if not found:
        logger.info(
            "HEADER_ANCHORED_OP_WSALE status=header_miss file=%s lines=%s",
            filename,
            len(lines),
        )
        return None
    header_idx, anchors = found
    items, footer = _parse_body(lines, header_idx, anchors)
    active = [
        it
        for it in items
        if any(
            float(it.get(k) or 0) > 0
            for k in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
        )
        or float((it.get("extra") or {}).get("wholesale_qty") or 0) > 0
    ]
    ok = sum(1 for it in active if _identity_ok(it))
    ratio = (ok / len(active)) if active else 0.0
    if len(active) < 5 or ratio < 0.55:
        logger.info(
            "HEADER_ANCHORED_OP_WSALE status=reject file=%s rows=%s active=%s "
            "identity_ok=%s ratio=%.2f",
            filename,
            len(items),
            len(active),
            ok,
            ratio,
        )
        return None
    from services.sales_statement_extractor import empty_result

    result = empty_result(filename, (ext or ".png").lstrip("."))
    meta = _header_meta(lines, header_idx)
    result.update({k: v for k, v in meta.items() if v})
    result["report_title"] = result.get("report_title") or "Stock and Sales"
    result["line_items"] = items
    totals = result["totals"]
    extra = totals["extra"]
    extra["extraction_method"] = "header_anchored_op_wsale_tesseract"
    extra["layout"] = "medivision_op_wsale"
    extra["header_anchored_op_wsale"] = True
    extra["header_anchored_rows"] = len(items)
    extra["header_anchored_identity_ratio"] = round(ratio, 3)
    extra["vision_table_final"] = True
    extra["skip_post_pipeline_gemini"] = True
    extra["gemini_calls"] = 0
    if footer.get("sales_value") is not None or footer.get("closing_value") is not None:
        extra["header_anchored_footer"] = {
            "sales_value": footer.get("sales_value"),
            "closing_value": footer.get("closing_value"),
        }
        extra["total_row_source"] = "header_anchored_op_wsale_footer"
        if footer.get("sales_value") is not None:
            totals["sales_value"] = footer["sales_value"]
        if footer.get("closing_value") is not None:
            totals["closing_value"] = footer["closing_value"]
    logger.info(
        "HEADER_ANCHORED_OP_WSALE status=ok file=%s rows=%s active=%s "
        "identity_ok=%s ratio=%.2f sales_value=%s closing_value=%s",
        filename,
        len(items),
        len(active),
        ok,
        ratio,
        footer.get("sales_value"),
        footer.get("closing_value"),
    )
    return result
