"""
Pre-upload document quality validation gate.

Checks image/PDF quality BEFORE the OCR pipeline runs.
Rejects documents that are too low-quality for reliable extraction,
saving Gemini API credits and preventing garbage results.
"""

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

logger = logging.getLogger(__name__)

try:
    import fitz as _fitz
except Exception:
    _fitz = None

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class QualityGateConfig:
    enabled: bool = True
    min_dpi: int = 300
    target_dpi: int = 300
    min_sharpness: float = 50.0
    min_contrast_stddev: float = 30.0
    min_brightness: int = 50
    max_brightness: int = 230
    min_file_size_bytes: int = 10_240        # 10 KB
    max_file_size_bytes: int = 52_428_800    # 50 MB
    blank_white_threshold: float = 0.95
    # Minimum pixel dimensions (roughly A4 at 150 DPI)
    # A4 at 300 DPI = 2480x3508px
    min_width_px: int = 2400
    min_height_px: int = 3400
    # Mobile photos below the warn size still pass, with a warning. Below the
    # reject size the photo is too small to read and is refused.
    reject_width_px: int = 640
    reject_height_px: int = 800
    # Phone photo rules, for image files only:
    #  - resolution is measured in pixels; the DPI tag is ignored, because phones
    #    write a constant there (usually 72)
    #  - contrast/brightness outside the limits above is a warning, and rejects only
    #    beyond the reject_* limits below
    #  - a sharpness failure rejects
    #  - sharpness is measured on text strokes after screen-pixel noise is removed,
    #    because a photo of a monitor can score high on the raw Laplacian while the
    #    letters themselves are blurred
    photo_rules: bool = False
    min_text_sharpness: float = 39.0
    reject_contrast_below: float = 8.0
    reject_brightness_below: float = 15.0
    reject_brightness_above: float = 254.0
    # Standard /split-and-extract keeps the original first-5-page check.
    # Mobile /validate-document raises this and refuses a PDF that still has
    # unchecked pages, instead of passing those pages silently.
    max_pdf_pages: int = 5
    reject_unchecked_pdf_pages: bool = False


DEFAULT_GATE_CONFIG = QualityGateConfig()

STANDARD_POLICY = "standard"
MOBILE_POLICY = "mobile"
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp"})


def gate_config_for_policy(policy: str, settings, file_extension: str) -> QualityGateConfig:
    """Thresholds for a /validate-document policy.

    `settings` is services.config.EXTRACTION_CONFIG. "standard" is the original
    behaviour. "mobile" differs for image files only, with its own settings, so it
    can be tuned without touching PDFs or /split-and-extract.
    Raises ValueError for unknown policies.
    """
    if policy not in (STANDARD_POLICY, MOBILE_POLICY):
        raise ValueError(f"Unknown quality policy: {policy}")
    if policy == STANDARD_POLICY or file_extension.lower() not in IMAGE_EXTENSIONS:
        cfg = QualityGateConfig(
            enabled=True,
            min_dpi=settings.quality_gate_min_dpi,
            min_sharpness=settings.quality_gate_min_sharpness,
            min_contrast_stddev=settings.quality_gate_min_contrast,
        )
        if policy == MOBILE_POLICY and file_extension.lower() == ".pdf":
            cfg.max_pdf_pages = max(1, int(getattr(settings, "mobile_quality_gate_max_pdf_pages", 20) or 20))
            cfg.reject_unchecked_pdf_pages = True
        return cfg
    return QualityGateConfig(
        enabled=True,
        min_sharpness=settings.mobile_quality_gate_min_sharpness,
        min_contrast_stddev=settings.mobile_quality_gate_min_contrast,
        min_width_px=settings.mobile_quality_gate_min_width_px,
        min_height_px=settings.mobile_quality_gate_min_height_px,
        reject_width_px=int(getattr(settings, "mobile_quality_gate_reject_width_px", 640) or 640),
        reject_height_px=int(getattr(settings, "mobile_quality_gate_reject_height_px", 800) or 800),
        photo_rules=True,
        reject_contrast_below=settings.mobile_quality_gate_reject_contrast_below,
        reject_brightness_below=settings.mobile_quality_gate_reject_brightness_below,
        reject_brightness_above=settings.mobile_quality_gate_reject_brightness_above,
        min_text_sharpness=float(getattr(settings, "mobile_quality_gate_min_text_sharpness", 39.0) or 39.0),
    )


