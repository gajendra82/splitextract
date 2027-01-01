"""Mobile policy of the quality gate: separate rules for phone photos, nothing else changes."""

import os
import sys
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.config import ExtractionConfig  # noqa: E402
from services.document_quality_gate import (  # noqa: E402
    QualityGateConfig,
    gate_config_for_policy,
    validate_document,
)

SETTINGS = SimpleNamespace(
    quality_gate_min_dpi=300,
    quality_gate_min_sharpness=50.0,
    quality_gate_min_contrast=30.0,
    mobile_quality_gate_min_width_px=1200,
    mobile_quality_gate_min_height_px=1600,
    mobile_quality_gate_min_sharpness=50.0,
    mobile_quality_gate_min_contrast=30.0,
    mobile_quality_gate_reject_contrast_below=8.0,
    mobile_quality_gate_reject_brightness_below=15.0,
    mobile_quality_gate_reject_brightness_above=254.0,
)
MOBILE = gate_config_for_policy("mobile", SETTINGS, ".jpg")
STANDARD = gate_config_for_policy("standard", SETTINGS, ".jpg")


def _page(width, height, paper=200, ink=10):
    img = np.full((height, width, 3), paper, np.uint8)
    for y in range(60, height - 20, 60):
        cv2.putText(img, "LIV 52 DS 60TAB 125 48 77 9801.60 " * 4, (20, y),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (ink, ink, ink), 4)
    return img


def _save(tmp_path, img, dpi=None, orientation=None, name="photo.jpg"):
    path = str(tmp_path / name)
    kwargs = {}
    if dpi:
        kwargs["dpi"] = (dpi, dpi)
    if orientation:
        exif = Image.Exif()
        exif[274] = orientation
        kwargs["exif"] = exif
    Image.fromarray(img[:, :, ::-1]).save(path, quality=92, **kwargs)
    return path


def _check(report, name):
    return next(c for c in report.checks if c.name == name)


# ---- resolution -----------------------------------------------------------------

@pytest.mark.parametrize("dpi", [72, 96, 144, None])
def test_dpi_tag_never_rejects_a_large_enough_photo(tmp_path, dpi):
    path = _save(tmp_path, _page(1200, 1600), dpi=dpi)
    assert validate_document(path, ".jpg", MOBILE).valid


def test_high_dpi_tag_does_not_rescue_a_small_photo(tmp_path):
    report = validate_document(_save(tmp_path, _page(1000, 1400), dpi=300), ".jpg", MOBILE)
    resolution = _check(report, "resolution")
    assert report.valid, report.message
    assert resolution.passed and resolution.warning
    assert resolution.message == "low resolution – figures may be hard to read"


def test_below_warn_size_warns_and_below_reject_size_fails(tmp_path):
    assert validate_document(_save(tmp_path, _page(1200, 1600)), ".jpg", MOBILE).valid
    warn = validate_document(_save(tmp_path, _page(960, 1280)), ".jpg", MOBILE)
    resolution = _check(warn, "resolution")
    assert warn.valid, warn.message
    assert resolution.passed and resolution.warning
    assert resolution.message == "low resolution – figures may be hard to read"
    reject = validate_document(_save(tmp_path, _page(500, 700)), ".jpg", MOBILE)
    assert not reject.valid
    assert not _check(reject, "resolution").passed


def test_landscape_and_exif_rotation(tmp_path):
    assert validate_document(_save(tmp_path, _page(1700, 1300), dpi=72), ".jpg", MOBILE).valid
    report = validate_document(_save(tmp_path, _page(1700, 1300), dpi=72, orientation=6), ".jpg", MOBILE)
    assert report.valid
    assert _check(report, "resolution").value == "1300x1700px"  # measured upright


# ---- contrast and brightness ----------------------------------------------------

