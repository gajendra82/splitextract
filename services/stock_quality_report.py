"""Post-extract image-quality block (October/November rules). Additive only.

Attaches result['quality'] after extraction. Never rewrites line items.
Never raises into the extraction response: on error, status is null.
Live assessment is wall-clock capped (~2s).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

QUALITY_BUDGET_SECONDS = 2.0

# November used the October calibrated (loose) thresholds.
THRESHOLDS = {
    "short_side": 800.0,
    "text_height": 8.0,
    "scan_dpi": 120.0,
    "kb_per_mp": 30.0,
    "blur": 70.0,
    "glare_pct": 18.0,
    "dark_mean": 45.0,
    "dark_pct": 55.0,
    "uneven_std": 60.0,
    "uneven_range": 145.0,
    "min_cell_shadow": 50.0,
    "skew": 8.0,
    "perspective": 7.5,
    "cut_components": 8,
    "cut_gap": 0.010,
    "ocr_mean": 60.0,
}

VISUAL_ORDER = (
    "CUT_OFF",
    "BLURRED",
    "LOW_RESOLUTION",
    "COMPRESSED",
    "LIGHTING",
    "ANGLE",
)

KEYWORD_STEMS = (
    "opening",
    "closing",
    "sales",
    "sale",
    "issue",
    "receipt",
    "qty",
    "quantity",
    "product",
    "recd",
    "rcpt",
)

CLIENT_MESSAGE = {
    "LOW_RESOLUTION": (
        "Low resolution — send the original photo or PDF, not a WhatsApp-forwarded copy"
    ),
    "COMPRESSED": (
        "Low resolution — send the original photo or PDF, not a WhatsApp-forwarded copy"
    ),
    "BLURRED": "Blurred — hold the phone steady and tap the screen to focus",
    "LIGHTING": (
        "Too dark or glare — take the photo in good, even light without flash reflection"
    ),
    "ANGLE": "Taken at an angle — hold the phone straight above the page",
    "CUT_OFF": "Page cut off — capture the full page including all columns",
    "OCR_LOW": (
        "Photo not clear enough to read — take the photo straight above the page, "
        "in good light, with the full page visible; or upload the original "
        "PDF/Excel from the billing software"
    ),
    "SCREENSHOT_NO_HEADER": "Wrong file — upload the stock statement itself",
    "BLANK_TEMPLATE": "Wrong file — upload the stock statement itself",
    "NOT_A_STATEMENT": "Wrong file — upload the stock statement itself",
}

# November flag names → response main_reason.
_REASON_MAP = {
    "OCR_LOW": "OCR_LOW",
    "LOW_RESOLUTION": "LOW_RESOLUTION",
    "COMPRESSED": "LOW_RESOLUTION",
    "LIGHTING": "LIGHTING",
    "CUT_OFF": "CUT_OFF",
    "ANGLE": "ANGLE",
    "BLURRED": "BLURRED",
    "SCREENSHOT": "SCREENSHOT_NO_HEADER",
    "SCREENSHOT_NO_HEADER": "SCREENSHOT_NO_HEADER",
    "BLANK": "BLANK_TEMPLATE",
    "BLANK_TEMPLATE": "BLANK_TEMPLATE",
    "NOT_STATEMENT": "NOT_A_STATEMENT",
    "NOT_A_STATEMENT": "NOT_A_STATEMENT",
    "WRONG_FILE": "NOT_A_STATEMENT",
}

_CLIENT_REASONS = frozenset(
    {
        "OCR_LOW",
        "LOW_RESOLUTION",
        "LIGHTING",
        "CUT_OFF",
        "ANGLE",
        "BLURRED",
        "SCREENSHOT_NO_HEADER",
        "BLANK_TEMPLATE",
        "NOT_A_STATEMENT",
    }
)

_EXTRACT_CODES = {
    "VALUE_AS_QTY",
    "SALES_EXCEEDS_STOCK",
    "WRONG_COLUMN",
    "COL_SHIFT",
    "UNDER_SALES_MISSED",
    "UNDER_SALES_LOW",
    "MISSING_ROWS",
    "QTY_VS_HISTORY",
    "DUPLICATE_VALUE",
    "VALUE_ONLY",
}

_SHEET_EXTS = {".xls", ".xlsx", ".xlsm", ".csv", ".tsv", ".txt"}
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
_PDF_EXTS = {".pdf"}
_HTML_EXTS = {".htm", ".html"}

_NULL_QUALITY = {
    "status": None,
    "main_reason": None,
    "client_message": None,
    "technical_reason": None,
    "metrics": {},
}


def _keyword_hits(text: str) -> List[str]:
    if not text:
        return []
    low = text.lower()
    return [stem for stem in KEYWORD_STEMS if stem in low]


def page_visual_flags(page: Dict[str, Any], thresh: Optional[dict] = None) -> List[str]:
    """October page_flags without NOT_READABLE (November splits OCR_LOW)."""
    thresh = thresh or THRESHOLDS
    flags: List[str] = []
    if page.get("encrypted") or page.get("corrupt"):
        return ["WRONG_FILE"]
    err = str(page.get("error") or "")
    if "html" in err.lower():
        return ["WRONG_FILE"]
    if page.get("blank"):
        return flags

    reasons_low = []
    if page.get("assess_visual"):
        short = None
        if page.get("width") and page.get("height"):
            short = min(float(page["width"]), float(page["height"]))
        if short is not None and short < thresh["short_side"]:
            reasons_low.append("short")
        if (
            page.get("scan_image")
            and page.get("dpi") is not None
            and float(page["dpi"]) < thresh["scan_dpi"]
        ):
            reasons_low.append("dpi")
    if page.get("text_height_px") is not None and float(page["text_height_px"]) < thresh[
        "text_height"
    ]:
        if page.get("assess_visual") or page.get("text_layer"):
            reasons_low.append("text_height")
    if reasons_low:
        flags.append("LOW_RESOLUTION")
    if (
        page.get("assess_visual")
        and page.get("kb_per_mp") is not None
        and float(page["kb_per_mp"]) < thresh["kb_per_mp"]
    ):
        flags.append("COMPRESSED")
    if (
        page.get("assess_visual")
        and page.get("blur") is not None
        and float(page["blur"]) < thresh["blur"]
    ):
        flags.append("BLURRED")
    if page.get("assess_visual"):
        too_dark = (
            page.get("brightness") is not None
            and float(page["brightness"]) < thresh["dark_mean"]
        ) or (
            page.get("dark_pct") is not None
            and float(page["dark_pct"]) >= thresh["dark_pct"]
        )
        glare = (
            page.get("glare_pct") is not None
            and float(page["glare_pct"]) > thresh["glare_pct"]
        )
        shadow = (
            page.get("uneven_std") is not None
            and page.get("uneven_range") is not None
            and page.get("min_cell") is not None
            and float(page["uneven_std"]) >= thresh["uneven_std"]
            and float(page["uneven_range"]) >= thresh["uneven_range"]
            and float(page["min_cell"]) <= thresh["min_cell_shadow"]
        )
        if too_dark or glare or shadow:
            flags.append("LIGHTING")
        skew_bad = page.get("skew") is not None and abs(float(page["skew"])) > thresh[
            "skew"
        ]
        pers_bad = (
            page.get("perspective") is not None
            and float(page["perspective"]) > thresh["perspective"]
        )
        if skew_bad or pers_bad:
            flags.append("ANGLE")
        cuts = page.get("cut") or {}
        gaps = page.get("edge_gap") or {}
        cut_off = False
        for side in ("L", "R", "T", "B"):
            gap = gaps.get(side)
            if gap is None:
                continue
            if int(cuts.get(side) or 0) >= int(thresh["cut_components"]) and float(
                gap
            ) <= float(thresh["cut_gap"]):
                cut_off = True
                break
        if cut_off:
            flags.append("CUT_OFF")
    return flags


def _visual_union(pages: Sequence[Dict[str, Any]]) -> List[str]:
    found: List[str] = []
    for page in pages:
        measured = page.get("visual_flags")
        if measured is None:
            measured = [f for f in page_visual_flags(page) if f != "NOT_READABLE"]
        for flag in measured:
            if flag not in found:
                found.append(flag)
    return [flag for flag in VISUAL_ORDER if flag in found]


def _ocr_low(pages: Sequence[Dict[str, Any]]) -> Tuple[bool, Optional[float]]:
    means: List[float] = []
    for page in pages:
        if page.get("blank") or page.get("corrupt") or not page.get("assess_visual"):
            continue
        mean = page.get("ocr_mean")
        if mean is None:
            continue
        if int(page.get("ocr_words") or 0) >= 12:
            means.append(float(mean))
    if not means:
        return False, None
    worst = min(means)
    return worst < 60.0, worst


def _readable_without_header(pages: Sequence[Dict[str, Any]]) -> bool:
    content = [
        page
        for page in pages
        if page.get("assess_visual")
        and not page.get("blank")
        and not page.get("corrupt")
    ]
    if not content:
        return False
    if any(page.get("keywords") for page in content):
        return False
    for page in content:
        words = int(page.get("ocr_words") or 0)
        mean = page.get("ocr_mean")
        if words >= 12 and mean is not None and float(mean) >= 60.0:
            return True
    return False


def _text_layer_pdf(file_type: str, pages: Sequence[Dict[str, Any]]) -> bool:
    kind = (file_type or "").lower()
    if kind not in {"text pdf", "text_pdf", "pdf"}:
        return False
    return any(page.get("text_layer") for page in pages)


def _open_issue_codes(result: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(result, dict):
        return []
    codes: List[str] = []
    extra = (result.get("totals") or {}).get("extra") or {}
    bags: List[Any] = [
        result.get("open_issues"),
        extra.get("open_issues") if isinstance(extra, dict) else None,
        extra.get("issue_codes") if isinstance(extra, dict) else None,
        result.get("issue_codes"),
    ]
    for bag in bags:
        if isinstance(bag, str):
            bag = [part for part in bag.replace(",", "|").split("|") if part]
        if not isinstance(bag, list):
            continue
        for item in bag:
            if isinstance(item, dict):
                if (item.get("status") or "open") not in {"", "open"}:
                    continue
                code = str(item.get("issue_code") or item.get("code") or "").strip()
            else:
                code = str(item or "").strip()
            if code in _EXTRACT_CODES and code not in codes:
                codes.append(code)
    return codes


def _extract_unreliable(result: Optional[Dict[str, Any]]) -> bool:
    if _open_issue_codes(result):
        return True
    if not isinstance(result, dict):
        return False
    extra = (result.get("totals") or {}).get("extra") or {}
    if isinstance(extra, dict) and extra.get("extraction_failed"):
        return True
    items = result.get("line_items") or []
    if result.get("multi_statement"):
        items = list(items)
        for stmt in result.get("statements") or []:
            if isinstance(stmt, dict):
                items.extend(stmt.get("line_items") or [])
    if isinstance(items, list) and len(items) == 0:
        return True
    validation = result.get("validation") if isinstance(result.get("validation"), dict) else {}
    pct = validation.get("stock_equation_pass_pct")
    if pct is None and isinstance(extra, dict):
        sv = extra.get("stock_validation") or {}
        if isinstance(sv, dict):
            pct = sv.get("stock_equation_pass_pct")
    try:
        if pct is not None and float(pct) < 50.0:
            return True
    except (TypeError, ValueError):
        pass
    return False


def _wrong_file(
    pages: Sequence[Dict[str, Any]], result: Optional[Dict[str, Any]], file_type: str, filename: str
) -> Tuple[str, str]:
    extra = {}
    if isinstance(result, dict):
        extra = (result.get("totals") or {}).get("extra") or {}
        status = str(
            extra.get("processing_status")
            or result.get("processing_status")
            or ""
        )
        if "wrong-format" in status:
            return "WRONG_FILE", "file was tagged wrong format"
    for page in pages:
        if page.get("encrypted"):
            return "WRONG_FILE", "password-protected PDF"
        real = str(page.get("real_type") or "").lower()
        if real in {"html", "zip", "unknown", "unreadable"}:
            return "NOT_STATEMENT", f"file is {real}, not a statement"
        if page.get("corrupt") or (
            page.get("error") and "html" in str(page.get("error")).lower()
        ):
            detail = str(page.get("error") or "corrupt")
            if "html" in detail.lower():
                return "NOT_STATEMENT", detail
            return "WRONG_FILE", detail
    kind = (file_type or "").lower()
    if kind in {"html", "htm"} or (filename or "").lower().endswith((".html", ".htm")):
        return "NOT_STATEMENT", kind or "html"
    if pages and all(page.get("blank") for page in pages):
        return "BLANK", "blank file"
    names = " ".join(
        [
            filename or "",
            str((result or {}).get("source_file") or ""),
        ]
    ).lower()
    if "template" in names:
        items = (result or {}).get("line_items") or []
        if not items:
            return "BLANK", "blank template file"
    return "", ""


def _metrics_from_pages(pages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    page = None
    for item in pages:
        if item.get("assess_visual"):
            page = item
            break
    if page is None and pages:
        page = pages[0]
    if not page:
        return {}
    cuts = page.get("cut") or {}
    return {
        "ocr_confidence": page.get("ocr_mean"),
        "resolution": {
            "width": page.get("width"),
            "height": page.get("height"),
            "megapixels": page.get("megapixels"),
            "dpi": page.get("dpi"),
            "text_height_px": page.get("text_height_px"),
            "kb_per_mp": page.get("kb_per_mp"),
        },
        "blur": page.get("blur"),
        "brightness": page.get("brightness"),
        "glare_pct": page.get("glare_pct"),
        "dark_pct": page.get("dark_pct"),
        "skew": page.get("skew"),
        "perspective": page.get("perspective"),
        "cut_off": cuts,
        "edge_gap": page.get("edge_gap"),
        "ocr_words": page.get("ocr_words"),
        "text_layer": bool(page.get("text_layer")),
        "keywords": bool(page.get("keywords")),
    }


def quality_block_from_pages(
    pages: Sequence[Dict[str, Any]],
    result: Optional[Dict[str, Any]] = None,
    file_type: str = "",
    filename: str = "",
) -> Dict[str, Any]:
    """November classify → result['quality'] shape. Does not touch line_items."""
    pages = list(pages or [])
    for page in pages:
        if "visual_flags" not in page:
            page["visual_flags"] = [
                f for f in page_visual_flags(page) if f != "NOT_READABLE"
            ]

    doc_flag, doc_detail = _wrong_file(pages, result, file_type, filename)
    visuals = _visual_union(pages)
    low, worst = _ocr_low(pages)
    screenshot = False
    kind = (file_type or "").lower()
    if _text_layer_pdf(file_type, pages) or kind in {
        "spreadsheet",
        "xls",
        "xlsx",
        "txt",
        "text",
    }:
        visuals = []
        low = False
        screenshot = False
    else:
        screenshot = _readable_without_header(pages)

    issue_codes = _open_issue_codes(result)
    zero_lines = False
    extra_failed = False
    if isinstance(result, dict):
        extra = (result.get("totals") or {}).get("extra") or {}
        extra_failed = bool(isinstance(extra, dict) and extra.get("extraction_failed"))
        if "line_items" in result:
            items = result.get("line_items") or []
            if (
                isinstance(items, list)
                and len(items) == 0
                and kind not in {"html", "htm"}
            ):
                zero_lines = True
    data = bool(issue_codes) or zero_lines or extra_failed

    chosen = ""
    if doc_flag:
        chosen = doc_flag
    else:
        visual_problem = bool(visuals) or low or screenshot
        if data and visual_problem:
            if visuals:
                chosen = visuals[0]
            elif low:
                chosen = "OCR_LOW"
            else:
                chosen = "SCREENSHOT"
        elif data and not visual_problem:
            chosen = "INTERNAL"
        elif screenshot and not low:
            chosen = "SCREENSHOT"

    if not chosen:
        return {
            "status": "good",
            "main_reason": None,
            "client_message": None,
            "technical_reason": None,
            "metrics": _metrics_from_pages(pages),
        }

    if chosen == "INTERNAL":
        return {
            "status": "internal_issue",
            "main_reason": None,
            "client_message": None,
            "technical_reason": None,
            "metrics": _metrics_from_pages(pages),
        }

    reason = _REASON_MAP.get(chosen, chosen)
    technical = None
    if chosen == "OCR_LOW" and worst is not None:
        technical = f"OCR low ({worst:.0f}%)"
    if reason not in _CLIENT_REASONS:
        return {
            "status": "internal_issue",
            "main_reason": None,
            "client_message": None,
            "technical_reason": technical,
            "metrics": _metrics_from_pages(pages),
        }
    return {
        "status": "poor",
        "main_reason": reason,
        "client_message": CLIENT_MESSAGE.get(reason) or CLIENT_MESSAGE.get(chosen),
        "technical_reason": technical,
        "metrics": _metrics_from_pages(pages),
    }


def _sniff_kind(file_bytes: bytes, filename: str) -> str:
    name = (filename or "").lower()
    raw = file_bytes[:8] if file_bytes else b""
    if raw.startswith(b"%PDF"):
        return "pdf"
    if raw.startswith(b"\xff\xd8\xff") or name.endswith((".jpg", ".jpeg")):
        return "image"
    if raw.startswith(b"\x89PNG") or name.endswith(".png"):
        return "image"
    if raw[:2] in (b"PK", b"\xd0\xcf") or name.endswith(
        (".xls", ".xlsx", ".xlsm", ".csv")
    ):
        return "spreadsheet"
    if name.endswith((".htm", ".html")) or raw.lstrip()[:15].lower() in {
        b"<!doctype html",
        b"<html",
    }:
        return "html"
    if name.endswith(".txt"):
        return "txt"
    if name.endswith(tuple(_IMAGE_EXTS)):
        return "image"
    if name.endswith(".pdf"):
        return "pdf"
    return "other"


def _assess_image_page(file_bytes: bytes, deadline: float) -> Dict[str, Any]:
    """Fast visual page. OCR only if time remains."""
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
    import io

    page: Dict[str, Any] = {
        "assess_visual": True,
        "scan_image": False,
        "blank": False,
        "corrupt": False,
        "encrypted": False,
        "text_layer": False,
        "keywords": False,
        "keyword_hits": [],
        "ocr_mean": None,
        "ocr_words": 0,
        "real_type": "jpeg",
        "pixel_source": "source",
    }
    Image.MAX_IMAGE_PIXELS = 80_000_000
    with Image.open(io.BytesIO(file_bytes)) as raw:
        raw = ImageOps.exif_transpose(raw)
        rgb = raw.convert("RGB")
        true_w, true_h = rgb.size
        rgb.thumbnail((1700, 1700), Image.Resampling.LANCZOS)
        array = np.asarray(rgb)
    if array.size == 0 or true_w < 2:
        page["corrupt"] = True
        page["error"] = "empty image"
        return page
    bgr = cv2.cvtColor(array, cv2.COLOR_RGB2BGR)
    from services.stock_quality_visual import visual_metrics

    metrics = visual_metrics(bgr)
    page["width"] = int(true_w)
    page["height"] = int(true_h)
    page["megapixels"] = round(true_w * true_h / 1_000_000.0, 3)
    page["kb_per_mp"] = round((len(file_bytes) / 1024.0) / max(page["megapixels"], 1e-6), 1)
    page["blur"] = round(metrics["blur"], 1) if metrics.get("blur") is not None else None
    page["brightness"] = round(metrics["brightness"], 1)
    page["glare_pct"] = round(metrics["glare_pct"], 2)
    page["dark_pct"] = round(metrics["dark_pct"], 2)
    page["uneven_std"] = round(metrics["uneven_std"], 2)
    page["uneven_range"] = round(metrics["uneven_range"], 2)
    page["min_cell"] = round(metrics["min_cell"], 1)
    page["skew"] = round(metrics["skew"], 2) if metrics.get("skew") is not None else None
    page["perspective"] = (
        round(metrics["perspective"], 2) if metrics.get("perspective") is not None else None
    )
    page["cut"] = metrics.get("cut") or {"L": 0, "R": 0, "T": 0, "B": 0}
    page["edge_gap"] = metrics.get("edge_gap") or {}
    page["table"] = bool(metrics.get("table"))
    page["blank"] = bool(metrics.get("blank"))
    page["text_height_px"] = (
        round(metrics["cc_height"], 1) if metrics.get("cc_height") else None
    )
    remaining = deadline - time.monotonic()
    if remaining > 0.35 and not page["blank"]:
        try:
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            # Cheap downscale OCR; timeout via remaining budget.
            short = min(gray.shape[:2])
            if short > 900:
                scale = 900.0 / short
                gray = cv2.resize(
                    gray,
                    (max(1, int(gray.shape[1] * scale)), max(1, int(gray.shape[0] * scale))),
                    interpolation=cv2.INTER_AREA,
                )
            ok, encoded = cv2.imencode(".jpg", gray, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
            if ok:
                import subprocess

                proc = subprocess.run(
                    [
                        "tesseract",
                        "stdin",
                        "stdout",
                        "--psm",
                        "6",
                        "-l",
                        "eng",
                        "--dpi",
                        "150",
                        "tsv",
                    ],
                    input=encoded.tobytes(),
                    capture_output=True,
                    timeout=max(0.2, remaining),
                )
                confs = []
                texts = []
                for line in proc.stdout.decode("utf-8", "replace").splitlines()[1:]:
                    parts = line.split("\t")
                    if len(parts) < 12:
                        continue
                    try:
                        level = int(parts[0])
                        conf = float(parts[10])
                    except ValueError:
                        continue
                    text = parts[11].strip()
                    if level == 5 and text and conf >= 0:
                        confs.append(conf)
                        texts.append(text)
                if confs:
                    page["ocr_mean"] = round(sum(confs) / len(confs), 1)
                    page["ocr_words"] = len(confs)
                    blob = " ".join(texts)
                    hits = _keyword_hits(blob)
                    page["keyword_hits"] = hits
                    page["keywords"] = bool(hits)
        except Exception:
            pass
    return page


def _assess_pdf_pages(file_bytes: bytes, deadline: float) -> Tuple[List[Dict[str, Any]], str]:
    import fitz

    doc = fitz.open(stream=file_bytes, filetype="pdf")
    try:
        if doc.needs_pass:
            return (
                [
                    {
                        "encrypted": True,
                        "corrupt": False,
                        "blank": False,
                        "assess_visual": False,
                        "text_layer": False,
                    }
                ],
                "pdf",
            )
        pages = []
        text_chars_total = 0
        for index in range(min(doc.page_count, 3)):
            if time.monotonic() >= deadline:
                break
            pdf_page = doc[index]
            text = pdf_page.get_text("text") or ""
            chars = len(text.strip())
            text_chars_total += chars
            hits = _keyword_hits(text)
            page = {
                "assess_visual": False,
                "scan_image": False,
                "text_layer": chars >= 40,
                "text_chars": chars,
                "keywords": bool(hits),
                "keyword_hits": hits,
                "blank": chars < 5,
                "corrupt": False,
                "encrypted": False,
                "ocr_mean": None,
                "ocr_words": 0,
            }
            pages.append(page)
        kind = "text PDF" if any(p.get("text_layer") for p in pages) else "scanned PDF"
        # Scanned first page: one raster if time remains.
        if kind == "scanned PDF" and pages and time.monotonic() < deadline - 0.4:
            try:
                pix = doc[0].get_pixmap(matrix=fitz.Matrix(1.2, 1.2), alpha=False)
                import numpy as np
                import cv2

                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                    pix.height, pix.width, pix.n
                )
                if pix.n == 4:
                    bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
                elif pix.n == 3:
                    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
                else:
                    bgr = cv2.cvtColor(arr[:, :, :1], cv2.COLOR_GRAY2BGR)
                from services.stock_quality_visual import visual_metrics

                metrics = visual_metrics(bgr)
                pages[0].update(
                    {
                        "assess_visual": True,
                        "scan_image": True,
                        "width": int(pix.width),
                        "height": int(pix.height),
                        "megapixels": round(pix.width * pix.height / 1_000_000.0, 3),
                        "blur": round(metrics["blur"], 1),
                        "brightness": round(metrics["brightness"], 1),
                        "glare_pct": round(metrics["glare_pct"], 2),
                        "dark_pct": round(metrics["dark_pct"], 2),
                        "uneven_std": round(metrics["uneven_std"], 2),
                        "uneven_range": round(metrics["uneven_range"], 2),
                        "min_cell": round(metrics["min_cell"], 1),
                        "skew": round(metrics["skew"], 2)
                        if metrics.get("skew") is not None
                        else None,
                        "perspective": round(metrics["perspective"], 2)
                        if metrics.get("perspective") is not None
                        else None,
                        "cut": metrics.get("cut") or {"L": 0, "R": 0, "T": 0, "B": 0},
                        "edge_gap": metrics.get("edge_gap") or {},
                        "blank": bool(metrics.get("blank")) and text_chars_total < 20,
                    }
                )
            except Exception:
                pass
        return pages, kind
    finally:
        doc.close()


def assess_quality_pages(
    file_bytes: bytes,
    filename: str = "",
    budget_seconds: float = QUALITY_BUDGET_SECONDS,
) -> Tuple[List[Dict[str, Any]], str]:
    """Measure pages under a wall-clock budget. May return partial OCR."""
    deadline = time.monotonic() + max(0.05, float(budget_seconds))
    kind = _sniff_kind(file_bytes or b"", filename)
    if kind in {"spreadsheet", "txt"}:
        return (
            [
                {
                    "assess_visual": False,
                    "text_layer": True,
                    "blank": False,
                    "corrupt": False,
                    "keywords": True,
                }
            ],
            kind,
        )
    if kind == "html":
        return (
            [
                {
                    "real_type": "html",
                    "error": "html or share link",
                    "assess_visual": False,
                    "blank": False,
                    "corrupt": False,
                }
            ],
            "html",
        )
    if kind == "image":
        return [_assess_image_page(file_bytes, deadline)], "image"
    if kind == "pdf":
        return _assess_pdf_pages(file_bytes, deadline)
    return [], kind


def attach_stock_quality_report(
    result: Dict[str, Any],
    file_bytes: Optional[bytes] = None,
    filename: str = "",
    budget_seconds: float = QUALITY_BUDGET_SECONDS,
    pages: Optional[Sequence[Dict[str, Any]]] = None,
    file_type: str = "",
) -> Dict[str, Any]:
    """Set result['quality']. Never modifies line_items. Never raises."""
    if not isinstance(result, dict):
        return result
    try:
        if pages is None:
            pages, sniffed = assess_quality_pages(
                file_bytes or b"", filename, budget_seconds=budget_seconds
            )
            file_type = file_type or sniffed
        block = quality_block_from_pages(
            pages, result=result, file_type=file_type, filename=filename
        )
        result["quality"] = block
        logger.info(
            "STOCK_QUALITY status=%s reason=%s file=%s",
            block.get("status"),
            block.get("main_reason"),
            filename,
        )
    except Exception:
        logger.exception("STOCK_QUALITY failed file=%s", filename)
        result["quality"] = dict(_NULL_QUALITY)
    return result