# ---------------------------------------------------------------------------
# Individual check results
# ---------------------------------------------------------------------------

@dataclass
class CheckResult:
    name: str
    passed: bool
    value: Optional[str] = None
    minimum: Optional[str] = None
    message: Optional[str] = None
    warning: bool = False  # passed, but outside the recommended range


@dataclass
class QualityReport:
    valid: bool
    overall_score: int
    checks: List[CheckResult] = field(default_factory=list)
    message: str = ""
    suggestions: List[str] = field(default_factory=list)
    page_reports: Optional[List[dict]] = None

    def to_dict(self) -> dict:
        result = {
            "valid": self.valid,
            "overall_score": self.overall_score,
            "checks": {
                c.name: {
                    # numpy comparisons give numpy.bool_, which json cannot encode.
                    "pass": bool(c.passed),
                    **({"value": c.value} if c.value is not None else {}),
                    **({"minimum": c.minimum} if c.minimum is not None else {}),
                    **({"message": c.message} if c.message else {}),
                    **({"warning": True} if c.warning else {}),
                }
                for c in self.checks
            },
            "message": self.message,
            "suggestions": self.suggestions,
        }
        if self.page_reports:
            result["page_reports"] = self.page_reports
        return result


# ---------------------------------------------------------------------------
# Core quality checks
# ---------------------------------------------------------------------------

def _check_file_size(file_path: str, cfg: QualityGateConfig, file_ext: str = "") -> CheckResult:
    size = os.path.getsize(file_path)
    # Typed PDFs can be very small (1-5KB) and still be valid
    min_size = 256 if file_ext.lower() == ".csv" else (1024 if file_ext.lower() == ".pdf" else cfg.min_file_size_bytes)
    if size < min_size:
        return CheckResult(
            name="file_size",
            passed=False,
            value=f"{size} bytes",
            minimum=f"{cfg.min_file_size_bytes} bytes",
            message="File is too small — likely blank or corrupt.",
        )
    if size > cfg.max_file_size_bytes:
        return CheckResult(
            name="file_size",
            passed=False,
            value=f"{size / (1024*1024):.1f} MB",
            minimum=f"max {cfg.max_file_size_bytes / (1024*1024):.0f} MB",
            message="File is too large. Please reduce file size or split into smaller documents.",
        )
    return CheckResult(name="file_size", passed=True, value=f"{size / 1024:.0f} KB")


def _estimate_dpi(width_px: int, height_px: int) -> int:
    """Estimate DPI assuming the page is roughly A4 (8.27 x 11.69 inches).
    Handles both portrait and landscape orientation."""
    short_side = min(width_px, height_px)
    long_side = max(width_px, height_px)
    dpi_short = short_side / 8.27   # A4 short edge
    dpi_long = long_side / 11.69    # A4 long edge
    return int(min(dpi_short, dpi_long))


def _check_resolution(
    image: np.ndarray, cfg: QualityGateConfig, explicit_dpi: Optional[int] = None,
) -> CheckResult:
    h, w = image.shape[:2]
    dpi = explicit_dpi or _estimate_dpi(w, h)

    # Support landscape: check that the larger dimension meets the larger min
    dims = sorted([w, h])
    min_dims = sorted([cfg.min_width_px, cfg.min_height_px])
    if dims[0] < min_dims[0] or dims[1] < min_dims[1]:
        return CheckResult(
            name="resolution",
            passed=False,
            value=f"{w}x{h}px (~{dpi} DPI)",
            minimum=f"{cfg.min_width_px}x{cfg.min_height_px}px ({cfg.min_dpi} DPI)",
            message=(
                f"Image resolution too low for OCR ({w}x{h}px, ~{dpi} DPI). "
                f"Please scan at {cfg.target_dpi} DPI or higher."
            ),
        )
    # Allow 2% tolerance for rounding in DPI estimation
    dpi_threshold = int(cfg.min_dpi * 0.98)
    if dpi < dpi_threshold:
        return CheckResult(
            name="resolution",
            passed=False,
            value=f"{w}x{h}px (~{dpi} DPI)",
            minimum=f"{cfg.min_dpi} DPI",
            message=f"Estimated DPI ({dpi}) is below minimum ({cfg.min_dpi}). Scan at {cfg.target_dpi} DPI.",
        )
    return CheckResult(
        name="resolution", passed=True,
        value=f"{w}x{h}px (~{dpi} DPI)",
    )