@pytest.mark.parametrize("paper,ink", [(150, 90), (254, 150), (12, 200)])
def test_borderline_contrast_or_brightness_is_a_warning(tmp_path, paper, ink):
    path = _save(tmp_path, _page(1300, 1700, paper, ink), name="p.png")
    report = validate_document(path, ".png", MOBILE)
    contrast = _check(report, "contrast")
    assert report.valid, report.message
    assert contrast.passed and contrast.warning and contrast.message
    assert report.overall_score < 100
    encoded = report.to_dict()["checks"]["contrast"]
    assert encoded["pass"] is True and encoded["warning"] is True
    # The original gate rejects the same measurement.
    assert not _check(validate_document(path, ".png", STANDARD), "contrast").passed


@pytest.mark.parametrize("paper,ink", [(3, 40), (150, 140), (255, 250)])
def test_severe_contrast_or_brightness_still_rejects(tmp_path, paper, ink):
    report = validate_document(_save(tmp_path, _page(1300, 1700, paper, ink), name="p.png"), ".png", MOBILE)
    assert not report.valid and report.overall_score == 0
    assert not _check(report, "contrast").passed


def test_good_photo_has_no_warning(tmp_path):
    report = validate_document(_save(tmp_path, _page(1300, 1700)), ".jpg", MOBILE)
    assert report.valid and report.overall_score == 100
    assert "warning" not in str(report.to_dict())


def test_borderline_low_contrast_does_not_fail_text_sharpness(tmp_path):
    path = _save(tmp_path, _page(1300, 1700, 150, 90), name="p.png")
    report = validate_document(path, ".png", MOBILE)
    sharpness = _check(report, "sharpness")
    contrast = _check(report, "contrast")
    assert report.valid, report.message
    assert sharpness.passed
    assert contrast.passed and contrast.warning


# ---- hard blockers --------------------------------------------------------------

def test_blurry_photo_is_rejected_by_mobile_only(tmp_path):
    page = _page(2500, 3600)
    page[:, :700] = 20  # keeps the contrast up, so only sharpness fails
    path = _save(tmp_path, cv2.GaussianBlur(page, (61, 61), 20))
    report = validate_document(path, ".jpg", MOBILE)
    assert [c.name for c in report.checks if not c.passed] == ["sharpness"]
    assert not report.valid and report.overall_score == 0
    # Original gate: sharpness alone only lowers the score.
    original = validate_document(path, ".jpg", STANDARD)
    assert [c.name for c in original.checks if not c.passed] == ["sharpness"]
    assert original.valid and original.overall_score < 100


def _small_text_page(width=2400, height=3200):
    img = np.full((height, width, 3), 205, np.uint8)
    for y in range(50, height - 30, 36):
        cv2.putText(
            img,
            "DEV DRUG AGENCY BONNISAN DROPS 30ML 325 172 153 " * 2,
            (16, y),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (20, 20, 20),
            1,
        )
    return img


def test_soft_text_is_rejected_even_when_the_raw_blur_score_is_high(tmp_path):
    page = _small_text_page()
    # A light blur leaves enough pixel noise for the old full-image score,
    # but the letters themselves are no longer sharp.
    soft = cv2.GaussianBlur(page, (0, 0), 2.4)
    path = _save(tmp_path, soft, name="soft.jpg")
    report = validate_document(path, ".jpg", MOBILE)
    sharpness = _check(report, "sharpness")
    assert not sharpness.passed
    assert not report.valid and report.overall_score == 0
    assert "blurry" in (sharpness.message or "").lower()


def test_sharp_small_text_still_passes(tmp_path):
    path = _save(tmp_path, _small_text_page(), name="sharp.jpg")
    report = validate_document(path, ".jpg", MOBILE)
    assert report.valid, report.message
    assert _check(report, "sharpness").passed


def test_screen_grid_does_not_rescue_blurred_text(tmp_path):
    page = cv2.GaussianBlur(_small_text_page(), (0, 0), 1.8)
    grid = page.astype(np.int16)
    grid[::3, :, :] -= 22
    grid[:, ::3, :] -= 22
    page = np.clip(grid, 0, 255).astype(np.uint8)
    path = _save(tmp_path, page, name="screen.jpg")
    report = validate_document(path, ".jpg", MOBILE)
    assert not _check(report, "sharpness").passed
    assert not report.valid


