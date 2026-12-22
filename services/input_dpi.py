"""Raise the resolution of every incoming PDF page render and small image.

Two hooks, both controlled by environment variables:

* ``STATEMENT_MIN_RENDER_DPI`` (default 300, ``0`` = off): every
  ``Page.get_pixmap`` call is rendered at no less than this DPI. Callers that
  already ask for more (e.g. ``Matrix(6, 6)`` = 432 DPI) are left alone; the
  floor only raises, never lowers.
* ``STATEMENT_IMAGE_MIN_LONG_SIDE`` (default 0 = off; e.g. 3000 px): an uploaded
  photo/scan whose long side is below this is upscaled (LANCZOS, max 3x) before
  any reader sees it, and tagged 300 DPI. Off by default: on audit #24699
  (960x1280 WhatsApp photo) upscaling made Gemini over-read sales 2645 -> 4020.

Upscaling cannot add detail that the scan never had; it helps OCR / vision
readers that misread small digits on low-resolution renders.
"""

from __future__ import annotations

import io
import logging
import os
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

_PATCH_ATTR = "_statement_dpi_floor_installed"
_MAX_IMAGE_SCALE = 3.0


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, default)).strip())
    except (TypeError, ValueError):
        return default


def min_render_dpi() -> int:
    return max(0, _env_int("STATEMENT_MIN_RENDER_DPI", 300))


def image_min_long_side() -> int:
    return max(0, _env_int("STATEMENT_IMAGE_MIN_LONG_SIDE", 0))


# --------------------------------------------------------------------------
# PDF: floor on page render DPI
# --------------------------------------------------------------------------

def _matrix_scales(matrix: Any) -> Optional[Tuple[float, float]]:
    """(sx, sy) for a pure scale matrix; None when rotated/sheared/unknown."""
    if matrix is None:
        return (1.0, 1.0)
    try:
        if isinstance(matrix, (tuple, list)):
            if len(matrix) == 2:
                return (float(matrix[0]), float(matrix[1]))
            a, b, c, d = (float(matrix[i]) for i in range(4))
        else:
            a, b, c, d = (float(getattr(matrix, k)) for k in ("a", "b", "c", "d"))
    except Exception:
        return None
    if abs(b) > 1e-9 or abs(c) > 1e-9 or a <= 0 or d <= 0:
        return None
    return (a, d)


def floored_render_args(matrix: Any, dpi: Any, floor_dpi: int, matrix_cls: Any):
    """Return (matrix, dpi) raised to ``floor_dpi``; unchanged when already enough."""
    if floor_dpi <= 0:
        return matrix, dpi
    floor_zoom = floor_dpi / 72.0
    if dpi:
        try:
            return matrix, max(int(dpi), floor_dpi)
        except (TypeError, ValueError):
            return matrix, dpi
    scales = _matrix_scales(matrix)
    if scales is None:
        return matrix, dpi
    low = min(scales)
    if low >= floor_zoom - 1e-6:
        return matrix, dpi
    factor = floor_zoom / low
    return matrix_cls(scales[0] * factor, scales[1] * factor), dpi


def install_render_dpi_floor(fitz_mod: Any = None) -> bool:
    """Wrap ``Page.get_pixmap`` so every render is at least the floor DPI."""
    if fitz_mod is None:
        try:
            import fitz as fitz_mod  # type: ignore
        except Exception:
            return False
    page_cls = getattr(fitz_mod, "Page", None)
    matrix_cls = getattr(fitz_mod, "Matrix", None)
    if page_cls is None or matrix_cls is None:
        return False
    original = getattr(page_cls, "get_pixmap", None)
    if original is None or getattr(original, _PATCH_ATTR, False):
        return False
    native = not bool(getattr(fitz_mod, "FITZ_COMPAT", False))

    def get_pixmap(self, *args, **kwargs):
        floor_dpi = min_render_dpi()
        if floor_dpi > 0:
            try:
                if args:
                    matrix, args = args[0], args[1:]
                else:
                    matrix = kwargs.pop("matrix", None)
                dpi = kwargs.pop("dpi", None)
                matrix, dpi = floored_render_args(matrix, dpi, floor_dpi, matrix_cls)
                if matrix is not None:
                    kwargs["matrix"] = matrix
                if dpi is not None:
                    if native:
                        kwargs["dpi"] = dpi
                    else:  # compat backend has no dpi kwarg
                        kwargs["matrix"] = matrix_cls(dpi / 72.0, dpi / 72.0)
            except Exception:
                logger.debug("STATEMENT_DPI render floor skipped", exc_info=True)
        return original(self, *args, **kwargs)

    setattr(get_pixmap, _PATCH_ATTR, True)
    get_pixmap.__wrapped__ = original  # type: ignore[attr-defined]
    page_cls.get_pixmap = get_pixmap
    logger.info("STATEMENT_DPI render floor installed min_dpi=%s", min_render_dpi())
    return True


# --------------------------------------------------------------------------
# Images: upscale small photos/scans on intake
# --------------------------------------------------------------------------

def upscale_low_res_image(file_bytes: bytes, ext: str) -> bytes:
    """Upscale an image whose long side is below the target; else return as is."""
    target = image_min_long_side()
    if target <= 0 or not file_bytes:
        return file_bytes
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(file_bytes)) as img:
            if getattr(img, "n_frames", 1) > 1:  # multi-page TIFF: leave alone
                return file_bytes
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            long_side = max(w, h)
            if long_side <= 0:
                return file_bytes
            scale = min(_MAX_IMAGE_SCALE, target / float(long_side))
            if scale <= 1.1:
                return file_bytes
            new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
            out_img = img.resize(new_size, Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            e = (ext or "").lower()
            if e in {".jpg", ".jpeg"}:
                if out_img.mode not in ("RGB", "L"):
                    out_img = out_img.convert("RGB")
                out_img.save(buf, "JPEG", quality=95, dpi=(300, 300))
            elif e == ".webp":
                out_img.save(buf, "WEBP", quality=95)
            elif e in {".tif", ".tiff"}:
                out_img.save(buf, "TIFF", dpi=(300, 300))
            elif e == ".bmp":
                out_img.save(buf, "BMP")
            else:
                out_img.save(buf, "PNG", dpi=(300, 300))
        logger.info(
            "STATEMENT_DPI image_upscaled from=%sx%s to=%sx%s scale=%.2f",
            w, h, new_size[0], new_size[1], scale,
        )
        return buf.getvalue()
    except Exception:
        logger.debug("STATEMENT_DPI image upscale skipped", exc_info=True)
        return file_bytes