def _check_photo_resolution(image: np.ndarray, cfg: QualityGateConfig) -> CheckResult:
    """Pixel-only resolution check, for either orientation.

    Below the warn size the photo still passes, with a warning. Below the
    reject size it is refused.
    """
    h, w = image.shape[:2]
    short_side, long_side = min(w, h), max(w, h)
    warn_short, warn_long = sorted([cfg.min_width_px, cfg.min_height_px])
    reject_short, reject_long = sorted([cfg.reject_width_px, cfg.reject_height_px])
    value = f"{w}x{h}px"
    if short_side < reject_short or long_side < reject_long:
        return CheckResult(
            name="resolution",
            passed=False,
            value=value,
            minimum=f"{reject_short}x{reject_long}px",
            message=(
                f"Image resolution too low for OCR ({w}x{h}px, minimum {reject_short}x{reject_long}px). "
                "Please use the original photo at full camera resolution."
            ),
        )
    if short_side < warn_short or long_side < warn_long:
        return CheckResult(
            name="resolution",
            passed=True,
            warning=True,
            value=value,
            minimum=f"{warn_short}x{warn_long}px",
            message="low resolution – figures may be hard to read",
        )
    return CheckResult(
        name="resolution",
        passed=True,
        value=value,
        minimum=f"{warn_short}x{warn_long}px",
    )


def _check_sharpness(image: np.ndarray, cfg: QualityGateConfig) -> CheckResult:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    laplacian_var = cv2.Laplacian(gray, cv2.CV_64F).var()
    passed = laplacian_var >= cfg.min_sharpness
    return CheckResult(
        name="sharpness",
        passed=passed,
        value=f"{laplacian_var:.1f}",
        minimum=f"{cfg.min_sharpness}",
        message=None if passed else (
            f"Image is too blurry (sharpness score {laplacian_var:.1f}, minimum {cfg.min_sharpness}). "
            "Please retake the photo with a steady hand or use a scanner."
        ),
    )


