"""Qty-only OPENING / RECEIPT / ISSUE / CLOSING reader.

Any stockist. Numbers are kept only under those four printed headers.
There is no value column, so sales_value and closing_value stay missing.
A dash or blank cell is not invented as a number.
"""

from __future__ import annotations

import io
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_HEADER = {
    "OPENING": "opening_qty",
    "RECEIPT": "receipts_qty",
    "ISSUE": "sales_qty",
    "CLOSING": "closing_qty",
}
_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")
_DASH = {"-", "—", "–", "=", "_"}
_DATE = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\b")
_BANNER = re.compile(
    r"(?i)\b(?:HIMALAYA|STOCK|SALES|ANALYSIS|ITEM|OPENING|TOTAL|PAGE)\b"
)


def oric_column_reader_enabled() -> bool:
    """STOCK_ORIC_COLUMN_READER — header x-position qtys. Default ON."""
    raw = os.getenv("STOCK_ORIC_COLUMN_READER", "true")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _iso(day: str, month: str, year: str) -> Optional[str]:
    try:
        d, m, y = int(day), int(month), int(year)
    except ValueError:
        return None
    if y < 100:
        y += 2000
    if not (1 <= d <= 31 and 1 <= m <= 12 and 1990 <= y <= 2100):
        return None
    return f"{y:04d}-{m:02d}-{d:02d}"


