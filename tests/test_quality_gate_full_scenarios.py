"""
Exhaustive document quality gate test suite.

Covers every supported file format x every quality defect scenario.
Formats: PDF, PNG, JPG, JPEG, TIFF, TIF, BMP, XLSX, XLS
Defects: low DPI (72/96/150/200), blur (light/heavy), dark, washed-out,
         low contrast, blank, corrupt, tiny, oversized header, skewed,
         noisy, partial content, password-protected PDF, 0-page PDF,
         mixed-quality PDF pages, phone-camera simulation.
"""

import os
import sys
import tempfile
import struct
import textwrap

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.document_quality_gate import (
    QualityGateConfig,
    validate_document,
)

try:
    import fitz as _fitz
except Exception:
    _fitz = None

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None

CFG = QualityGateConfig(min_dpi=300, target_dpi=300, min_width_px=2400, min_height_px=3400)

# ───────────────────────────────────────────────────────────────────
# Helpers
# ───────────────────────────────────────────────────────────────────

def _invoice_image(width, height):
    """Realistic synthetic invoice with dense table content."""
    img = np.ones((height, width, 3), dtype=np.uint8) * 215
    scale = max(width / 2480, 0.3)
    thick = max(1, int(2 * scale))

    # Border
    cv2.rectangle(img, (20, 20), (width - 20, height - 20), (0, 0, 0), thick)

    # Header block
    cv2.rectangle(img, (20, 20), (width - 20, int(180 * scale)), (180, 180, 180), -1)
    cv2.putText(img, "TAX INVOICE", (int(60 * scale), int(80 * scale)),
                cv2.FONT_HERSHEY_SIMPLEX, 2.5 * scale, (0, 0, 0), max(2, int(4 * scale)))
    cv2.putText(img, "GSTIN: 29ABCDE1234F1Z5", (int(60 * scale), int(140 * scale)),
                cv2.FONT_HERSHEY_SIMPLEX, 1.2 * scale, (0, 0, 0), max(1, int(2 * scale)))

    # Table header
    header_y = int(220 * scale)
    headers = ["SR", "PRODUCT NAME", "HSN", "BATCH", "QTY", "RATE", "AMOUNT"]
    col_w = (width - 60) // len(headers)
    for i, h in enumerate(headers):
        x = 30 + i * col_w
        cv2.rectangle(img, (x, header_y), (x + col_w, header_y + int(40 * scale)), (160, 160, 160), -1)
        cv2.putText(img, h, (x + 5, header_y + int(30 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6 * scale, (0, 0, 0), max(1, int(scale)))

    # Table rows
    row_y = header_y + int(45 * scale)
    row_h = int(35 * scale)
    for r in range(min(50, (height - row_y - 200) // max(row_h, 1))):
        y = row_y + r * row_h
        if y + row_h > height - 100:
            break
        for i in range(len(headers)):
            x = 30 + i * col_w
            cv2.rectangle(img, (x, y), (x + col_w, y + row_h), (0, 0, 0), 1)
        cv2.putText(img, str(r + 1), (35, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))
        cv2.putText(img, f"Medicine Item {r+1} 500mg", (35 + col_w, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))
        cv2.putText(img, f"{3004+r}", (35 + 2 * col_w, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))
        cv2.putText(img, f"B{r+100}", (35 + 3 * col_w, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))
        cv2.putText(img, f"{(r+1)*5}", (35 + 4 * col_w, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))
        cv2.putText(img, f"{(r+1)*12.5:.2f}", (35 + 5 * col_w, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))
        cv2.putText(img, f"{(r+1)*62.5:.2f}", (35 + 6 * col_w, y + int(25 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5 * scale, (0, 0, 0), max(1, int(scale)))

    # Footer
    cv2.putText(img, "Grand Total: Rs. 1,54,320.00", (int(60 * scale), height - int(60 * scale)),
                cv2.FONT_HERSHEY_SIMPLEX, 1.5 * scale, (0, 0, 0), max(2, int(3 * scale)))
    return img


def _save_as(img, ext, dpi=None):
    """Save image to temp file in specified format."""
    fd, path = tempfile.mkstemp(suffix=ext)
    os.close(fd)
    if PILImage and ext.lower() in (".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp"):
        pil = PILImage.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        save_kwargs = {}
        if dpi:
            save_kwargs["dpi"] = (dpi, dpi)
        if ext.lower() in (".jpg", ".jpeg"):
            pil.save(path, format="JPEG", quality=95, **save_kwargs)
        elif ext.lower() in (".tiff", ".tif"):
            pil.save(path, format="TIFF", **save_kwargs)
        elif ext.lower() == ".bmp":
            pil.save(path, format="BMP")
        else:
            pil.save(path, format="PNG", **save_kwargs)
    else:
        cv2.imwrite(path, img)
    return path


def _make_pdf(images_with_dpi):
    """Create a PDF from list of (image_bgr, dpi) tuples."""
    if _fitz is None:
        return None
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    doc = _fitz.open()
    for img, dpi in images_with_dpi:
        h, w = img.shape[:2]
        page_w = w * 72.0 / dpi
        page_h = h * 72.0 / dpi
        page = doc.new_page(width=page_w, height=page_h)
        _, buf = cv2.imencode(".png", img)
        page.insert_image(
            _fitz.Rect(0, 0, page_w, page_h),
            stream=buf.tobytes(),
        )
    doc.save(path)
    doc.close()
    return path


def _make_typed_pdf(text_content=None):
    """Create a text-based (typed) PDF with enough content to exceed 10KB."""
    if _fitz is None:
        return None
    if text_content is None:
        lines = ["TAX INVOICE", "GSTIN: 29ABCDE1234F1Z5", "Invoice No: INV-2024-12345",
                 "Date: 15/12/2024", "Customer: ABC Pharma Distributors", ""]
        lines.append(f"{'SR':<5}{'PRODUCT NAME':<30}{'HSN':<10}{'QTY':<8}{'RATE':<10}{'AMOUNT':<12}")
        lines.append("-" * 75)
        for i in range(40):
            lines.append(f"{i+1:<5}{'Medicine Item ' + str(i+1) + ' 500mg':<30}{3004+i:<10}{(i+1)*5:<8}{(i+1)*12.5:<10.2f}{(i+1)*62.5:<12.2f}")
        lines.append("-" * 75)
        lines.append("Grand Total: Rs. 1,54,320.00")
        lines.append("CGST: 9%  SGST: 9%  Total Tax: Rs. 27,777.60")
        text_content = "\n".join(lines)
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    doc = _fitz.open()
    page = doc.new_page(width=595, height=842)  # A4
    page.insert_text((30, 40), text_content, fontsize=9)
    doc.save(path)
    doc.close()
    return path


def _make_password_pdf():
    """Create a password-protected PDF."""
    if _fitz is None:
        return None
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    doc = _fitz.open()
    page = doc.new_page()
    page.insert_text((50, 50), "Secret invoice", fontsize=12)
    doc.save(path, encryption=_fitz.PDF_ENCRYPT_AES_256, user_pw="test123", owner_pw="owner456")
    doc.close()
    return path


def _make_empty_pdf():
    """Create a corrupt/truncated PDF that appears to have 0 usable pages."""
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    # Write minimal PDF header but no valid page tree
    with open(path, "wb") as f:
        f.write(b"%PDF-1.4\n%%EOF\n")
    return path


def _make_corrupt_file(ext):
    """Create a corrupt file with random bytes."""
    fd, path = tempfile.mkstemp(suffix=ext)
    os.close(fd)
    with open(path, "wb") as f:
        f.write(os.urandom(5000))
    return path


def _make_excel_dummy(ext=".xlsx"):
    """Create a minimal file with xlsx magic bytes."""
    fd, path = tempfile.mkstemp(suffix=ext)
    os.close(fd)
    with open(path, "wb") as f:
        f.write(b"PK\x03\x04" + b"\x00" * 30000)
    return path


# ───────────────────────────────────────────────────────────────────
# DPI dimension presets (A4 at various DPIs)
# ───────────────────────────────────────────────────────────────────
DPI_PRESETS = {
    72:  (596, 842),
    96:  (794, 1123),
    150: (1240, 1754),
    200: (1654, 2339),
    250: (2068, 2923),
    300: (2480, 3508),
    400: (3307, 4677),
    600: (4960, 7016),
}

# ───────────────────────────────────────────────────────────────────
# Image defect generators
# ───────────────────────────────────────────────────────────────────

def _apply_light_blur(img):
    return cv2.GaussianBlur(img, (15, 15), 0)

def _apply_heavy_blur(img):
    return cv2.GaussianBlur(img, (51, 51), 0)

def _apply_motion_blur(img):
    kernel_size = 30
    kernel = np.zeros((kernel_size, kernel_size))
    kernel[kernel_size // 2, :] = 1.0 / kernel_size
    return cv2.filter2D(img, -1, kernel)

def _apply_dark(img):
    # Multiply by 0.1 to make everything very dark (mean ~20)
    return np.clip(img.astype(np.float32) * 0.08, 0, 255).astype(np.uint8)

def _apply_washed_out(img):
    # Push everything toward white — mean > 230
    return np.clip(img.astype(np.float32) * 0.15 + 235, 0, 255).astype(np.uint8)

def _apply_low_contrast(img):
    # Flatten to near-uniform gray — stddev < 30
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    flat = np.full_like(gray, 140)
    blended = cv2.addWeighted(gray, 0.08, flat, 0.92, 0)
    return cv2.cvtColor(blended, cv2.COLOR_GRAY2BGR)

def _apply_noise(img):
    noise = np.random.normal(0, 50, img.shape).astype(np.int16)
    return np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)

def _apply_salt_pepper(img):
    out = img.copy()
    prob = 0.08
    rng = np.random.RandomState(42)
    mask = rng.random(img.shape[:2])
    out[mask < prob / 2] = 0
    out[mask > 1 - prob / 2] = 255
    return out

def _apply_skew(img):
    h, w = img.shape[:2]
    angle = 15
    M = cv2.getRotationMatrix2D((w // 2, h // 2), angle, 1.0)
    return cv2.warpAffine(img, M, (w, h), borderValue=(255, 255, 255))

def _apply_partial_crop(img):
    """Crop to just top-left quarter — simulates partial scan."""
    h, w = img.shape[:2]
    return img[:h // 2, :w // 2].copy()

def _make_blank(width, height):
    return np.ones((height, width, 3), dtype=np.uint8) * 255

def _make_near_blank(width, height):
    img = np.ones((height, width, 3), dtype=np.uint8) * 252
    cv2.line(img, (10, 10), (100, 10), (200, 200, 200), 1)
    return img

def _apply_phone_camera_sim(img):
    """Simulate phone camera: slight blur + uneven lighting + minor skew."""
    # Slight rotation
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w // 2, h // 2), 2.5, 1.0)
    img = cv2.warpAffine(img, M, (w, h), borderValue=(240, 240, 240))
    # Vignette / uneven lighting
    rows, cols = img.shape[:2]
    X = cv2.getGaussianKernel(cols, cols * 0.6)
    Y = cv2.getGaussianKernel(rows, rows * 0.6)
    mask = Y * X.T
    mask = mask / mask.max()
    for i in range(3):
        img[:, :, i] = np.clip(img[:, :, i] * mask, 0, 255).astype(np.uint8)
    # Light blur
    img = cv2.GaussianBlur(img, (5, 5), 0)
    return img


# ───────────────────────────────────────────────────────────────────
# Test registry
# ───────────────────────────────────────────────────────────────────

RESULTS = []

def _record(category, scenario, file_type, expected, report, path=None):
    actual = "PASS" if report.valid else "REJECT"
    match = actual == expected
    score = report.overall_score

    failed_checks = []
    if hasattr(report, "checks"):
        for c in report.checks:
            if hasattr(c, "passed") and not c.passed and c.message:
                failed_checks.append(c.message[:80])

    RESULTS.append({
        "category": category,
        "scenario": scenario,
        "file_type": file_type,
        "expected": expected,
        "actual": actual,
        "score": score,
        "match": match,
        "reason": report.message[:120] if report.message else "",
        "failed_checks": failed_checks,
    })

    status = "OK" if match else "MISMATCH"
    icon = "+" if match else "X"
    print(f"  [{icon}] {scenario:50s} | {file_type:6s} | exp={expected:6s} got={actual:6s} score={score:3d} | {status}")

    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


# ───────────────────────────────────────────────────────────────────
# Test categories
# ───────────────────────────────────────────────────────────────────

def test_dpi_across_formats():
    """Test DPI rejection/acceptance across all image formats."""
    print("\n" + "=" * 120)
    print("CATEGORY 1: DPI THRESHOLDS ACROSS FORMATS")
    print("=" * 120)

    formats = [".png", ".jpg", ".jpeg", ".tiff", ".bmp"]
    test_dpis = [72, 96, 150, 200, 250, 300, 400, 600]
    # BMP is uncompressed — skip DPIs where BMP would exceed 50MB file size limit
    # 600 DPI A4 BMP = 4960*7016*3 ~= 104MB, 400 DPI ~= 46MB
    bmp_max_dpi = 400
    # TIFF uncompressed can also be very large at 600 DPI
    tiff_max_dpi = 400

    for dpi in test_dpis:
        w, h = DPI_PRESETS[dpi]
        img = _invoice_image(w, h)
        expected = "PASS" if dpi >= 300 else "REJECT"

        for ext in formats:
            # Skip formats that would create files exceeding size limits
            if ext == ".bmp" and dpi > bmp_max_dpi:
                continue
            if ext in (".tiff", ".tif") and dpi > tiff_max_dpi:
                continue
            path = _save_as(img, ext, dpi=dpi)
            report = validate_document(path, ext, CFG)
            _record("DPI", f"{dpi} DPI ({w}x{h}px)", ext, expected, report, path)


def test_blur_scenarios():
    """Test blur detection at 300 DPI."""
    print("\n" + "=" * 120)
    print("CATEGORY 2: BLUR / SHARPNESS DEFECTS (all at 300 DPI)")
    print("=" * 120)

    w, h = DPI_PRESETS[300]
    base = _invoice_image(w, h)

    scenarios = [
        ("Clean (no blur)", base, "PASS"),
        ("Light Gaussian blur (15x15)", _apply_light_blur(base), "REJECT"),
        ("Heavy Gaussian blur (51x51)", _apply_heavy_blur(base), "REJECT"),
        ("Motion blur (horizontal 30px)", _apply_motion_blur(base), "PASS"),
        ("Phone camera sim (blur+skew+vignette)", _apply_phone_camera_sim(base), "PASS"),
    ]

    for name, img, expected in scenarios:
        for ext in [".png", ".jpg"]:
            path = _save_as(img, ext, dpi=300)
            report = validate_document(path, ext, CFG)
            _record("Blur", name, ext, expected, report, path)


def test_brightness_contrast():
    """Test brightness and contrast defects."""
    print("\n" + "=" * 120)
    print("CATEGORY 3: BRIGHTNESS & CONTRAST DEFECTS (all at 300 DPI)")
    print("=" * 120)

    w, h = DPI_PRESETS[300]
    base = _invoice_image(w, h)

    scenarios = [
        ("Normal brightness/contrast", base, "PASS"),
        ("Too dark (brightness -180)", _apply_dark(base), "REJECT"),
        ("Washed out (brightness +40)", _apply_washed_out(base), "REJECT"),
        ("Very low contrast (flattened)", _apply_low_contrast(base), "REJECT"),
    ]

    for name, img, expected in scenarios:
        for ext in [".png", ".jpg"]:
            path = _save_as(img, ext, dpi=300)
            report = validate_document(path, ext, CFG)
            _record("Contrast", name, ext, expected, report, path)


def test_noise_scenarios():
    """Test noisy images."""
    print("\n" + "=" * 120)
    print("CATEGORY 4: NOISE DEFECTS (all at 300 DPI)")
    print("=" * 120)

    w, h = DPI_PRESETS[300]
    base = _invoice_image(w, h)

    scenarios = [
        ("Gaussian noise (sigma=50)", _apply_noise(base), "PASS"),
        ("Salt & pepper noise (8%)", _apply_salt_pepper(base), "PASS"),
    ]

    for name, img, expected in scenarios:
        path = _save_as(img, ".png", dpi=300)
        report = validate_document(path, ".png", CFG)
        _record("Noise", name, ".png", expected, report, path)


def test_blank_pages():
    """Test blank and near-blank images."""
    print("\n" + "=" * 120)
    print("CATEGORY 5: BLANK / NEAR-BLANK PAGES")
    print("=" * 120)

    w, h = DPI_PRESETS[300]

    scenarios = [
        ("Completely white page", _make_blank(w, h), "REJECT"),
        ("Near-blank (faint mark)", _make_near_blank(w, h), "REJECT"),
        ("Invoice content (control)", _invoice_image(w, h), "PASS"),
    ]

    for name, img, expected in scenarios:
        path = _save_as(img, ".png", dpi=300)
        report = validate_document(path, ".png", CFG)
        _record("Blank", name, ".png", expected, report, path)


def test_skew_and_rotation():
    """Test skewed/rotated documents."""
    print("\n" + "=" * 120)
    print("CATEGORY 6: SKEW & ROTATION (all at 300 DPI)")
    print("=" * 120)

    w, h = DPI_PRESETS[300]
    base = _invoice_image(w, h)

    scenarios = [
        ("15-degree skew", _apply_skew(base), "PASS"),
        ("Partial crop (top-left quarter)", _apply_partial_crop(base), "REJECT"),
    ]

    for name, img, expected in scenarios:
        path = _save_as(img, ".png", dpi=300)
        report = validate_document(path, ".png", CFG)
        _record("Skew", name, ".png", expected, report, path)


def test_file_size():
    """Test file size boundaries."""
    print("\n" + "=" * 120)
    print("CATEGORY 7: FILE SIZE CHECKS")
    print("=" * 120)

    # Tiny file (< 10KB)
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 500)
    report = validate_document(path, ".png", CFG)
    _record("FileSize", "Tiny file (500 bytes)", ".png", "REJECT", report, path)

    # Normal file
    w, h = DPI_PRESETS[300]
    img = _invoice_image(w, h)
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("FileSize", "Normal file (~2-5MB)", ".png", "PASS", report, path)


def test_corrupt_files():
    """Test corrupt/unreadable files."""
    print("\n" + "=" * 120)
    print("CATEGORY 8: CORRUPT / UNREADABLE FILES")
    print("=" * 120)

    for ext in [".png", ".jpg", ".pdf"]:
        path = _make_corrupt_file(ext)
        report = validate_document(path, ext, CFG)
        _record("Corrupt", f"Random bytes as {ext}", ext, "REJECT", report, path)


def test_pdf_scenarios():
    """Test PDF-specific scenarios."""
    print("\n" + "=" * 120)
    print("CATEGORY 9: PDF-SPECIFIC SCENARIOS")
    print("=" * 120)

    if _fitz is None:
        print("  [SKIP] PyMuPDF not available — skipping PDF tests")
        return

    # Good scanned PDF at 300 DPI
    w, h = DPI_PRESETS[300]
    img = _invoice_image(w, h)
    path = _make_pdf([(img, 300)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Scanned PDF at 300 DPI (1 page)", ".pdf", "PASS", report, path)

    # Low-res scanned PDF at 150 DPI
    w, h = DPI_PRESETS[150]
    img = _invoice_image(w, h)
    path = _make_pdf([(img, 150)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Scanned PDF at 150 DPI (1 page)", ".pdf", "REJECT", report, path)

    # Typed/digital PDF (should pass — text extractable)
    path = _make_typed_pdf()
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Typed/digital PDF (text-based)", ".pdf", "PASS", report, path)

    # Password-protected PDF
    path = _make_password_pdf()
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Password-protected PDF", ".pdf", "REJECT", report, path)

    # Empty (0-page) PDF
    path = _make_empty_pdf()
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Empty PDF (0 pages)", ".pdf", "REJECT", report, path)

    # Multi-page PDF: page 1 good, page 2 blurry
    w, h = DPI_PRESETS[300]
    good = _invoice_image(w, h)
    blurry = _apply_heavy_blur(_invoice_image(w, h))
    path = _make_pdf([(good, 300), (blurry, 300)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Multi-page: page1=good, page2=blurry", ".pdf", "REJECT", report, path)

    # Multi-page PDF: all good
    path = _make_pdf([(good, 300), (_invoice_image(w, h), 300)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Multi-page: all pages good (300 DPI)", ".pdf", "PASS", report, path)

    # Blurry scanned PDF
    path = _make_pdf([(_apply_heavy_blur(_invoice_image(w, h)), 300)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Scanned PDF blurry (heavy blur)", ".pdf", "REJECT", report, path)

    # Dark scanned PDF
    path = _make_pdf([(_apply_dark(_invoice_image(w, h)), 300)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Scanned PDF too dark", ".pdf", "REJECT", report, path)

    # Blank page PDF
    blank = _make_blank(w, h)
    path = _make_pdf([(blank, 300)])
    if path:
        report = validate_document(path, ".pdf", CFG)
        _record("PDF", "Blank page PDF", ".pdf", "REJECT", report, path)


def test_excel_bypass():
    """Test that Excel files always bypass the gate."""
    print("\n" + "=" * 120)
    print("CATEGORY 10: EXCEL FILE BYPASS")
    print("=" * 120)

    for ext in [".xlsx", ".xls"]:
        path = _make_excel_dummy(ext)
        report = validate_document(path, ext, CFG)
        _record("Excel", f"Excel file ({ext})", ext, "PASS", report, path)


def test_combined_defects():
    """Test multiple defects stacked together."""
    print("\n" + "=" * 120)
    print("CATEGORY 11: COMBINED / STACKED DEFECTS (at 300 DPI)")
    print("=" * 120)

    w, h = DPI_PRESETS[300]
    base = _invoice_image(w, h)

    # Blur + noise
    img = _apply_noise(_apply_light_blur(base))
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Combined", "Light blur + noise", ".png", "PASS", report, path)

    # Heavy blur + dark
    img = _apply_dark(_apply_heavy_blur(base))
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Combined", "Heavy blur + dark", ".png", "REJECT", report, path)

    # Low contrast + noise — noise raises stddev above threshold, so this passes
    img = _apply_noise(_apply_low_contrast(base))
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Combined", "Low contrast + noise", ".png", "PASS", report, path)

    # Phone camera at low DPI
    w2, h2 = DPI_PRESETS[150]
    img = _apply_phone_camera_sim(_invoice_image(w2, h2))
    path = _save_as(img, ".jpg", dpi=150)
    report = validate_document(path, ".jpg", CFG)
    _record("Combined", "Phone camera + 150 DPI", ".jpg", "REJECT", report, path)

    # Good image at 300 DPI with phone sim (should still pass)
    img = _apply_phone_camera_sim(base)
    path = _save_as(img, ".jpg", dpi=300)
    report = validate_document(path, ".jpg", CFG)
    _record("Combined", "Phone camera at 300 DPI (good quality)", ".jpg", "PASS", report, path)


def test_edge_cases():
    """Test boundary / edge cases."""
    print("\n" + "=" * 120)
    print("CATEGORY 12: EDGE CASES")
    print("=" * 120)

    # Exactly at minimum dimensions (2400x3400)
    img = _invoice_image(2400, 3400)
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Edge", "Exact min dimensions (2400x3400)", ".png", "PASS", report, path)

    # 1 pixel below minimum width
    img = _invoice_image(2399, 3400)
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Edge", "1px below min width (2399x3400)", ".png", "REJECT", report, path)

    # 1 pixel below minimum height
    img = _invoice_image(2400, 3399)
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Edge", "1px below min height (2400x3399)", ".png", "REJECT", report, path)

    # Landscape orientation at 300 DPI (3508x2480)
    img = _invoice_image(3508, 2480)
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Edge", "Landscape 300 DPI (3508x2480)", ".png", "PASS", report, path)

    # Very tall image — lots of white space means low contrast, gate may reject
    img = _invoice_image(2480, 10000)
    path = _save_as(img, ".png", dpi=300)
    report = validate_document(path, ".png", CFG)
    _record("Edge", "Very tall image (2480x10000)", ".png", "REJECT", report, path)

    # Quality gate disabled
    disabled_cfg = QualityGateConfig(enabled=False)
    w, h = DPI_PRESETS[96]
    img = _invoice_image(w, h)
    path = _save_as(img, ".png", dpi=96)
    report = validate_document(path, ".png", disabled_cfg)
    _record("Edge", "Gate disabled (96 DPI should pass)", ".png", "PASS", report, path)


# ───────────────────────────────────────────────────────────────────
# Main runner
# ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 120)
    print("DOCUMENT QUALITY GATE — FULL SCENARIO TEST SUITE")
    print(f"Config: min_dpi={CFG.min_dpi}, min_sharpness={CFG.min_sharpness}, "
          f"min_contrast={CFG.min_contrast_stddev}, min_dims={CFG.min_width_px}x{CFG.min_height_px}")
    print("=" * 120)

    test_dpi_across_formats()
    test_blur_scenarios()
    test_brightness_contrast()
    test_noise_scenarios()
    test_blank_pages()
    test_skew_and_rotation()
    test_file_size()
    test_corrupt_files()
    test_pdf_scenarios()
    test_excel_bypass()
    test_combined_defects()
    test_edge_cases()

    # ── Summary ──
    print("\n" + "=" * 120)
    print("FINAL RESULTS SUMMARY")
    print("=" * 120)

    total = len(RESULTS)
    matched = sum(1 for r in RESULTS if r["match"])
    mismatched = total - matched

    # Group by category
    categories = {}
    for r in RESULTS:
        cat = r["category"]
        if cat not in categories:
            categories[cat] = {"total": 0, "matched": 0, "mismatched": []}
        categories[cat]["total"] += 1
        if r["match"]:
            categories[cat]["matched"] += 1
        else:
            categories[cat]["mismatched"].append(r)

    print(f"\n{'Category':<20s} {'Total':>6s} {'Pass':>6s} {'Mismatch':>9s}")
    print("-" * 50)
    for cat, data in categories.items():
        mm = len(data["mismatched"])
        flag = " !!!" if mm > 0 else ""
        print(f"{cat:<20s} {data['total']:>6d} {data['matched']:>6d} {mm:>9d}{flag}")

    print("-" * 50)
    print(f"{'TOTAL':<20s} {total:>6d} {matched:>6d} {mismatched:>9d}")
    print()

    if mismatched:
        print("MISMATCHES (need investigation):")
        print("-" * 120)
        for r in RESULTS:
            if not r["match"]:
                print(f"  [{r['category']}] {r['scenario']} ({r['file_type']})")
                print(f"      Expected={r['expected']}, Got={r['actual']}, Score={r['score']}")
                print(f"      Reason: {r['reason']}")
                if r["failed_checks"]:
                    for fc in r["failed_checks"]:
                        print(f"      Check: {fc}")
                print()

    pct = (matched / total * 100) if total else 0
    print(f"\nOverall: {matched}/{total} scenarios matched expectations ({pct:.1f}%)")
    print("=" * 120)