def _photo_text_sharpness(gray: np.ndarray) -> float:
    """Sharpness of letter strokes, after removing monitor pixel-grid noise.

    The raw Laplacian rises when a phone photographs a screen, even if the text
    is too soft to read. Resize to a fixed long side, drop the pixel grid, then
    score only the stroke pixels.
    """
    height, width = gray.shape[:2]
    long_side = max(height, width)
    if long_side > 1000:
        scale = 1000.0 / long_side
        gray = cv2.resize(
            gray,
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    clean = cv2.medianBlur(gray, 3)
    dark_strokes = cv2.adaptiveThreshold(
        clean, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 9,
    )
    light_strokes = cv2.adaptiveThreshold(
        clean, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 9,
    )
    # Printed text is the smaller of the two stroke classes.
    mask = dark_strokes if np.mean(dark_strokes > 0) <= np.mean(light_strokes > 0) else light_strokes
    stroke_edges = np.abs(cv2.Laplacian(clean, cv2.CV_64F))[mask > 0]
    if stroke_edges.size < 80:
        return 0.0
    return float(np.percentile(stroke_edges, 75))


def _check_photo_sharpness(image: np.ndarray, cfg: QualityGateConfig) -> CheckResult:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    score = _photo_text_sharpness(gray)
    passed = score >= cfg.min_text_sharpness
    return CheckResult(
        name="sharpness",
        passed=passed,
        value=f"{score:.1f}",
        minimum=f"{cfg.min_text_sharpness}",
        message=None if passed else (
            f"Text is too blurry to read (sharpness score {score:.1f}, minimum {cfg.min_text_sharpness}). "
            "Take the photo again, straight above the page, with the text in focus."
        ),
    )


def _check_contrast(image: np.ndarray, cfg: QualityGateConfig) -> CheckResult:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    mean_val = float(np.mean(gray))
    std_val = float(np.std(gray))

    issues = []
    if mean_val < cfg.min_brightness:
        issues.append(f"too dark (brightness {mean_val:.0f})")
    if mean_val > cfg.max_brightness:
        issues.append(f"too washed out (brightness {mean_val:.0f})")
    if std_val < cfg.min_contrast_stddev:
        issues.append(f"low contrast (stddev {std_val:.1f})")

    passed = len(issues) == 0
    return CheckResult(
        name="contrast",
        passed=passed,
        value=f"brightness={mean_val:.0f}, contrast={std_val:.1f}",
        minimum=f"brightness {cfg.min_brightness}-{cfg.max_brightness}, contrast>={cfg.min_contrast_stddev}",
        message=None if passed else (
            f"Image quality issue: {'; '.join(issues)}. "
            "Please use better lighting or adjust scanner settings."
        ),
    )


def _check_photo_contrast(image: np.ndarray, cfg: QualityGateConfig) -> CheckResult:
    """Same measurement as _check_contrast; only severe results reject."""
    result = _check_contrast(image, cfg)
    if result.passed:
        return result
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    brightness, contrast = float(np.mean(gray)), float(np.std(gray))
    severe = (
        contrast < cfg.reject_contrast_below
        or brightness < cfg.reject_brightness_below
        or brightness > cfg.reject_brightness_above
    )
    if not severe:
        result.passed = True
        result.warning = True
    return result


def _check_blank(image: np.ndarray, cfg: QualityGateConfig) -> CheckResult:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if len(image.shape) == 3 else image
    white_ratio = float(np.sum(gray > 240)) / max(gray.size, 1)
    passed = white_ratio < cfg.blank_white_threshold
    return CheckResult(
        name="blank_check",
        passed=passed,
        value=f"{white_ratio*100:.1f}% white",
        message=None if passed else (
            "Page appears to be blank or nearly blank. "
            "Please upload a document with visible content."
        ),
    )


# ---------------------------------------------------------------------------
# Image validation (single image)
# ---------------------------------------------------------------------------

def validate_image(
    image_bgr: np.ndarray,
    cfg: QualityGateConfig = DEFAULT_GATE_CONFIG,
    explicit_dpi: Optional[int] = None,
) -> List[CheckResult]:
    checks = []
    checks.append(_check_resolution(image_bgr, cfg, explicit_dpi))
    checks.append(_check_sharpness(image_bgr, cfg))
    checks.append(_check_contrast(image_bgr, cfg))
    checks.append(_check_blank(image_bgr, cfg))
    return checks


# ---------------------------------------------------------------------------
# PDF validation
# ---------------------------------------------------------------------------

def _validate_pdf_page(
    doc, page_idx: int, cfg: QualityGateConfig,
) -> Tuple[List[CheckResult], Optional[np.ndarray]]:
    """Validate a single PDF page. Returns (checks, rendered_image_or_None)."""
    page = doc[page_idx]

    text = page.get_text("text").strip()
    has_text = len(text) > 20
    images = page.get_images(full=True)

    # Render at high zoom so quality checks run on a detailed image
    zoom = 300.0 / 72.0  # render at 300 DPI equivalent
    mat = _fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat)
    img_array = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n,
    )
    if pix.n == 4:
        img_bgr = cv2.cvtColor(img_array, cv2.COLOR_RGBA2BGR)
    elif pix.n == 1:
        img_bgr = cv2.cvtColor(img_array, cv2.COLOR_GRAY2BGR)
    else:
        img_bgr = cv2.cvtColor(img_array, cv2.COLOR_RGB2BGR)

    # For scanned PDFs, check the embedded image resolution
    effective_dpi = 300  # rendered at 300 DPI
    if images and not has_text:
        # Scanned page — check actual embedded image DPI
        try:
            xref = images[0][0]
            img_info = doc.extract_image(xref)
            img_w = img_info.get("width", 0)
            img_h = img_info.get("height", 0)
            page_rect = page.rect
            if page_rect.width > 0 and page_rect.height > 0:
                img_dpi_w = img_w / (page_rect.width / 72.0)
                img_dpi_h = img_h / (page_rect.height / 72.0)
                effective_dpi = int(min(img_dpi_w, img_dpi_h))
        except Exception:
            pass

    checks = validate_image(img_bgr, cfg, explicit_dpi=effective_dpi)

    # Typed/digital PDFs have directly extractable text — image quality is irrelevant
    if has_text:
        for c in checks:
            if not c.passed:
                c.passed = True
                c.message = None
                c.value = (c.value or "") + " (typed PDF — text extractable)"

    return checks, img_bgr


