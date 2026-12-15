"""One /extract-sales-statement POST keeps file upload, file_url, and the slot.

The earlier duplicate registration shadowed file_url in OpenAPI. The remaining
handler still acquires the admission slot and accepts a file or file_url.
"""

from __future__ import annotations

import inspect
import unittest

from fastapi.routing import APIRoute


class ExtractSalesStatementBothRoutesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module

        cls.app = app_module.app

    def _post_routes(self):
        return [
            r
            for r in self.app.router.routes
            if isinstance(r, APIRoute)
            and r.path == "/extract-sales-statement"
            and "POST" in (r.methods or set())
        ]

    def test_one_post_route_keeps_file_and_file_url(self):
        routes = self._post_routes()
        self.assertEqual(len(routes), 1)
        params = inspect.signature(routes[0].endpoint).parameters
        self.assertIn("file", params)
        self.assertIn("file_url", params)
        self.assertIn("extraction_mode", params)
        self.assertIn("quality_classification", params)
        self.assertIn("x_request_id", params)

    def test_live_route_takes_the_admission_slot(self):
        live = self._post_routes()[0].endpoint
        src = inspect.getsource(live)
        self.assertIn("acquire_sales_extraction_slot", src)
        self.assertIn("begin_sales_progress", src)
        self.assertIn("release_sales_extraction_slot", src)
        self.assertIn("apply_lms_nearexp_pdf_fallback", src)
        self.assertIn("apply_universal_stock_footer_financials", src)


if __name__ == "__main__":
    unittest.main()
