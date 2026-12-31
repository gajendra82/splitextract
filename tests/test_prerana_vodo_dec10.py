"""December 10 prerana-vodo readers that do not rewrite printed quantities."""

from __future__ import annotations

import io
import unittest
from pathlib import Path
from unittest import mock

from audit.site import SiteClient, SiteError
from services.sales_statement_extractor import (
    _exif_upright_jpeg,
    _ssa_qty_value_recon_ratio,
)


class TestSsaQtyValueReconRatio(unittest.TestCase):
    def test_ratio_does_not_rewrite_printed_qty(self):
        item = {
            "opening_qty": 10,
            "receipts_qty": 2,
            "sales_qty": 3,
            "closing_qty": 9,
        }
        result = {"line_items": [item]}
        self.assertEqual(_ssa_qty_value_recon_ratio(result), 1.0)
        self.assertEqual(item["sales_qty"], 3)
        self.assertEqual(item["closing_qty"], 9)

    def test_unbalanced_row_scores_zero(self):
        result = {
            "line_items": [
                {
                    "opening_qty": 10,
                    "receipts_qty": 0,
                    "sales_qty": 1,
                    "closing_qty": 4,
                }
            ]
        }
        self.assertEqual(_ssa_qty_value_recon_ratio(result), 0.0)


class TestExifUpright(unittest.TestCase):
    def test_upright_jpeg_stays_none(self):
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(buf, format="JPEG")
        self.assertIsNone(_exif_upright_jpeg(buf.getvalue()))


class TestPortalSasDownload(unittest.TestCase):
    def test_follows_https_sas_redirect_without_session(self):
        client = SiteClient.__new__(SiteClient)
        client.timeout = 5
        dest = Path("/tmp/prerana-sas-download.bin")
        if dest.exists():
            dest.unlink()

        def _get(url, stream=True):
            raise SiteError(f"{url} redirected to https://blob.example/file.pdf?sig=1")

        client._get = _get
        response = mock.Mock()
        response.iter_content.return_value = [b"pdf-bytes"]
        response.raise_for_status.return_value = None
        with mock.patch("audit.site.requests.get", return_value=response) as get:
            out = client.download("https://portal.example/file", dest)
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], "https://blob.example/file.pdf?sig=1")
        self.assertEqual(out.read_bytes(), b"pdf-bytes")
        dest.unlink()


if __name__ == "__main__":
    unittest.main()
