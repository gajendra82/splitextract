"""P0/P4: single /extract-sales-statement POST with admission + DEBUG split_pack."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient


def _ok_sales_result(**extra_fields):
    extra = {
        "extraction_method": "unit_test",
        "page_count": 1,
        **extra_fields,
    }
    return {
        "source_file": "stmt.xlsx",
        "source_format": "xlsx",
        "stockist_name": "TEST STOCKIST",
        "line_items": [
            {
                "product_name": "ITEM A",
                "opening_qty": 1.0,
                "receipts_qty": 0.0,
                "sales_qty": 1.0,
                "closing_qty": 0.0,
            }
        ],
        "period_from": None,
        "period_to": None,
        "totals": {"extra": extra},
    }


class ExtractSalesStatementSingleRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module

        cls.app_module = app_module
        cls.app = app_module.app

    def _post_routes(self):
        return [
            r
            for r in self.app.router.routes
            if isinstance(r, APIRoute)
            and r.path == "/extract-sales-statement"
            and "POST" in (r.methods or set())
        ]

    def test_exactly_one_post_route(self):
        routes = self._post_routes()
        self.assertEqual(len(routes), 1, [r.endpoint.__name__ for r in routes])

    def test_route_uses_concurrency_admission_and_progress(self):
        routes = self._post_routes()
        self.assertEqual(len(routes), 1)
        src = inspect.getsource(routes[0].endpoint)
        self.assertIn("acquire_sales_extraction_slot", src)
        self.assertIn("begin_sales_progress", src)
        self.assertIn("release_sales_extraction_slot", src)
        self.assertIn("apply_lms_nearexp_pdf_fallback", src)
        self.assertIn("apply_universal_stock_footer_financials", src)

    def test_response_structure_and_legacy_hooks_invoked(self):
        lms_calls = []
        footer_calls = []

        def _lms(result, file_bytes=None, text=None):
            lms_calls.append(True)
            return result

        def _footer(result, file_bytes=None, text=None):
            footer_calls.append(True)
            return result

        with patch.object(
            self.app_module,
            "extract_sales_statement",
            return_value=_ok_sales_result(),
        ), patch(
            "services.stock_native_resolver.apply_lms_nearexp_pdf_fallback",
            side_effect=_lms,
        ), patch(
            "services.stock_native_resolver.apply_universal_stock_footer_financials",
            side_effect=_footer,
        ), patch(
            "services.stock_native_resolver.force_total_value_into_line_sales_sum",
            side_effect=lambda result: result,
        ):
            client = TestClient(self.app)
            resp = client.post(
                "/extract-sales-statement",
                files={
                    "file": ("ok.xlsx", b"fake", "application/vnd.ms-excel")
                },
                headers={"X-Request-ID": "single-route-hooks-1"},
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("line_items", body)
        self.assertIn("totals", body)
        self.assertIn("stockist_name", body)
        self.assertEqual(len(lms_calls), 1)
        self.assertEqual(len(footer_calls), 1)

    def test_progress_tracks_active_sales_extraction(self):
        started = threading.Event()
        release = threading.Event()

        def slow_extract(file_bytes, filename):
            started.set()
            release.wait(timeout=10)
            return _ok_sales_result()

        async def run_case():
            from httpx import ASGITransport, AsyncClient
            from services import sales_extraction_runtime as runtime

            transport = ASGITransport(app=self.app)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                with patch.object(
                    self.app_module,
                    "extract_sales_statement",
                    side_effect=slow_extract,
                ):
                    task = asyncio.create_task(
                        client.post(
                            "/extract-sales-statement",
                            files={
                                "file": (
                                    "stmt.xlsx",
                                    b"fake-bytes",
                                    "application/vnd.ms-excel",
                                )
                            },
                            headers={"X-Request-ID": "single-route-progress-1"},
                        )
                    )
                    deadline = time.time() + 5
                    while time.time() < deadline and not started.is_set():
                        await asyncio.sleep(0.02)
                    self.assertTrue(started.is_set())
                    self.assertGreaterEqual(
                        runtime.sales_extraction_active_slots(), 1
                    )
                    health = await asyncio.wait_for(
                        client.get("/health"), timeout=2
                    )
                    self.assertEqual(health.status_code, 200)
                    health_body = health.json()
                    # begin_sales_progress mirrors into app request progress.
                    self.assertEqual(
                        health_body.get("request_id"),
                        "single-route-progress-1",
                    )
                    self.assertEqual(
                        health_body.get("source_filename"), "stmt.xlsx"
                    )
                    self.assertTrue(health_body.get("active") or health_body.get(
                        "processing_status"
                    ) in {"processing", "queued", "parsing", "preparing"})
                    release.set()
                    resp = await asyncio.wait_for(task, timeout=10)
                    self.assertEqual(resp.status_code, 200)

        asyncio.run(run_case())

    def test_max_concurrent_extractions_enforced(self):
        import services.sales_extraction_runtime as runtime

        active = 0
        max_active = 0
        lock = threading.Lock()
        hold = threading.Event()
        entered = threading.Event()

        def slow_extract(file_bytes, filename):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                if active >= runtime.MAX_CONCURRENT_EXTRACTIONS:
                    entered.set()
            hold.wait(timeout=5)
            with lock:
                active -= 1
            return _ok_sales_result()

        async def run_case():
            from httpx import ASGITransport, AsyncClient

            transport = ASGITransport(app=self.app)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                with patch.object(
                    self.app_module,
                    "extract_sales_statement",
                    side_effect=slow_extract,
                ):
                    n = runtime.MAX_CONCURRENT_EXTRACTIONS + 1
                    tasks = [
                        asyncio.create_task(
                            client.post(
                                "/extract-sales-statement",
                                files={
                                    "file": (
                                        f"stmt{i}.xlsx",
                                        b"fake",
                                        "application/vnd.ms-excel",
                                    )
                                },
                            )
                        )
                        for i in range(n)
                    ]
                    deadline = time.time() + 5
                    while time.time() < deadline and not entered.is_set():
                        await asyncio.sleep(0.02)
                    with lock:
                        self.assertEqual(
                            max_active, runtime.MAX_CONCURRENT_EXTRACTIONS
                        )
                        self.assertEqual(
                            active, runtime.MAX_CONCURRENT_EXTRACTIONS
                        )
                    hold.set()
                    results = await asyncio.gather(*tasks)
                    for resp in results:
                        self.assertEqual(resp.status_code, 200)
                    self.assertLessEqual(
                        max_active, runtime.MAX_CONCURRENT_EXTRACTIONS
                    )

        asyncio.run(run_case())

    def test_split_pack_log_is_debug_not_info(self):
        import services.stock_native_tables as native

        src = inspect.getsource(native._extract_pdf_page_rows)
        marker = "STOCK_PDF_RIGHT_ALIGN_QTY split_pack"
        self.assertIn(marker, src)
        idx = src.find(marker)
        snippet = src[max(0, idx - 120) : idx]
        self.assertIn("logger.debug", snippet)
        self.assertNotIn("logger.info", snippet)


if __name__ == "__main__":
    unittest.main()
