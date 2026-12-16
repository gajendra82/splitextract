import io
import os
import unittest
from unittest import mock

from PIL import Image

from services import input_dpi


class _M:
    def __init__(self, a, b=0.0, c=0.0, d=None, e=0.0, f=0.0):
        if d is None:  # Matrix(sx, sy)
            a, b, c, d = a, 0.0, 0.0, b
        self.a, self.b, self.c, self.d = a, b, c, d


class RenderFloorTests(unittest.TestCase):
    def test_low_zoom_raised_to_300_dpi(self):
        m, dpi = input_dpi.floored_render_args(_M(2.0, 2.0), None, 300, _M)
        self.assertAlmostEqual(m.a, 300 / 72.0)
        self.assertAlmostEqual(m.d, 300 / 72.0)
        self.assertIsNone(dpi)

    def test_high_zoom_left_alone(self):
        orig = _M(6.0, 6.0)
        m, _ = input_dpi.floored_render_args(orig, None, 300, _M)
        self.assertIs(m, orig)

    def test_dpi_kwarg_raised_never_lowered(self):
        self.assertEqual(input_dpi.floored_render_args(None, 150, 300, _M)[1], 300)
        self.assertEqual(input_dpi.floored_render_args(None, 400, 300, _M)[1], 400)

    def test_rotated_matrix_untouched(self):
        rot = _M(0.0, 1.0, -1.0, 0.0)
        self.assertIs(input_dpi.floored_render_args(rot, None, 300, _M)[0], rot)

    def test_disabled(self):
        orig = _M(2.0, 2.0)
        self.assertIs(input_dpi.floored_render_args(orig, None, 0, _M)[0], orig)

    def test_real_pdf_render_is_300_dpi(self):
        try:
            import fitz
        except Exception:
            self.skipTest("PyMuPDF not available")
        input_dpi.install_render_dpi_floor(fitz)
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)  # A4 points
        pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
        self.assertAlmostEqual(pix.width, 595 * 300 / 72.0, delta=1)
        with mock.patch.dict(os.environ, {"STATEMENT_MIN_RENDER_DPI": "0"}):
            self.assertEqual(page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0)).width, 1190)


def _png(w, h):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "PNG")
    return buf.getvalue()


@mock.patch.dict(os.environ, {"STATEMENT_IMAGE_MIN_LONG_SIDE": "3000"})
class ImageUpscaleTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {"STATEMENT_IMAGE_MIN_LONG_SIDE": ""})
    def test_off_by_default(self):
        os.environ.pop("STATEMENT_IMAGE_MIN_LONG_SIDE", None)
        src = _png(800, 1200)
        self.assertIs(input_dpi.upscale_low_res_image(src, ".png"), src)

    def test_small_image_upscaled(self):
        out = input_dpi.upscale_low_res_image(_png(800, 1200), ".png")
        self.assertEqual(Image.open(io.BytesIO(out)).size, (2000, 3000))

    def test_tiny_image_capped_at_3x(self):
        out = input_dpi.upscale_low_res_image(_png(200, 300), ".png")
        self.assertEqual(Image.open(io.BytesIO(out)).size, (600, 900))

    def test_large_image_unchanged(self):
        src = _png(3000, 4000)
        self.assertIs(input_dpi.upscale_low_res_image(src, ".png"), src)

    def test_jpeg_stays_jpeg(self):
        buf = io.BytesIO()
        Image.new("RGB", (900, 1200), "white").save(buf, "JPEG")
        out = input_dpi.upscale_low_res_image(buf.getvalue(), ".jpg")
        self.assertEqual(Image.open(io.BytesIO(out)).format, "JPEG")

    def test_garbage_returned_unchanged(self):
        self.assertEqual(input_dpi.upscale_low_res_image(b"nope", ".png"), b"nope")


if __name__ == "__main__":
    unittest.main()
