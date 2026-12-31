"""429 retries stay on the accepted request. No live Gemini calls."""

from __future__ import annotations

import asyncio
import threading
import time
import unittest
from unittest.mock import patch

from services import sales_extraction_runtime as runtime
from services.vertex_gemini_client import (
    GeminiProviderError,
    retry_after_seconds_from_api_error,
)


def _ok_sales_result():
    return {
        "stockist_name": "Mock Stockist",
        "line_items": [{"product_name": "ITEM", "sales_qty": 1}],
        "period_from": "2026-01-01",
        "period_to": "2026-01-31",
        "totals": {"extra": {"extraction_method": "mock_parser"}},
    }


class _HeaderResponse:
    def __init__(self, headers):
        self.headers = headers


class _ApiError:
    def __init__(self, headers=None, details=None):
        self.response = _HeaderResponse(headers or {})
        self.details = details


class Gemini429LifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module

        cls.app_module = app_module
        cls.app = app_module.app

    def setUp(self):
        runtime.reset_sales_background_runtime_for_tests()
        runtime.reset_gemini_provider_cooldown_state_for_tests()
        runtime.clear_sales_deadline()
        runtime._sales_extraction_async_sem = asyncio.Semaphore(
            runtime.MAX_CONCURRENT_EXTRACTIONS
        )
        with runtime._sales_extraction_waiters_lock:
            runtime._sales_extraction_waiting = 0
            runtime._sales_extraction_active = 0
        with runtime._progress_lock:
            runtime._sales_request_progress.clear()
        self.production_statement_json = {}

    def tearDown(self):
        runtime.reset_sales_background_runtime_for_tests()
        runtime.reset_gemini_provider_cooldown_state_for_tests()
        runtime.clear_sales_deadline()

    def _wait_until(self, request_id, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = runtime.get_sales_progress(request_id)
            if last and predicate(last):
                return last
            time.sleep(0.02)
        self.fail(f"request {request_id} did not reach the expected state: {last}")

    def test_retry_after_header_and_retry_delay_are_read(self):
        self.assertEqual(
            retry_after_seconds_from_api_error(
                _ApiError(headers={"Retry-After": "18"})
            ),
            18.0,
        )
        self.assertEqual(
            retry_after_seconds_from_api_error(
                _ApiError(details={"retryDelay": "45s"})
            ),
            45.0,
        )

    def test_provider_delay_is_not_capped_at_the_local_maximum(self):
        runtime.start_sales_deadline("delay-cap", limit_seconds=600)
        runtime.note_gemini_provider_429(
            model="gemini-3.5-flash-lite",
            label="lifecycle",
            attempt=1,
            retry_after_seconds=180,
        )
        remaining = runtime.get_gemini_provider_cooldown_remaining()
        self.assertGreater(remaining, float(runtime.GEMINI_PROVIDER_429_MAX_COOLDOWN_SECONDS))
        self.assertLess(remaining, 181.0)

    def test_successful_retry_completes_one_request_and_status_returns_it(self):
        file_bytes = b"same-file-bytes"
        payloads = []
        calls = {"n": 0}
        production_writes = []
        first_call_started = threading.Event()
        release_first_call = threading.Event()

        def flaky(**kwargs):
            calls["n"] += 1
            payloads.append(dict(kwargs["payload"]))
            self.assertEqual(kwargs["model"], "gemini-3.5-flash-lite")
            if calls["n"] == 1:
                first_call_started.set()
                self.assertTrue(release_first_call.wait(timeout=5))
                raise GeminiProviderError(
                    429, "RESOURCE_EXHAUSTED", retry_after_seconds=0.01
                )
            return {"ok": True}

        def extract(raw, filename):
            self.assertEqual(raw, file_bytes)
            self.assertEqual(filename, "stmt.jpg")
            runtime.sales_generate_content_via_vertex(
                model="gemini-3.5-flash-lite",
                payload={"file": raw, "filename": filename},
                timeout=5,
                label="lifecycle",
            )
            return _ok_sales_result()

        async def run_case():
            from httpx import ASGITransport, AsyncClient

            transport = ASGITransport(app=self.app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                with patch.object(
                    self.app_module, "extract_sales_statement", side_effect=extract
                ), patch(
                    "services.vertex_gemini_client.generate_content_via_vertex",
                    side_effect=flaky,
                ), patch(
                    "services.stock_native_resolver.apply_lms_nearexp_pdf_fallback",
                    side_effect=lambda result, **kwargs: result,
                ), patch(
                    "services.stock_native_resolver.apply_universal_stock_footer_financials",
                    side_effect=lambda result, **kwargs: result,
                ), patch.object(
                    self.app_module,
                    "build_split_extract_response_from_sales_statement",
                    side_effect=lambda **kwargs: production_writes.append(kwargs),
                ):
                    accepted = await client.post(
                        "/extract-sales-statement/submit",
                        data={"request_id": "one-retry"},
                        files={"file": ("stmt.jpg", file_bytes, "image/jpeg")},
                        headers={"X-Request-ID": "one-retry"},
                    )
                    self.assertEqual(accepted.status_code, 202)
                    body = accepted.json()
                    self.assertEqual(body["request_id"], "one-retry")
                    self.assertTrue(first_call_started.wait(timeout=5))
                    again = await client.post(
                        "/extract-sales-statement/submit",
                        data={"request_id": "one-retry"},
                        files={"file": ("stmt.jpg", file_bytes, "image/jpeg")},
                        headers={"X-Request-ID": "one-retry"},
                    )
                    self.assertEqual(again.status_code, 202)
                    self.assertTrue(again.json().get("already_queued"))
                    release_first_call.set()
                    progress = None
                    poll_deadline = time.monotonic() + 8
                    while time.monotonic() < poll_deadline:
                        progress = runtime.get_sales_progress("one-retry")
                        if progress and progress.get("final_status") == "completed":
                            break
                        await asyncio.sleep(0.02)
                    else:
                        self.fail(
                            "request one-retry did not complete: %s" % (progress,)
                        )
                    polled = await client.get(
                        "/extract-sales-statement/status/one-retry",
                        headers={"X-Request-ID": "one-retry"},
                    )
                    self.assertEqual(polled.status_code, 200)
                    status = polled.json()
                    self.assertEqual(status["request_id"], "one-retry")
                    self.assertEqual(status["status"], "completed")
                    self.assertEqual(
                        status["result"]["line_items"][0]["product_name"], "ITEM"
                    )
                    self.assertEqual(progress["request_id"], "one-retry")
            return status

        status = asyncio.run(run_case())
        self.assertEqual(calls["n"], 2)
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(payloads[0]["file"], file_bytes)
        self.assertEqual(list(runtime._sales_request_progress), ["one-retry"])
        self.assertEqual(production_writes, [])
        self.assertEqual(self.production_statement_json, {})
        self.assertEqual(status["final_status"], "completed")

    def test_retry_exhaustion_keeps_one_failed_recoverable_request(self):
        file_bytes = b"exhausted-file"
        calls = {"n": 0}

        def always_429(**kwargs):
            calls["n"] += 1
            self.assertEqual(kwargs["payload"]["file"], file_bytes)
            raise GeminiProviderError(429, "RESOURCE_EXHAUSTED")

        def extract(raw, filename):
            runtime.sales_generate_content_via_vertex(
                model="gemini-3.5-flash-lite",
                payload={"file": raw, "filename": filename},
                timeout=5,
                label="lifecycle",
            )
            return _ok_sales_result()

        async def run_case():
            with patch.object(
                self.app_module, "extract_sales_statement", side_effect=extract
            ), patch(
                "services.vertex_gemini_client.generate_content_via_vertex",
                side_effect=always_429,
            ), patch.object(runtime, "_compute_429_cooldown_seconds", return_value=0.01):
                await runtime.submit_sales_extraction_background(
                    request_id="exhausted",
                    filename="stmt.jpg",
                    file_bytes=file_bytes,
                    file_type="jpg",
                )
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    row = runtime.get_sales_progress("exhausted")
                    if row and row.get("final_status") == "failed":
                        return row
                    await asyncio.sleep(0.02)
            return runtime.get_sales_progress("exhausted")

        progress = asyncio.run(run_case())
        self.assertEqual(calls["n"], int(runtime.GEMINI_PROVIDER_429_MAX_RETRIES))
        self.assertEqual(list(runtime._sales_request_progress), ["exhausted"])
        self.assertIn("429", progress["error"]["message"])
        self.assertIn("gemini_429", progress["error"]["reasons"])
        self.assertTrue(progress["error"]["recoverable"])
        self.assertEqual(progress["error"]["source_file"], "stmt.jpg")
        self.assertIsNone(progress.get("result"))

    def test_cancelled_worker_does_not_drop_the_accepted_request(self):
        calls = {"n": 0}

        async def flaky_job(job, worker_index=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise asyncio.CancelledError()
            runtime.finish_sales_progress(job["request_id"], "completed")

        async def run_case():
            with patch.object(runtime, "_run_sales_background_job", flaky_job):
                await runtime.submit_sales_extraction_background(
                    request_id="cancel-me",
                    filename="stmt.jpg",
                    file_bytes=b"kept",
                    file_type="jpg",
                )
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if calls["n"] >= 1:
                        await runtime.ensure_sales_background_workers()
                    row = runtime.get_sales_progress("cancel-me")
                    if row and row.get("final_status") == "completed":
                        return row
                    await asyncio.sleep(0.02)
            return runtime.get_sales_progress("cancel-me")

        progress = asyncio.run(run_case())
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(progress["request_id"], "cancel-me")
        self.assertEqual(list(runtime._sales_request_progress), ["cancel-me"])

    def test_cooldown_wait_stays_visible_on_the_same_status(self):
        runtime.begin_sales_progress("waiting", "stmt.jpg")
        seen = {}

        def run_wait():
            runtime.start_sales_deadline("waiting", limit_seconds=30)
            runtime.note_gemini_provider_429(
                model="gemini-3.5-flash-lite",
                label="lifecycle",
                attempt=1,
                retry_after_seconds=0.6,
            )
            runtime.wait_gemini_provider_cooldown(
                label="lifecycle", model="gemini-3.5-flash-lite"
            )
            seen["done"] = True

        thread = threading.Thread(target=run_wait)
        thread.start()
        progress = self._wait_until(
            "waiting", lambda row: row.get("stage") == "gemini_retry"
        )
        self.assertEqual(progress["request_id"], "waiting")
        self.assertIsNone(progress.get("final_status"))
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(seen.get("done"))
        self.assertEqual(runtime.get_sales_progress("waiting")["request_id"], "waiting")

    def test_concurrent_calls_stay_within_the_gemini_limit(self):
        runtime.start_sales_deadline("sem-life", limit_seconds=30)
        active = []
        lock = threading.Lock()
        release = threading.Event()

        def blocking(**kwargs):
            with lock:
                active.append(runtime.gemini_active_slots())
            release.wait(timeout=2)
            return {"ok": True}

        threads = []
        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=blocking,
        ):
            for _ in range(4):
                thread = threading.Thread(
                    target=lambda: runtime.sales_generate_content_via_vertex(
                        model="gemini-3.5-flash-lite",
                        payload={"contents": []},
                        timeout=5,
                        label="sem",
                    )
                )
                threads.append(thread)
                thread.start()
            time.sleep(0.2)
            with lock:
                peak = max(active) if active else 0
            release.set()
            for thread in threads:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(active), 1)
        self.assertLessEqual(peak, runtime.MAX_CONCURRENT_GEMINI_REQUESTS)

    def test_footer_retry_does_not_hold_the_slot_during_cooldown(self):
        slots = []
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            slots.append(("call", runtime.gemini_active_slots()))
            if calls["n"] == 1:
                raise GeminiProviderError(429, "RESOURCE_EXHAUSTED")
            return {"ok": True}

        original_wait = runtime.wait_gemini_provider_cooldown

        def tracking_wait(**kwargs):
            slots.append(("wait", runtime.gemini_active_slots()))
            return original_wait(**kwargs)

        runtime.start_sales_deadline("slot-free", limit_seconds=30)
        source = open(
            "/var/www/html/splitextract/services/sales_statement_extractor.py",
            encoding="utf-8",
        ).read()
        self.assertNotIn("with gemini_call_slot(", source)
        with patch.object(
            runtime, "_compute_429_cooldown_seconds", return_value=0.05
        ), patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=flaky,
        ), patch.object(
            runtime, "wait_gemini_provider_cooldown", side_effect=tracking_wait
        ):
            runtime.sales_generate_content_via_vertex(
                model="gemini-3.5-flash-lite",
                payload={"contents": [{"parts": [{"text": "same"}]}]},
                timeout=5,
                label="footer_qty_totals_vision",
            )
        wait_slots = [count for kind, count in slots if kind == "wait"]
        self.assertTrue(wait_slots)
        self.assertTrue(all(count == 0 for count in wait_slots))
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
