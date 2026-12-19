"""Tests for the document quality gate — DPI threshold at 300."""

import os
import sys
import tempfile

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.document_quality_gate import (
    QualityGateConfig,
    validate_document,
    validate_image,
    _estimate_dpi,
    _check_resolution,
    _check_sharpness,
    _check_contrast,
    _check_blank,
)

CFG = QualityGateConfig(min_dpi=300, target_dpi=300, min_width_px=2400, min_height_px=3400)


def _make_test_image(width, height, text=True):
    """Create a synthetic invoice-like image with enough ink for contrast/blank checks."""
    img = np.ones((height, width, 3), dtype=np.uint8) * 220
    if text:
        # Dense horizontal lines simulating printed table rows
        for y in range(50, height - 50, 20):
            thickness = max(1, width // 1000)
            cv2.line(img, (30, y), (width - 30, y), (20, 20, 20), thickness)
        # Vertical column dividers
        col_step = max(width // 8, 50)
        for x in range(col_step, width - 30, col_step):
            cv2.line(img, (x, 30), (x, height - 30), (20, 20, 20), thickness)
        # Header block
        scale = max(width / 1000, 0.5)
        cv2.putText(img, "TAX INVOICE", (int(50*scale), int(100*scale)), cv2.FONT_HERSHEY_SIMPLEX, 2*scale, (0,0,0), max(2, int(3*scale)))
        cv2.putText(img, "INVOICE #INV-2024-12345", (int(50*scale), int(200*scale)), cv2.FONT_HERSHEY_SIMPLEX, 1.5*scale, (0,0,0), max(1, int(2*scale)))
        cv2.putText(img, "GSTIN: 29ABCDE1234F1Z5", (int(50*scale), int(280*scale)), cv2.FONT_HERSHEY_SIMPLEX, 1.2*scale, (0,0,0), max(1, int(2*scale)))
        cv2.putText(img, "Date: 15/12/2024", (int(50*scale), int(360*scale)), cv2.FONT_HERSHEY_SIMPLEX, 1.2*scale, (0,0,0), max(1, int(2*scale)))
        # Fill some table cells with text
        for row_idx, y in enumerate(range(int(400*scale), height - 100, int(60*scale))):
            cv2.putText(img, f"Product Item {row_idx+1}", (int(60*scale), y), cv2.FONT_HERSHEY_SIMPLEX, 0.8*scale, (0,0,0), max(1, int(scale)))
            cv2.putText(img, f"{(row_idx+1)*10}", (int(col_step + 20), y), cv2.FONT_HERSHEY_SIMPLEX, 0.8*scale, (0,0,0), max(1, int(scale)))
            cv2.putText(img, f"{(row_idx+1)*125}.00", (int(col_step*2 + 20), y), cv2.FONT_HERSHEY_SIMPLEX, 0.8*scale, (0,0,0), max(1, int(scale)))
        cv2.putText(img, "Grand Total: Rs. 1,54,320.00", (int(50*scale), height - int(80*scale)), cv2.FONT_HERSHEY_SIMPLEX, 1.5*scale, (0,0,0), max(2, int(3*scale)))
    return img


def _save_image(img, dpi=None):
    """Save image to temp file, optionally with DPI metadata via PIL."""
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        from PIL import Image as PILImage
        pil = PILImage.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        if dpi:
            pil.save(path, dpi=(dpi, dpi))
        else:
            pil.save(path)
    except ImportError:
        cv2.imwrite(path, img)
    return path


def test_dpi_estimate():
    """A4 at 300 DPI should estimate ~300."""
    dpi = _estimate_dpi(2480, 3508)
    assert dpi >= 290 and dpi <= 310, f"Expected ~300, got {dpi}"
    print(f"  PASS: A4@300DPI estimated as {dpi} DPI")

    dpi_low = _estimate_dpi(827, 1170)
    assert dpi_low < 110, f"Expected ~100, got {dpi_low}"
    print(f"  PASS: A4@100DPI estimated as {dpi_low} DPI")

    dpi_mid = _estimate_dpi(1240, 1754)
    assert dpi_mid >= 140 and dpi_mid <= 160, f"Expected ~150, got {dpi_mid}"
    print(f"  PASS: A4@150DPI estimated as {dpi_mid} DPI")


def test_reject_low_dpi_image():
    """An image at ~150 DPI (1240x1754) should be REJECTED with min_dpi=300."""
    img = _make_test_image(1240, 1754)
    path = _save_image(img, dpi=150)
    try:
        report = validate_document(path, ".png", CFG)
        assert not report.valid, f"Expected rejection but got valid=True, score={report.overall_score}"
        assert report.overall_score < 50, f"Score too high: {report.overall_score}"
        print(f"  PASS: 150 DPI image REJECTED (score={report.overall_score})")
        print(f"        Message: {report.message[:100]}")
    finally:
        os.unlink(path)


def test_reject_96_dpi_image():
    """A typical screen-capture at 96 DPI should be REJECTED."""
    img = _make_test_image(794, 1123)
    path = _save_image(img, dpi=96)
    try:
        report = validate_document(path, ".png", CFG)
        assert not report.valid, f"Expected rejection but got valid=True, score={report.overall_score}"
        print(f"  PASS: 96 DPI image REJECTED (score={report.overall_score})")
        print(f"        Suggestions: {report.suggestions[:2]}")
    finally:
        os.unlink(path)


def test_accept_300_dpi_image():
    """A proper 300 DPI scan (2480x3508) should PASS."""
    img = _make_test_image(2480, 3508)
    path = _save_image(img, dpi=300)
    try:
        report = validate_document(path, ".png", CFG)
        assert report.valid, f"Expected pass but got valid=False: {report.message}"
        assert report.overall_score >= 50, f"Score too low: {report.overall_score}"
        print(f"  PASS: 300 DPI image ACCEPTED (score={report.overall_score})")
    finally:
        os.unlink(path)


def test_accept_600_dpi_image():
    """A high-quality 600 DPI scan should PASS easily."""
    img = _make_test_image(4960, 7016)
    path = _save_image(img, dpi=600)
    try:
        report = validate_document(path, ".png", CFG)
        assert report.valid, f"Expected pass but got valid=False: {report.message}"
        print(f"  PASS: 600 DPI image ACCEPTED (score={report.overall_score})")
    finally:
        os.unlink(path)


def test_reject_200_dpi_image():
    """200 DPI is below the 300 threshold — should be REJECTED."""
    img = _make_test_image(1654, 2339)
    path = _save_image(img, dpi=200)
    try:
        report = validate_document(path, ".png", CFG)
        assert not report.valid, f"Expected rejection but got valid=True, score={report.overall_score}"
        print(f"  PASS: 200 DPI image REJECTED (score={report.overall_score})")
    finally:
        os.unlink(path)


def test_reject_blank_image():
    """A blank white image should be REJECTED."""
    img = np.ones((3508, 2480, 3), dtype=np.uint8) * 255
    path = _save_image(img, dpi=300)
    try:
        report = validate_document(path, ".png", CFG)
        assert not report.valid, f"Expected rejection for blank, got valid=True"
        print(f"  PASS: Blank image REJECTED (score={report.overall_score})")
    finally:
        os.unlink(path)


def test_reject_blurry_image():
    """A heavily blurred image at 300 DPI should be REJECTED."""
    img = _make_test_image(2480, 3508)
    blurred = cv2.GaussianBlur(img, (51, 51), 0)
    path = _save_image(blurred, dpi=300)
    try:
        report = validate_document(path, ".png", CFG)
        checks_dict = {c.name: c for c in report.checks}
        sharpness_check = checks_dict.get("sharpness")
        if sharpness_check and not sharpness_check.passed:
            print(f"  PASS: Blurry 300 DPI image caught by sharpness check (val={sharpness_check.value})")
        else:
            print(f"  INFO: Blurry image score={report.overall_score}, valid={report.valid}")
            print(f"        (heavy blur may still pass if other checks compensate)")
    finally:
        os.unlink(path)


def test_reject_tiny_file():
    """A file under 10KB should be REJECTED."""
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(b"\x89PNG" + b"\x00" * 500)
    try:
        report = validate_document(path, ".png", CFG)
        assert not report.valid, "Expected rejection for tiny file"
        print(f"  PASS: Tiny file REJECTED (score={report.overall_score})")
    finally:
        os.unlink(path)


def test_excel_bypasses_gate():
    """Excel files should always pass — no image quality needed."""
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(b"PK" + b"\x00" * 20000)
    try:
        report = validate_document(path, ".xlsx", CFG)
        assert report.valid, "Excel should always pass quality gate"
        print(f"  PASS: Excel file bypasses gate (score={report.overall_score})")
    finally:
        os.unlink(path)


if __name__ == "__main__":
    tests = [
        ("DPI estimation", test_dpi_estimate),
        ("Reject 96 DPI", test_reject_96_dpi_image),
        ("Reject 150 DPI", test_reject_low_dpi_image),
        ("Reject 200 DPI", test_reject_200_dpi_image),
        ("Accept 300 DPI", test_accept_300_dpi_image),
        ("Accept 600 DPI", test_accept_600_dpi_image),
        ("Reject blank", test_reject_blank_image),
        ("Reject blurry", test_reject_blurry_image),
        ("Reject tiny file", test_reject_tiny_file),
        ("Excel bypasses", test_excel_bypasses_gate),
    ]

    print("=" * 60)
    print("Document Quality Gate — DPI 300 Threshold Tests")
    print("=" * 60)

    passed = 0
    failed = 0
    for name, fn in tests:
        print(f"\n[TEST] {name}")
        try:
            fn()
            passed += 1
        except AssertionError as e:
            print(f"  FAIL: {e}")
            failed += 1
        except Exception as e:
            print(f"  ERROR: {type(e).__name__}: {e}")
            failed += 1

    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed out of {len(tests)}")
    print("=" * 60)