def _validate_pdf(file_path: str, cfg: QualityGateConfig) -> QualityReport:
    if _fitz is None:
        return QualityReport(
            valid=True, overall_score=50,
            message="PyMuPDF not available — skipping PDF quality checks.",
        )

    try:
        doc = _fitz.open(file_path)
    except Exception as exc:
        return QualityReport(
            valid=False, overall_score=0,
            checks=[CheckResult(
                name="readable", passed=False,
                message=f"Cannot open PDF: {exc}. File may be corrupt.",
            )],
            message="PDF file is corrupt or unreadable. Please upload a valid PDF.",
            suggestions=["Re-download or re-scan the document"],
        )

    if doc.is_encrypted:
        doc.close()
        return QualityReport(
            valid=False, overall_score=0,
            checks=[CheckResult(
                name="readable", passed=False,
                message="PDF is password-protected.",
            )],
            message="PDF is password-protected. Please upload an unlocked PDF.",
            suggestions=["Remove the PDF password before uploading"],
        )

    page_count = len(doc)
    if page_count == 0:
        doc.close()
        return QualityReport(
            valid=False, overall_score=0,
            checks=[CheckResult(
                name="readable", passed=False,
                message="PDF has 0 pages.",
            )],
            message="PDF has no pages. File may be corrupt.",
            suggestions=["Re-scan or re-export the document"],
        )

    page_limit = max(1, int(getattr(cfg, "max_pdf_pages", 5) or 5))
    max_pages_to_check = min(page_count, page_limit)
    all_page_checks = []
    worst_score = 100
    all_suggestions = []
    page_reports = []

    for i in range(max_pages_to_check):
        try:
            page_checks, _ = _validate_pdf_page(doc, i, cfg)
        except Exception as exc:
            logger.warning("Quality gate: page %d render failed: %s", i + 1, exc)
            page_checks = [CheckResult(
                name="readable", passed=False,
                message=f"Page {i+1} could not be rendered: {exc}",
            )]

        page_score = _compute_score(page_checks)
        worst_score = min(worst_score, page_score)
        all_page_checks.extend(page_checks)

        failed = [c for c in page_checks if not c.passed]
        page_reports.append({
            "page": i + 1,
            "score": page_score,
            "passed": len(failed) == 0,
            "issues": [c.message for c in failed if c.message],
        })

    doc.close()

    failed_checks = [c for c in all_page_checks if not c.passed]
    unique_failed = {}
    for c in failed_checks:
        if c.name not in unique_failed:
            unique_failed[c.name] = c

    suggestions = _build_suggestions(list(unique_failed.values()), cfg)
    valid = worst_score >= 50

    if (
        getattr(cfg, "reject_unchecked_pdf_pages", False)
        and page_count > max_pages_to_check
    ):
        valid = False
        worst_score = 0
        unchecked = CheckResult(
            name="page_coverage",
            passed=False,
            value=str(page_count),
            minimum=str(max_pages_to_check),
            message=(
                f"PDF has {page_count} pages; only the first {max_pages_to_check} "
                "can be checked. Upload a shorter file."
            ),
        )
        unique_failed["page_coverage"] = unchecked
        all_page_checks.append(unchecked)

    if not valid:
        message = (
            "Document quality is too low for accurate extraction. "
            + "; ".join(c.message for c in unique_failed.values() if c.message)
        )
    else:
        message = "Document quality is acceptable."

    return QualityReport(
        valid=valid,
        overall_score=worst_score,
        checks=list(unique_failed.values()) if not valid else [
            c for c in all_page_checks[:len(page_checks)]
        ],
        message=message,
        suggestions=suggestions,
        page_reports=page_reports if page_count > 1 else None,
    )


# ---------------------------------------------------------------------------
# Image file validation
# ---------------------------------------------------------------------------

def _validate_image_file(file_path: str, cfg: QualityGateConfig) -> QualityReport:
    image = cv2.imread(file_path)
    if image is None:
        return QualityReport(
            valid=False, overall_score=0,
            checks=[CheckResult(
                name="readable", passed=False,
                message="Cannot read image file. It may be corrupt or in an unsupported format.",
            )],
            message="Image file is unreadable. Please upload a valid image.",
            suggestions=["Try converting to PNG or JPEG before uploading"],
        )

    explicit_dpi = None
    ext_lower = os.path.splitext(file_path)[1].lower()
    if PILImage is not None:
        try:
            pil = PILImage.open(file_path)
            info = pil.info
            dpi_info = info.get("dpi")
            if dpi_info and isinstance(dpi_info, (tuple, list)) and len(dpi_info) >= 2:
                dpi_val = int(min(dpi_info[0], dpi_info[1]))
                # BMP defaults to 96 DPI in Windows — unreliable; use pixel estimation
                if dpi_val > 0 and not (ext_lower == ".bmp" and dpi_val == 96):
                    explicit_dpi = dpi_val
        except Exception:
            pass

    checks = validate_image(image, cfg, explicit_dpi)
    if cfg.photo_rules:
        # cv2.imread has already applied the EXIF orientation to these dimensions.
        checks[0] = _check_photo_resolution(image, cfg)
        checks[1] = _check_photo_sharpness(image, cfg)
        checks[2] = _check_photo_contrast(image, cfg)
    score = _compute_score(checks)
    if cfg.photo_rules and not checks[1].passed:
        score = 0  # too blurry
    failed = [c for c in checks if not c.passed]
    suggestions = _build_suggestions(failed, cfg)
    valid = score >= 50

    if not valid:
        message = (
            "Image quality is too low for accurate OCR extraction. "
            + "; ".join(c.message for c in failed if c.message)
        )
    else:
        message = "Image quality is acceptable."

    return QualityReport(
        valid=valid,
        overall_score=score,
        checks=checks,
        message=message,
        suggestions=suggestions,
    )


