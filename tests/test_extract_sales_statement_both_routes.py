"""Both /extract-sales-statement registrations stay, and the live one takes a slot.

FastAPI matches the first POST. origin/dilip 86f1b33 deleted that registration
so the later handler's admission slot would run. The file upload route now
acquires the same slot and progress record, and the file_url registration stays.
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

    def test_both_post_routes_remain(self):
        routes = self._post_routes()
        self.assertEqual(len(routes), 2)
        self.assertIn("file_url", inspect.signature(routes[1].endpoint).parameters)

    def test_live_route_takes_the_admission_slot(self):
        live = self._post_routes()[0].endpoint
        src = inspect.getsource(live)
        self.assertIn("acquire_sales_extraction_slot", src)
        self.assertIn("begin_sales_progress", src)
        self.assertIn("release_sales_extraction_slot", src)
        self.assertIn("apply_lms_nearexp_pdf_fallback", src)
        self.assertIn("apply_universal_stock_footer_financials", src)
        self.assertNotIn("file_url", inspect.signature(live).parameters)


if __name__ == "__main__":
    unittest.main()
