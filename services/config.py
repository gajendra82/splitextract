"""Centralized configuration loaded from environment variables."""

import os
from dataclasses import dataclass, field
from typing import Dict

from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
_tests_env = Path(__file__).resolve().parents[1] / "tests" / ".env"
if _tests_env.is_file():
    load_dotenv(_tests_env, override=False)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _parse_wxh(raw: str, default_w: int, default_h: int) -> tuple:
    text = str(raw or "").strip().lower().replace(" ", "")
    if "x" not in text:
        return default_w, default_h
    left, right = text.split("x", 1)
    try:
        width, height = int(left), int(right)
    except (TypeError, ValueError):
        return default_w, default_h
    if width <= 0 or height <= 0:
        return default_w, default_h
    return width, height


def _mobile_warn_resolution() -> tuple:
    raw = os.getenv("MOBILE_MIN_RESOLUTION_WARN")
    if raw and str(raw).strip():
        return _parse_wxh(raw, 1200, 1600)
    return (
        _env_int("MOBILE_QUALITY_GATE_MIN_WIDTH_PX", 1200),
        _env_int("MOBILE_QUALITY_GATE_MIN_HEIGHT_PX", 1600),
    )


def _mobile_reject_resolution() -> tuple:
    return _parse_wxh(os.getenv("MOBILE_MIN_RESOLUTION_REJECT", "640x800"), 640, 800)


@dataclass
class PreprocessingConfig:
    enable_auto_rotation: bool = field(
        default_factory=lambda: _env_bool("PREPROC_AUTO_ROTATION", True)
    )
    enable_orientation_detection: bool = field(
        default_factory=lambda: _env_bool("PREPROC_ORIENTATION_DETECTION", True)
    )
    enable_deskew: bool = field(
        default_factory=lambda: _env_bool("PREPROC_DESKEW", True)
    )
    enable_grayscale: bool = field(
        default_factory=lambda: _env_bool("PREPROC_GRAYSCALE", True)
    )
    enable_adaptive_threshold: bool = field(
        default_factory=lambda: _env_bool("PREPROC_ADAPTIVE_THRESHOLD", True)
    )
    enable_noise_removal: bool = field(
        default_factory=lambda: _env_bool("PREPROC_NOISE_REMOVAL", True)
    )
    enable_dpi_normalization: bool = field(
        default_factory=lambda: _env_bool("PREPROC_DPI_NORMALIZATION", True)
    )
    target_dpi: int = field(
        default_factory=lambda: _env_int("PREPROC_TARGET_DPI", 300)
    )
    enable_contrast_enhancement: bool = field(
        default_factory=lambda: _env_bool("PREPROC_CONTRAST_ENHANCEMENT", True)
    )
    enable_sharpening: bool = field(
        default_factory=lambda: _env_bool("PREPROC_SHARPENING", True)
    )
    enable_shadow_removal: bool = field(
        default_factory=lambda: _env_bool("PREPROC_SHADOW_REMOVAL", True)
    )