# ---------------------------------------------------------------------------
# Score computation & suggestions
# ---------------------------------------------------------------------------

def _compute_score(checks: List[CheckResult]) -> int:
    if not checks:
        return 100
    # Hard blockers: any of these failing = instant reject (score 0)
    hard_blockers = {"resolution", "readable", "blank_check", "contrast"}
    for c in checks:
        if c.name in hard_blockers and not c.passed:
            return 0

    weights = {
        "resolution": 35,
        "sharpness": 30,
        "contrast": 20,
        "blank_check": 10,
        "readable": 5,
    }
    total_weight = 0
    earned = 0
    for c in checks:
        w = weights.get(c.name, 10)
        total_weight += w
        # A low-resolution warning still counts: the photo is accepted.
        if c.passed and (not c.warning or c.name == "resolution"):
            earned += w
    return int(round(earned / max(total_weight, 1) * 100))


def _build_suggestions(
    failed: List[CheckResult], cfg: QualityGateConfig,
) -> List[str]:
    suggestions = []
    names = {c.name for c in failed}

    if "resolution" in names:
        suggestions.append(
            f"Scan the document at {cfg.target_dpi} DPI or higher "
            f"(minimum {cfg.min_dpi} DPI)"
        )
        suggestions.append(
            "If using a phone camera, hold it steady and closer to the document"
        )
    if "sharpness" in names:
        suggestions.append(
            "Use a flatbed scanner instead of a phone camera for sharper results"
        )
        suggestions.append(
            "If using a phone, ensure good lighting and hold the phone steady"
        )
    if "contrast" in names:
        suggestions.append(
            "Ensure the document is well-lit with even lighting (no shadows)"
        )
        suggestions.append(
            "Adjust scanner brightness/contrast settings"
        )
    if "blank_check" in names:
        suggestions.append("Check that you are uploading the correct page")
        suggestions.append("Ensure the scanner lid is closed properly")
    if "readable" in names:
        suggestions.append("Re-download or re-export the document")
        suggestions.append("Try saving as a different format (PDF or PNG)")

    return suggestions


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def validate_document(
    file_path: str,
    file_extension: str,
    cfg: QualityGateConfig = DEFAULT_GATE_CONFIG,
) -> QualityReport:
    """
    Validate document quality before OCR processing.

    Args:
        file_path: Path to the file on disk.
        file_extension: Lowercase extension like '.pdf', '.png', '.jpg'.
        cfg: Quality thresholds.

    Returns:
        QualityReport with pass/fail, score, checks, and suggestions.
    """
    if not cfg.enabled:
        return QualityReport(valid=True, overall_score=100, message="Quality gate disabled.")

    file_size_check = _check_file_size(file_path, cfg, file_ext=file_extension)
    if not file_size_check.passed:
        return QualityReport(
            valid=False, overall_score=0,
            checks=[file_size_check],
            message=file_size_check.message or "File size check failed.",
            suggestions=_build_suggestions([file_size_check], cfg),
        )

    ext = file_extension.lower()

    if ext == ".pdf":
        report = _validate_pdf(file_path, cfg)
    elif ext in {".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp"}:
        report = _validate_image_file(file_path, cfg)
    elif ext in {".xlsx", ".xls", ".csv"}:
        return QualityReport(
            valid=True, overall_score=100,
            message="Spreadsheet files do not require image quality validation.",
        )
    else:
        return QualityReport(
            valid=True, overall_score=75,
            message=f"No quality checks available for {ext} files.",
        )

    report.checks.insert(0, file_size_check)
    return report
