"""/validate-document: the default policy is unchanged and the mobile policy is opt-in."""

import io
import os
import sys

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402

client = TestClient(app_module.app)  # no context manager: startup hooks stay off


def _photo(paper=200, ink=10, width=1300, height=1700, fmt="JPEG", dpi=72):
    img = np.full((height, width, 3), paper, np.uint8)
    for y in range(60, height - 20, 60):
        cv2.putText(img, "LIV 52 DS 60TAB 125 48 77 9801.60 " * 4, (20, y),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (ink, ink, ink), 4)
    buf = io.BytesIO()
    extra = {"resolution": dpi} if fmt == "PDF" else {"dpi": (dpi, dpi)}
    Image.fromarray(img).save(buf, fmt, **extra)
    return buf.getvalue()


def _post(content, name="photo.jpg", **data):
    return client.post("/validate-document", files={"file": (name, content)}, data=data)


def test_default_policy_is_the_original_behaviour():
    for response in (_post(_photo()), _post(_photo(), policy="standard")):
        assert response.status_code == 422
        assert response.json()["quality_report"]["valid"] is False


def test_mobile_policy_accepts_a_phone_photo():
    response = _post(_photo(), policy="mobile")
    assert response.status_code == 200
    report = response.json()["quality_report"]
    assert report["valid"] is True
    assert report["checks"]["resolution"] == {"pass": True, "value": "1300x1700px", "minimum": "1200x1600px"}


def test_mobile_policy_reports_a_warning_and_still_passes():
    response = _post(_photo(paper=150, ink=90, fmt="PNG"), name="p.png", policy="mobile")
    assert response.status_code == 200
    contrast = response.json()["quality_report"]["checks"]["contrast"]
    assert contrast["pass"] is True and contrast["warning"] is True


def test_mobile_policy_rejects_an_unreadable_photo():
    response = _post(_photo(paper=150, ink=140, fmt="PNG"), name="p.png", policy="mobile")
    assert response.status_code == 422
    assert response.json()["quality_report"]["checks"]["contrast"]["pass"] is False


@pytest.mark.parametrize("width,height,dpi,status", [(1240, 1754, 150, 422), (2480, 3508, 300, 200)])
def test_pdf_answers_are_identical_in_both_policies(width, height, dpi, status):
    pdf = _photo(width=width, height=height, fmt="PDF", dpi=dpi)
    standard, mobile = _post(pdf, name="s.pdf"), _post(pdf, name="s.pdf", policy="mobile")
    assert standard.status_code == mobile.status_code == status
    assert standard.json() == mobile.json()


def test_unknown_policy_and_unsupported_type_give_no_verdict():
    unknown = _post(_photo(), policy="lenient")
    assert unknown.status_code == 422
    assert "quality_report" not in unknown.json()
    assert _post(b"x", name="notes.txt", policy="mobile").status_code == 400