@dataclass
class ExtractionConfig:
    # OCR quality thresholds
    ocr_confidence_threshold: float = field(
        default_factory=lambda: _env_float("OCR_CONFIDENCE_THRESHOLD", 80.0)
    )
    ocr_min_text_length: int = field(
        default_factory=lambda: _env_int("OCR_MIN_TEXT_LENGTH", 500)
    )
    ocr_min_readable_ratio: float = field(
        default_factory=lambda: _env_float("OCR_MIN_READABLE_RATIO", 0.85)
    )

    # LLM providers
    enable_vision_fallback: bool = field(
        default_factory=lambda: _env_bool("ENABLE_VISION_FALLBACK", True)
    )
    vision_provider: str = field(
        default_factory=lambda: os.getenv("VISION_PROVIDER", "gemini").strip().lower()
    )
    vision_model: str = field(
        default_factory=lambda: os.getenv("VISION_MODEL", "gemini-3.5-flash-lite").strip()
    )

    # Vertex AI Gemini
    google_genai_use_vertexai: bool = field(
        default_factory=lambda: _env_bool("GOOGLE_GENAI_USE_VERTEXAI", True)
    )
    google_cloud_project: str = field(
        default_factory=lambda: os.getenv(
            "GOOGLE_CLOUD_PROJECT", "invoice-ai-production"
        ).strip()
    )
    google_cloud_location: str = field(
        default_factory=lambda: os.getenv(
            "GOOGLE_CLOUD_LOCATION", "global"
        ).strip()
    )
    google_application_credentials: str = field(
        default_factory=lambda: os.getenv(
            "GOOGLE_APPLICATION_CREDENTIALS", ""
        ).strip()
    )

    # Retry / timeout
    text_retry_count: int = field(
        default_factory=lambda: _env_int("TEXT_RETRY_COUNT", 1)
    )
    text_timeout: int = field(
        default_factory=lambda: _env_int("TEXT_TIMEOUT", 120)
    )
    vision_timeout: int = field(
        default_factory=lambda: _env_int("VISION_TIMEOUT", 60)
    )

    # Cache
    enable_extraction_cache: bool = field(
        default_factory=lambda: _env_bool("ENABLE_EXTRACTION_CACHE", True)
    )
    cache_backend: str = field(
        default_factory=lambda: os.getenv("EXTRACTION_CACHE_BACKEND", "file").strip().lower()
    )
    cache_dir: str = field(
        default_factory=lambda: os.getenv(
            "EXTRACTION_CACHE_DIR", os.path.join(os.getcwd(), ".extraction_cache")
        ).strip()
    )
    cache_ttl_seconds: int = field(
        default_factory=lambda: _env_int("EXTRACTION_CACHE_TTL_SECONDS", 0)
    )

    preprocessing: PreprocessingConfig = field(default_factory=PreprocessingConfig)

    # Document quality gate
    quality_gate_enabled: bool = field(
        default_factory=lambda: _env_bool("QUALITY_GATE_ENABLED", True)
    )
    quality_gate_min_dpi: int = field(
        default_factory=lambda: _env_int("QUALITY_GATE_MIN_DPI", 300)
    )
    quality_gate_min_sharpness: float = field(
        default_factory=lambda: _env_float("QUALITY_GATE_MIN_SHARPNESS", 50.0)
    )
    quality_gate_min_contrast: float = field(
        default_factory=lambda: _env_float("QUALITY_GATE_MIN_CONTRAST", 30.0)
    )

    # Mobile policy of /validate-document, image files only. /split-and-extract never
    # reads these. The pixel minimum is provisional (field photo review, Dec 2026).
    mobile_quality_gate_min_width_px: int = field(
        default_factory=lambda: _mobile_warn_resolution()[0]
    )
    mobile_quality_gate_min_height_px: int = field(
        default_factory=lambda: _mobile_warn_resolution()[1]
    )
    mobile_quality_gate_reject_width_px: int = field(
        default_factory=lambda: _mobile_reject_resolution()[0]
    )
    mobile_quality_gate_reject_height_px: int = field(
        default_factory=lambda: _mobile_reject_resolution()[1]
    )
    mobile_quality_gate_min_sharpness: float = field(
        default_factory=lambda: _env_float(
            "MOBILE_QUALITY_GATE_MIN_SHARPNESS", _env_float("QUALITY_GATE_MIN_SHARPNESS", 50.0)
        )
    )
    # Photo text-stroke score. Separate from the raw Laplacian minimum above,
    # which stays in use for PDFs and the standard policy.
    mobile_quality_gate_min_text_sharpness: float = field(
        default_factory=lambda: _env_float("MOBILE_QUALITY_GATE_MIN_TEXT_SHARPNESS", 39.0)
    )
    mobile_quality_gate_min_contrast: float = field(
        default_factory=lambda: _env_float(
            "MOBILE_QUALITY_GATE_MIN_CONTRAST", _env_float("QUALITY_GATE_MIN_CONTRAST", 30.0)
        )
    )
    # Milder contrast/brightness problems are warnings; beyond these the photo is rejected.
    mobile_quality_gate_reject_contrast_below: float = field(
        default_factory=lambda: _env_float("MOBILE_QUALITY_GATE_REJECT_CONTRAST_BELOW", 8.0)
    )
    mobile_quality_gate_reject_brightness_below: float = field(
        default_factory=lambda: _env_float("MOBILE_QUALITY_GATE_REJECT_BRIGHTNESS_BELOW", 15.0)
    )
    mobile_quality_gate_reject_brightness_above: float = field(
        default_factory=lambda: _env_float("MOBILE_QUALITY_GATE_REJECT_BRIGHTNESS_ABOVE", 254.0)
    )
    # Mobile /validate-document only. Pages beyond this are not skipped silently:
    # the check fails and asks for a shorter file or a split upload.
    mobile_quality_gate_max_pdf_pages: int = field(
        default_factory=lambda: _env_int("MOBILE_QUALITY_GATE_MAX_PDF_PAGES", 20)
    )


# Singleton used across services
EXTRACTION_CONFIG = ExtractionConfig()