def _load(file_bytes: bytes):
    from PIL import Image, ImageOps

    image = Image.open(io.BytesIO(file_bytes))
    if os.getenv("STOCK_IMAGE_EXIF_ORIENT", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        image = ImageOps.exif_transpose(image) or image
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    return image


def _ocr_words(image, filename: str) -> List[Dict[str, Any]]:
    from services.sales_statement_extractor import _a2z_tesseract
    from services.stock_ocr_policy import stock_ocr_context

    tess = _a2z_tesseract()
    with stock_ocr_context(page="1", region="oric_columns", scope="page"):
        data = tess.image_to_data(image, config="--psm 6", output_type=tess.Output.DICT)
    words: List[Dict[str, Any]] = []
    n = len(data.get("text") or [])
    for i in range(n):
        text = str(data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if conf < 35:
            continue
        left = float(data["left"][i])
        top = float(data["top"][i])
        width = float(data["width"][i])
        height = float(data["height"][i])
        if width <= 0 or height <= 0:
            continue
        words.append(
            {
                "text": text,
                "conf": conf,
                "x0": left,
                "x1": left + width,
                "cx": left + width / 2.0,
                "yc": top + height / 2.0,
                "h": height,
            }
        )
    return words


def _headers(words: List[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    found: Dict[str, Dict[str, Any]] = {}
    for word in words:
        key = re.sub(r"[^A-Z]", "", word["text"].upper())
        if key in _HEADER and key not in found and word["conf"] >= 55:
            found[key] = word
    if set(found) != set(_HEADER):
        return None
    ys = [found[k]["yc"] for k in found]
    if max(ys) - min(ys) > 90:
        return None
    header_y = sum(ys) / len(ys)
    for word in words:
        if abs(word["yc"] - header_y) > 45:
            continue
        token = re.sub(r"[^A-Z]", "", word["text"].upper())
        if token in {"VALUE", "VAL", "WSALE", "DUMP", "RATE"} or token.startswith("MEXP"):
            return None
    packed = {field: found[label]["cx"] for label, field in _HEADER.items()}
    packed["_y"] = header_y
    packed["_open_x0"] = found["OPENING"]["x0"]
    packed["_open_cx"] = found["OPENING"]["cx"]
    packed["_close_cx"] = found["CLOSING"]["cx"]
    packed["_open_y"] = found["OPENING"]["yc"]
    packed["_close_y"] = found["CLOSING"]["yc"]
    return packed


def _qty_kind(text: str) -> Optional[str]:
    raw = text.strip()
    if raw in _DASH:
        return "dash"
    compact = raw.replace(",", "")
    if _NUM.fullmatch(compact):
        return compact
    return None


def _to_f(kind: Optional[str]) -> Optional[float]:
    if kind is None or kind == "dash":
        return None
    try:
        return float(kind)
    except ValueError:
        return None


def _balances(opening: Optional[float], receipt: Optional[float], issue: Optional[float], closing: Optional[float]) -> bool:
    if opening is None or closing is None:
        return False
    r = 0.0 if receipt is None else receipt
    s = 0.0 if issue is None else issue
    return abs((opening + r - s) - closing) <= 0.51


def _nearest_field(cx: float, centers: Dict[str, float]) -> Optional[str]:
    cols = {k: v for k, v in centers.items() if not str(k).startswith("_")}
    ordered = sorted(cols.values())
    if len(ordered) < 2:
        return None
    min_gap = min(b - a for a, b in zip(ordered, ordered[1:]))
    limit = max(55.0, min_gap * 0.5)
    best = min(cols, key=lambda field: abs(cols[field] - cx))
    if abs(cols[best] - cx) > limit:
        return None
    return best


def _cluster_names(words: List[Dict[str, Any]], tol: float) -> List[List[Dict[str, Any]]]:
    words = sorted(words, key=lambda w: (w["yc"], w["cx"]))
    lines: List[List[Dict[str, Any]]] = []
    line_y: List[float] = []
    for word in words:
        if line_y and abs(word["yc"] - line_y[-1]) <= tol:
            lines[-1].append(word)
            line_y[-1] = sum(w["yc"] for w in lines[-1]) / len(lines[-1])
        else:
            lines.append([word])
            line_y.append(word["yc"])
    for line in lines:
        line.sort(key=lambda w: w["cx"])
    return lines


def parse_oric_qty_columns(file_bytes: bytes, filename: str) -> Optional[Dict[str, Any]]:
    """Read one qty-only OPENING/RECEIPT/ISSUE/CLOSING page from word positions."""
    if not oric_column_reader_enabled() or not file_bytes:
        return None
    try:
        image = _load(file_bytes)
        words = _ocr_words(image, filename)
    except Exception as exc:
        logger.info(
            "ORIC_COLUMNS file=%s status=ocr_failed error=%s",
            filename,
            type(exc).__name__,
        )
        return None
    centers = _headers(words)
    if not centers:
        logger.info("ORIC_COLUMNS file=%s status=skip reason=headers_not_found", filename)
        return None

    header_y = float(centers["_y"])
    open_x0 = float(centers["_open_x0"])
    open_cx = float(centers["_open_cx"])
    close_cx = float(centers["_close_cx"])
    span = close_cx - open_cx
    slope = 0.0
    if abs(span) > 1:
        slope = (float(centers["_close_y"]) - float(centers["_open_y"])) / span

    heights = sorted(w["h"] for w in words) or [24.0]
    med_h = heights[len(heights) // 2]
    name_tol = max(14.0, med_h * 0.55)
    dy_limit = max(30.0, med_h * 1.25)

    # Qty tokens under the four headers.
    qty_words: List[Dict[str, Any]] = []
    for word in words:
        if word["yc"] <= header_y + med_h * 0.3:
            continue
        if word["cx"] < open_x0 - 8:
            continue
        kind = _qty_kind(word["text"])
        if kind is None:
            continue
        field = _nearest_field(word["cx"], centers)
        if field is None:
            continue
        qty_words.append({**word, "field": field, "kind": kind})

    # Product-name lines left of OPENING.
    name_words = [
        w
        for w in words
        if w["yc"] > header_y + med_h * 0.35
        and w["cx"] < open_x0 - 10
        and re.search(r"[A-Za-z]{2}", w["text"])
    ]
    name_lines = _cluster_names(name_words, name_tol)

    candidates: List[Dict[str, Any]] = []
    for line in name_lines:
        label = re.sub(r"\s+", " ", " ".join(w["text"] for w in line)).strip(" |-")
        letters = re.sub(r"[^A-Za-z]", "", label)
        if len(letters) < 3:
            continue
        yc = sum(w["yc"] for w in line) / len(line)
        name_x = sum(w["cx"] for w in line) / len(line)
        is_total = bool(re.match(r"TOTAL\b", label, re.I))
        if _BANNER.search(label) and not is_total and " " not in label:
            continue
        if re.search(r"(?i)\b(?:STOCK|SALES|ANALYSIS|ITEM|OPENING)\b", label) and not is_total:
            continue

        cells: Dict[str, str] = {}
        confs: Dict[str, float] = {}
        for qw in qty_words:
            expected = yc + slope * (qw["cx"] - name_x)
            if abs(qw["yc"] - expected) > dy_limit:
                continue
            field = qw["field"]
            if field not in cells or qw["conf"] >= confs.get(field, -1):
                cells[field] = qw["kind"]
                confs[field] = qw["conf"]

        opening = _to_f(cells.get("opening_qty"))
        receipt = _to_f(cells.get("receipts_qty"))
        issue = _to_f(cells.get("sales_qty"))
        closing = _to_f(cells.get("closing_qty"))
        has_any = any(v is not None for v in (opening, receipt, issue, closing)) or any(
            cells.get(f) == "dash"
            for f in ("opening_qty", "receipts_qty", "sales_qty", "closing_qty")
        )
        if is_total:
            candidates.append(
                {
                    "label": label,
                    "yc": yc,
                    "total": True,
                    "opening": opening,
                    "receipt": receipt,
                    "issue": issue,
                    "closing": closing,
                    "cells": cells,
                    "score": 100,
                }
            )
            continue
        if not has_any:
            # Division banner such as HIMALAYA (OTX)...
            if re.search(r"(?i)himalaya|\(.*\)", label):
                continue
            continue
        score = 0
        if _balances(opening, receipt, issue, closing):
            score += 50
        if opening is not None:
            score += 10
        if closing is not None:
            score += 10
        if " " in label:
            score += 8
        if issue is not None or receipt is not None:
            score += 5
        candidates.append(
            {
                "label": label,
                "yc": yc,
                "total": False,
                "opening": opening,
                "receipt": receipt,
                "issue": issue,
                "closing": closing,
                "cells": cells,
                "score": score,
            }
        )

    # Prefer balanced rows; drop weak fragments that share numbers with a neighbour.
    candidates.sort(key=lambda row: row["yc"])
    items: List[Dict[str, Any]] = []
    totals_qty = {
        "opening_qty": None,
        "receipts_qty": None,
        "sales_qty": None,
        "closing_qty": None,
    }
    company = None
    used_y: List[float] = []
    for row in candidates:
        if row["total"]:
            if row["opening"] is not None:
                totals_qty["opening_qty"] = row["opening"]
            if row["receipt"] is not None:
                totals_qty["receipts_qty"] = row["receipt"]
            if row["issue"] is not None:
                totals_qty["sales_qty"] = row["issue"]
            if row["closing"] is not None:
                totals_qty["closing_qty"] = row["closing"]
            continue
        if row["score"] < 15:
            continue
        if used_y and min(abs(row["yc"] - y) for y in used_y) < med_h * 0.55:
            # Keep the higher-scoring of two near-duplicate bands.
            if items and abs(items[-1]["_yc"] - row["yc"]) < med_h * 0.55:
                if row["score"] > int(items[-1].get("_score") or 0):
                    items[-1] = _make_item(row)
                    items[-1]["_yc"] = row["yc"]
                    items[-1]["_score"] = row["score"]
                    used_y[-1] = row["yc"]
            continue
        if re.search(r"(?i)^himalaya\b", row["label"]) and row["score"] < 30:
            company = row["label"]
            continue
        item = _make_item(row)
        item["_yc"] = row["yc"]
        item["_score"] = row["score"]
        items.append(item)
        used_y.append(row["yc"])

    for item in items:
        item.pop("_yc", None)
        item.pop("_score", None)

    # Footer TOTAL digits often sit alone when OCR missed the TOTAL label.
    if totals_qty["opening_qty"] is None:
        for qw in qty_words:
            if qw["field"] != "opening_qty":
                continue
            val = _to_f(qw["kind"])
            if val is not None and abs(val) >= 1000:
                # Pair sibling totals on same band.
                band = [
                    x
                    for x in qty_words
                    if abs(x["yc"] - qw["yc"]) <= dy_limit
                ]
                mapped = {x["field"]: _to_f(x["kind"]) for x in band}
                if mapped.get("closing_qty") is not None:
                    totals_qty["opening_qty"] = mapped.get("opening_qty")
                    totals_qty["receipts_qty"] = mapped.get("receipts_qty")
                    totals_qty["sales_qty"] = mapped.get("sales_qty")
                    totals_qty["closing_qty"] = mapped.get("closing_qty")
                    break

    balanced_items = [
        it
        for it in items
        if _balances(
            it.get("opening_qty"),
            it.get("receipts_qty"),
            it.get("sales_qty"),
            it.get("closing_qty"),
        )
    ]
    balanced = len(balanced_items)
    # Skewed phone photos leave many fragments. Prefer the rows that still
    # balance under the printed headers over handing back nothing.
    if balanced >= 8 and balanced < max(3, int(len(items) * 0.35)):
        logger.info(
            "ORIC_COLUMNS file=%s status=keep_balanced rows=%s balanced=%s",
            filename,
            len(items),
            balanced,
        )
        items = balanced_items
        balanced = len(items)
    elif len(items) < 5 or balanced < max(3, int(len(items) * 0.35)):
        logger.info(
            "ORIC_COLUMNS file=%s status=skip reason=rows_not_stable rows=%s balanced=%s",
            filename,
            len(items),
            balanced,
        )
        return None

    from services.sales_statement_extractor import empty_result

    result = empty_result(filename, "jpg")
    result["line_items"] = items
    stockist, address, period = _letterhead(words, header_y)
    if stockist:
        result["stockist_name"] = stockist
    if address:
        result["stockist_address"] = address
    if period[0]:
        result["period_from"] = period[0]
    if period[1]:
        result["period_to"] = period[1]
    title_bits = [
        w["text"]
        for w in words
        if w["yc"] < header_y
        and re.search(r"(?i)stock|sales|analysis", w["text"])
    ]
    if title_bits:
        result["report_title"] = " ".join(title_bits)
    if company:
        result["company_name"] = company
    elif not result.get("company_name"):
        for line in name_lines[:5]:
            text = re.sub(r"\s+", " ", " ".join(w["text"] for w in line)).strip()
            if re.search(r"(?i)himalaya", text):
                result["company_name"] = text
                break
    totals = result.setdefault("totals", {})
    for key, value in totals_qty.items():
        if value is not None:
            totals[key] = value
    totals["sales_value"] = None
    totals["closing_value"] = None
    extra = totals.setdefault("extra", {})
    extra["extraction_method"] = "ssa_oric_column_ocr"
    extra["layout"] = "opening_receipt_issue_closing_qty"
    extra["qty_only"] = True
    extra["no_sales_value"] = True
    extra["oric_balanced_rows"] = balanced
    extra["stock_image_vision_decided"] = True
    extra["final_selected_extraction"] = "structured"
    logger.info(
        "ORIC_COLUMNS file=%s status=ok rows=%s balanced=%s stockist=%r",
        filename,
        len(items),
        balanced,
        result.get("stockist_name"),
    )
    return result


def _make_item(row: Dict[str, Any]) -> Dict[str, Any]:
    from services.sales_statement_extractor import empty_line_item

    item = empty_line_item()
    item["product_name"] = row["label"]
    fs = item.setdefault("extra", {}).setdefault("field_source", {})
    mapping = {
        "opening_qty": row["opening"],
        "receipts_qty": row["receipt"],
        "sales_qty": row["issue"],
        "closing_qty": row["closing"],
    }
    cells = row.get("cells") or {}
    for field, value in mapping.items():
        if value is None:
            # Printed dash stays missing, not invented 0.
            if cells.get(field) == "dash":
                item[field] = None
                fs[field] = "missing"
            else:
                item[field] = None
                fs[field] = "missing"
        else:
            item[field] = float(value)
            fs[field] = "printed"
    item["sales_value"] = None
    item["closing_value"] = None
    item["opening_value"] = None
    item["receipts_value"] = None
    fs["sales_value"] = "missing"
    fs["closing_value"] = "missing"
    return item


def _letterhead(
    words: List[Dict[str, Any]], header_y: float
) -> Tuple[Optional[str], Optional[str], Tuple[Optional[str], Optional[str]]]:
    lines = _cluster_names(
        [
            w
            for w in words
            if w["yc"] < header_y - 8
            and (
                re.search(r"[A-Za-z]{3}", w["text"])
                or _DATE.search(w["text"])
            )
        ],
        18.0,
    )
    stockist = None
    address_parts: List[str] = []
    dates: List[str] = []
    for line in lines:
        text = " ".join(w["text"] for w in line if w["conf"] >= 50)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        for match in _DATE.finditer(text):
            iso = _iso(match.group(1), match.group(2), match.group(3))
            if iso:
                dates.append(iso)
        if re.search(r"(?i)stock|sales|analysis|item|opening|receipt", text):
            continue
        if stockist is None and re.search(
            r"(?i)\b(store|distributors?|agency|pharma)\b", text
        ):
            stockist = text
            continue
        if stockist is None and len(re.sub(r"[^A-Za-z]", "", text)) >= 8:
            stockist = text
            continue
        if re.search(r"[A-Za-z]{4}", text):
            address_parts.append(text)
    period = (dates[0], dates[1]) if len(dates) >= 2 else (
        (dates[0], None) if dates else (None, None)
    )
    address = " ".join(address_parts) if address_parts else None
    return stockist, address, period