def test_blank_page_is_rejected(tmp_path):
    page = np.full((1700, 1300, 3), 255, np.uint8)
    cv2.putText(page, "page 1", (500, 800), cv2.FONT_HERSHEY_SIMPLEX, 3, (0, 0, 0), 8)
    report = validate_document(_save(tmp_path, page, name="b.png"), ".png", MOBILE)
    assert not report.valid
    assert not _check(report, "blank_check").passed


def test_corrupt_image_is_rejected(tmp_path):
    path = tmp_path / "bad.jpg"
    path.write_bytes(b"\xff\xd8" + b"0" * 20000)
    assert not validate_document(str(path), ".jpg", MOBILE).valid


# ---- everything else is unchanged -----------------------------------------------

def test_standard_policy_is_the_original_gate(tmp_path):
    assert STANDARD == QualityGateConfig()
    assert not validate_document(_save(tmp_path, _page(2448, 3500), dpi=72), ".jpg", STANDARD).valid
    assert not validate_document(_save(tmp_path, _page(1200, 1600)), ".jpg", STANDARD).valid


@pytest.mark.parametrize("ext", [".xlsx", ".xls", ".csv"])
def test_mobile_rules_never_apply_to_excel(ext):
    assert gate_config_for_policy("mobile", SETTINGS, ext) == STANDARD


def test_mobile_pdf_keeps_standard_image_rules_but_checks_more_pages():
    mobile_pdf = gate_config_for_policy("mobile", SETTINGS, ".pdf")
    assert mobile_pdf.photo_rules is False
    assert mobile_pdf.min_dpi == STANDARD.min_dpi
    assert mobile_pdf.max_pdf_pages == 20
    assert mobile_pdf.reject_unchecked_pdf_pages is True
    assert STANDARD.max_pdf_pages == 5
    assert STANDARD.reject_unchecked_pdf_pages is False


def test_pdf_verdicts_are_the_same_in_both_policies(tmp_path):
    low, high = str(tmp_path / "low.pdf"), str(tmp_path / "high.pdf")
    Image.fromarray(_page(1240, 1754)).save(low, resolution=150)
    Image.fromarray(_page(2480, 3508)).save(high, resolution=300)
    for policy in ("standard", "mobile"):
        cfg = gate_config_for_policy(policy, SETTINGS, ".pdf")
        assert not validate_document(low, ".pdf", cfg).valid
        assert validate_document(high, ".pdf", cfg).valid


def test_excel_bypass(tmp_path):
    path = tmp_path / "s.xlsx"
    path.write_bytes(b"PK" + b"0" * 20000)
    assert validate_document(str(path), ".xlsx", gate_config_for_policy("mobile", SETTINGS, ".xlsx")).valid


# ---- configuration --------------------------------------------------------------

def test_mobile_settings_are_configurable_and_separate(monkeypatch):
    for name in ("MIN_WIDTH_PX", "MIN_HEIGHT_PX", "REJECT_CONTRAST_BELOW"):
        monkeypatch.delenv(f"MOBILE_QUALITY_GATE_{name}", raising=False)
    before = ExtractionConfig()
    default = gate_config_for_policy("mobile", before, ".jpg")
    assert (default.min_width_px, default.min_height_px, default.reject_contrast_below) == (1200, 1600, 8.0)
    assert (default.reject_width_px, default.reject_height_px) == (640, 800)

    monkeypatch.setenv("MOBILE_QUALITY_GATE_MIN_WIDTH_PX", "1500")
    monkeypatch.setenv("MOBILE_QUALITY_GATE_MIN_HEIGHT_PX", "2000")
    after = ExtractionConfig()
    changed = gate_config_for_policy("mobile", after, ".jpg")
    assert (changed.min_width_px, changed.min_height_px) == (1500, 2000)
    assert gate_config_for_policy("standard", after, ".jpg") == gate_config_for_policy("standard", before, ".jpg")


def test_unknown_policy_is_refused():
    with pytest.raises(ValueError):
        gate_config_for_policy("lenient", SETTINGS, ".jpg")
