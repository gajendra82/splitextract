"""GSTL extraction_mode routing. Gemini is mocked; no live provider calls."""

from __future__ import annotations

import asyncio
import inspect
import unittest
from unittest.mock import patch

from services.sales_extraction_mode import (
    ExtractionModeError,
    direct_gemini_client_error,
    extract_sales_statement_routed,
    normalize_direct_gemini_overrides,
    normalize_extraction_request,
    select_extraction_route,
    should_persist_extraction,
)
from services.vertex_gemini_client import GeminiModelNotFoundError, GeminiProviderError


def _statement(**extra):
    payload = {
        "source_file": "stmt.png",
        "source_format": "png",
        "stockist_name": "Acme Agencies",
        "stockist_address": None,
        "company_name": None,
        "period_from": "2026-10-01",
        "period_to": "2026-10-31",
        "report_title": None,
        "line_items": [
            {
                "product_name": "PARACETAMOL",
                "packing": "10S",
                "opening_qty": 1,
                "receipts_qty": 2,
                "sales_qty": 3,
                "sales_value": 30,
                "closing_qty": 0,
                "closing_value": None,
            }
        ],
        "totals": {
            "sales_value": 30,
            "closing_value": None,
            "extra": {"extraction_method": "mock_parser"},
        },
    }
    payload["totals"]["extra"].update(extra)
    return payload


def _parsed():
    return {
        "stockist_name": "Acme Agencies",
        "period_from": "2026-10-01",
        "period_to": "2026-10-31",
        "line_items": [
            {
                "product_name": "PARACETAMOL",
                "packing": "10S",
                "opening_qty": 1,
                "receipts_qty": 0,
                "sales_qty": 1,
                "sales_value": 10,
                "closing_qty": 0,
                "closing_value": None,
            }
        ],
        "totals": {"sales_value": 10, "closing_value": None},
    }


# Header plus junk. Direct Gemini forwards image bytes and does not decode them,
# so this is enough for router tests. It is not a readable PNG.
PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"x" * 32
# 1x1 white PNG. The HTTP success path opens the upload for the quality report.
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0P"
    b"\x0f\x00\x04\x85\x01\x80\x84\xa9\x8c!\x00\x00\x00\x00IEND\xaeB`\x82"
)


class ExtractionModeRoutingTests(unittest.TestCase):
    def test_direct_route_reuses_the_sales_fallback_prompt(self):
        import inspect

        from services.gemini_extraction_fallback import _FALLBACK_PROMPT, _call_gemini

        source = inspect.getsource(_call_gemini)
        self.assertIn("prompt or _FALLBACK_PROMPT", source)
        self.assertIn("Secondary Sales / Stock Statement", _FALLBACK_PROMPT)
        self.assertIn('"line_items"', _FALLBACK_PROMPT)
        self.assertIn('"closing_value"', _FALLBACK_PROMPT)
        self.assertIsNone(inspect.signature(_call_gemini).parameters["prompt"].default)

    def test_missing_mode_defaults_to_existing(self):
        mode, quality = normalize_extraction_request(None, None)
        self.assertEqual(mode, "existing")
        self.assertEqual(quality, "unclassified")
        self.assertEqual(select_extraction_route(mode, quality), "existing")

    def test_existing_mode_does_not_call_gemini(self):
        with patch(
            "services.sales_extraction_mode._existing_extractor",
            return_value=lambda *_a, **_k: _statement(),
        ) as existing, patch(
            "services.gemini_extraction_fallback._call_gemini"
        ) as gemini:
            result = extract_sales_statement_routed(b"sheet", "stmt.xlsx")
        existing.assert_called_once()
        gemini.assert_not_called()
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["extraction_mode"], "existing")
        self.assertEqual(audit["extraction_route"], "existing")
        self.assertEqual(audit["quality_classification"], "unclassified")
        self.assertIsNone(audit["fallback_route"])
        self.assertEqual(audit["json_validation"], "not_applicable")
        self.assertTrue(should_persist_extraction(result))

    def test_bad_quality_poor_uses_direct_gemini(self):
        with patch(
            "services.sales_extraction_mode._existing_extractor"
        ) as existing, patch(
            "services.gemini_extraction_fallback._call_gemini",
            return_value=_parsed(),
        ) as gemini, patch(
            "services.gemini_extraction_fallback._finish_gemini_result",
            return_value=_statement(extraction_method="gemini_extraction_fallback"),
        ), patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "poor.png",
                extraction_mode="gemini_bad_quality",
                quality_classification="poor",
            )
        existing.assert_not_called()
        gemini.assert_called_once()
        self.assertEqual(gemini.call_args.args[2][0]["inline_data"]["mime_type"], "image/png")
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["extraction_route"], "direct_gemini")
        self.assertEqual(audit["quality_classification"], "poor")
        self.assertEqual(audit["gemini_model"], "gemini-3.5-flash-lite")
        self.assertEqual(audit["json_validation"], "pass")
        self.assertIsNone(audit["fallback_route"])
        self.assertEqual(result["stockist_name"], "Acme Agencies")
        self.assertIn("line_items", result)
        self.assertIn("period_from", result)
        self.assertIn("totals", result)

    def test_bad_quality_good_and_unclassified_stay_on_existing(self):
        for quality in ("good", "unclassified", None, ""):
            with patch(
                "services.sales_extraction_mode._existing_extractor",
                return_value=lambda *_a, **_k: _statement(),
            ) as existing, patch(
                "services.gemini_extraction_fallback._call_gemini"
            ) as gemini:
                result = extract_sales_statement_routed(
                    PNG_HEADER,
                    "stmt.png",
                    extraction_mode="gemini_bad_quality",
                    quality_classification=quality,
                )
            existing.assert_called_once()
            gemini.assert_not_called()
            self.assertEqual(
                result["totals"]["extra"]["extraction_route"], "existing"
            )
            self.assertNotEqual(
                result["totals"]["extra"]["quality_classification"], "poor"
            )

    def test_gemini_all_uses_direct_gemini_for_any_quality(self):
        with patch(
            "services.sales_extraction_mode._existing_extractor"
        ) as existing, patch(
            "services.gemini_extraction_fallback._call_gemini",
            return_value=_parsed(),
        ) as gemini, patch(
            "services.gemini_extraction_fallback._finish_gemini_result",
            return_value=_statement(),
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "all.png",
                extraction_mode="GEMINI_ALL",
                quality_classification="good",
            )
        existing.assert_not_called()
        gemini.assert_called_once()
        self.assertEqual(
            result["totals"]["extra"]["extraction_route"], "direct_gemini"
        )

    def test_unsupported_mode_and_internal_issue_are_rejected(self):
        with self.assertRaises(ExtractionModeError):
            normalize_extraction_request("native_only", None)
        with self.assertRaises(ExtractionModeError):
            normalize_extraction_request("gemini_bad_quality", "internal_issue")
        with self.assertRaises(ExtractionModeError):
            normalize_extraction_request("gemini_all", "poor_image_quality")

    def test_spreadsheet_and_text_are_not_sent_to_gemini(self):
        for name in ("sheet.xlsx", "notes.txt", "page.html"):
            with patch(
                "services.sales_extraction_mode._existing_extractor"
            ) as existing, patch(
                "services.gemini_extraction_fallback._call_gemini"
            ) as gemini:
                result = extract_sales_statement_routed(
                    b"not-a-real-file",
                    name,
                    extraction_mode="gemini_all",
                )
            existing.assert_not_called()
            gemini.assert_not_called()
            audit = result["totals"]["extra"]["extraction_route_audit"]
            self.assertEqual(audit["extraction_route"], "direct_gemini")
            self.assertEqual(audit["json_validation"], "unsupported_file")
            self.assertIsNone(audit["fallback_route"])
            self.assertFalse(should_persist_extraction(result))
            self.assertEqual(result["line_items"], [])

    def test_timeout_429_and_auth_stay_on_direct_gemini(self):
        cases = (
            TimeoutError("timed out"),
            GeminiProviderError(429, "RESOURCE_EXHAUSTED"),
            GeminiProviderError(401, "UNAUTHENTICATED"),
        )
        expected = (
            "provider_timeout",
            "provider_rate_limited",
            "gemini_auth_failed",
        )
        for exc, validation in zip(cases, expected):
            with patch(
                "services.sales_extraction_mode._existing_extractor"
            ) as existing, patch(
                "services.gemini_extraction_fallback._call_gemini",
                side_effect=exc,
            ) as gemini:
                result = extract_sales_statement_routed(
                    PNG_HEADER,
                    "slow.png",
                    extraction_mode="gemini_all",
                )
            self.assertEqual(gemini.call_count, 1)
            existing.assert_not_called()
            audit = result["totals"]["extra"]["extraction_route_audit"]
            self.assertEqual(audit["json_validation"], validation)
            self.assertEqual(audit["extraction_route"], "direct_gemini")
            self.assertEqual(audit["extraction_mode"], "gemini_all")
            self.assertIsNone(audit["fallback_route"])
            self.assertFalse(should_persist_extraction(result))
            self.assertIsNotNone(direct_gemini_client_error(result))

    def test_invalid_gemini_json_is_not_a_statement(self):
        from services.gemini_extraction_fallback import GeminiInvalidJsonError

        with patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=GeminiInvalidJsonError("bad json"),
        ), patch(
            "services.sales_extraction_mode._existing_extractor"
        ) as existing:
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "bad.png",
                extraction_mode="gemini_all",
                quality_classification="poor",
            )
        existing.assert_not_called()
        self.assertEqual(result["line_items"], [])
        self.assertTrue(result["totals"]["extra"]["extraction_failed"])
        self.assertEqual(
            result["totals"]["extra"]["quality_classification"], "poor"
        )
        self.assertEqual(
            result["totals"]["extra"]["extraction_route_audit"]["json_validation"],
            "invalid_json",
        )
        self.assertFalse(should_persist_extraction(result))
        detail = direct_gemini_client_error(result)
        self.assertEqual(detail["error"], "extraction_failed")
        self.assertNotIn("api_key", str(detail).lower())

    def test_direct_gemini_output_matches_statement_contract(self):
        with patch(
            "services.gemini_extraction_fallback._call_gemini",
            return_value=_parsed(),
        ), patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-2.5-pro",
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "contract.png",
                extraction_mode="gemini_all",
            )
        for key in (
            "source_file",
            "stockist_name",
            "stockist_address",
            "company_name",
            "period_from",
            "period_to",
            "report_title",
            "line_items",
            "totals",
        ):
            self.assertIn(key, result)
        item = result["line_items"][0]
        self.assertEqual(item["product_name"], "PARACETAMOL")
        self.assertEqual(item["sales_qty"], 1)
        self.assertEqual(result["totals"]["extra"]["extraction_method"], "gemini_extraction_fallback")
        self.assertEqual(
            result["totals"]["extra"]["extraction_route_audit"]["gemini_model"],
            "gemini-2.5-pro",
        )
        self.assertTrue(should_persist_extraction(result))

    def test_retry_keeps_the_selected_mode(self):
        with patch(
            "services.sales_extraction_mode._existing_extractor"
        ) as existing, patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=[GeminiProviderError(429, "RESOURCE_EXHAUSTED"), _parsed()],
        ) as gemini, patch(
            "services.gemini_extraction_fallback._finish_gemini_result",
            return_value=_statement(),
        ):
            first = extract_sales_statement_routed(
                PNG_HEADER, "retry.png", extraction_mode="gemini_bad_quality",
                quality_classification="poor",
            )
            second = extract_sales_statement_routed(
                PNG_HEADER, "retry.png", extraction_mode="gemini_bad_quality",
                quality_classification="poor",
            )
        existing.assert_not_called()
        self.assertEqual(gemini.call_count, 2)
        self.assertEqual(
            first["totals"]["extra"]["extraction_route_audit"]["json_validation"],
            "provider_rate_limited",
        )
        self.assertEqual(second["totals"]["extra"]["extraction_route"], "direct_gemini")
        self.assertEqual(
            second["totals"]["extra"]["extraction_mode"], "gemini_bad_quality"
        )

    def test_budget_blocks_the_call_without_changing_route(self):
        with patch(
            "services.stock_row_classifier.gemini_call_budget",
            return_value=0,
        ), patch(
            "services.sales_extraction_mode._existing_extractor"
        ) as existing, patch(
            "services.gemini_extraction_fallback._call_gemini"
        ) as gemini:
            result = extract_sales_statement_routed(
                PNG_HEADER, "budget.png", extraction_mode="gemini_all"
            )
        gemini.assert_not_called()
        existing.assert_not_called()
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["json_validation"], "gemini_budget_exhausted")
        self.assertEqual(audit["extraction_route"], "direct_gemini")
        self.assertFalse(should_persist_extraction(result))


class ExtractionModeEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module

        cls.app_module = app_module
        cls.app = app_module.app

    def setUp(self):
        from services import sales_extraction_runtime as runtime

        self.runtime = runtime
        runtime.reset_sales_background_runtime_for_tests()
        runtime._sales_extraction_async_sem = asyncio.Semaphore(
            runtime.MAX_CONCURRENT_EXTRACTIONS
        )
        with runtime._sales_extraction_waiters_lock:
            runtime._sales_extraction_waiting = 0
            runtime._sales_extraction_active = 0
        with runtime._progress_lock:
            runtime._sales_request_progress.clear()

    def tearDown(self):
        self.runtime.reset_sales_background_runtime_for_tests()

    def test_route_signatures_accept_the_same_mode_fields(self):
        from fastapi.routing import APIRoute

        posts = [
            r
            for r in self.app.router.routes
            if isinstance(r, APIRoute)
            and r.path == "/extract-sales-statement"
            and "POST" in (r.methods or set())
        ]
        self.assertEqual(len(posts), 1)
        params = inspect.signature(posts[0].endpoint).parameters
        self.assertIn("file", params)
        self.assertIn("file_url", params)
        self.assertIn("extraction_mode", params)
        self.assertIn("quality_classification", params)
        self.assertIn("x_request_id", params)
        submit = next(
            r
            for r in self.app.router.routes
            if isinstance(r, APIRoute) and r.path == "/extract-sales-statement/submit"
        )
        submit_params = inspect.signature(submit.endpoint).parameters
        self.assertIn("extraction_mode", submit_params)
        self.assertIn("quality_classification", submit_params)
        self.assertIn("direct_gemini_model", submit_params)
        self.assertIn("media_resolution", submit_params)
        self.assertIn("x_request_id", submit_params)
        spec = self.app.openapi()
        post = spec["paths"]["/extract-sales-statement"]["post"]
        schema_name = post["requestBody"]["content"]["multipart/form-data"]["schema"][
            "$ref"
        ].rsplit("/", 1)[-1]
        props = spec["components"]["schemas"][schema_name]["properties"]
        self.assertEqual(
            props["extraction_mode"]["anyOf"][0]["enum"],
            ["existing", "gemini_bad_quality", "gemini_all"],
        )
        self.assertEqual(
            props["quality_classification"]["anyOf"][0]["enum"],
            ["poor", "good", "unclassified"],
        )
        self.assertIn("direct_gemini_model", props)
        self.assertIn("media_resolution", props)
        submit_post = spec["paths"]["/extract-sales-statement/submit"]["post"]
        submit_schema_name = submit_post["requestBody"]["content"][
            "multipart/form-data"
        ]["schema"]["$ref"].rsplit("/", 1)[-1]
        submit_props = spec["components"]["schemas"][submit_schema_name]["properties"]
        self.assertIn("direct_gemini_model", submit_props)
        self.assertIn("media_resolution", submit_props)
        header_names = [p["name"] for p in post["parameters"]]
        self.assertIn("X-Request-ID", header_names)
        status_op = spec["paths"]["/extract-sales-statement/status/{request_id}"]["get"]
        status_headers = [p["name"] for p in status_op["parameters"]]
        self.assertIn("X-Request-ID", status_headers)
        status_schema = status_op["responses"]["200"]["content"]["application/json"][
            "schema"
        ]
        if "$ref" in status_schema:
            status_schema = spec["components"]["schemas"][
                status_schema["$ref"].rsplit("/", 1)[-1]
            ]
        for field in (
            "extraction_mode",
            "quality_classification",
            "extraction_route",
            "gemini_model",
            "media_resolution",
            "json_validation",
            "fallback_route",
        ):
            self.assertIn(field, status_schema["properties"])

    def test_submit_status_and_sync_report_the_same_route(self):
        from httpx import ASGITransport, AsyncClient

        async def run_case():
            transport = ASGITransport(app=self.app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                with patch.object(
                    self.app_module,
                    "extract_sales_statement",
                    return_value=_statement(),
                ):
                    submit = await client.post(
                        "/extract-sales-statement/submit",
                        files={"file": ("ok.xlsx", b"fake", "application/vnd.ms-excel")},
                        headers={"X-Request-ID": "gstl-existing-1"},
                    )
                    self.assertEqual(submit.status_code, 202)
                    body = submit.json()
                    self.assertEqual(body["extraction_mode"], "existing")
                    self.assertEqual(body["quality_classification"], "unclassified")
                    self.assertEqual(body["extraction_route"], "existing")
                    status = None
                    for _ in range(100):
                        status = (
                            await client.get(
                                "/extract-sales-statement/status/gstl-existing-1"
                            )
                        ).json()
                        if status.get("final_status"):
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(status["extraction_mode"], "existing")
                    self.assertEqual(status["extraction_route"], "existing")
                    self.assertEqual(status["json_validation"], "not_applicable")
                    self.assertIsNone(status["fallback_route"])
                    self.assertNotIn("api_key", str(status).lower())

                with patch(
                    "services.gemini_extraction_fallback._call_gemini",
                    return_value=_parsed(),
                ) as gemini, patch(
                    "services.gemini_extraction_fallback._finish_gemini_result",
                    return_value=_statement(
                        extraction_method="gemini_extraction_fallback"
                    ),
                ), patch(
                    "services.sales_extraction_mode._configured_gemini_model",
                    return_value="gemini-3.5-flash-lite",
                ), patch.object(
                    self.app_module, "extract_sales_statement"
                ) as existing:
                    sync = await client.post(
                        "/extract-sales-statement",
                        data={
                            "extraction_mode": "gemini_bad_quality",
                            "quality_classification": "poor",
                        },
                        files={"file": ("poor.png", PNG_1X1, "image/png")},
                        headers={"X-Request-ID": "gstl-direct-1"},
                    )
                    self.assertEqual(sync.status_code, 200, sync.text)
                    existing.assert_not_called()
                    self.assertEqual(gemini.call_count, 1)
                    self.assertFalse(gemini.call_args.kwargs)
                    sync_body = sync.json()
                    audit = sync_body["totals"]["extra"]["extraction_route_audit"]
                    self.assertEqual(audit["extraction_route"], "direct_gemini")
                    self.assertEqual(audit["extraction_mode"], "gemini_bad_quality")
                    self.assertEqual(audit["quality_classification"], "poor")
                    self.assertEqual(audit["gemini_model"], "gemini-3.5-flash-lite")
                    status = (
                        await client.get(
                            "/extract-sales-statement/status/gstl-direct-1"
                        )
                    ).json()
                    self.assertEqual(status["extraction_mode"], audit["extraction_mode"])
                    self.assertEqual(
                        status["quality_classification"], "poor"
                    )
                    self.assertEqual(status["extraction_route"], audit["extraction_route"])
                    self.assertEqual(status["json_validation"], "pass")
                    self.assertEqual(status["gemini_model"], "gemini-3.5-flash-lite")

                    queued = await client.post(
                        "/extract-sales-statement/submit",
                        data={
                            "extraction_mode": "gemini_bad_quality",
                            "quality_classification": "poor",
                        },
                        files={"file": ("poor.png", PNG_1X1, "image/png")},
                        headers={"X-Request-ID": "gstl-worker-1"},
                    )
                    self.assertEqual(queued.status_code, 202, queued.text)
                    self.assertEqual(queued.json()["extraction_mode"], "gemini_bad_quality")
                    self.assertEqual(queued.json()["quality_classification"], "poor")
                    self.assertEqual(queued.json()["extraction_route"], "direct_gemini")
                    worker_status = None
                    for _ in range(100):
                        worker_status = (
                            await client.get(
                                "/extract-sales-statement/status/gstl-worker-1"
                            )
                        ).json()
                        if worker_status.get("final_status"):
                            break
                        await asyncio.sleep(0.05)
                self.assertEqual(worker_status["final_status"], "completed")
                self.assertEqual(worker_status["extraction_mode"], "gemini_bad_quality")
                self.assertEqual(worker_status["quality_classification"], "poor")
                self.assertEqual(worker_status["extraction_route"], "direct_gemini")
                self.assertEqual(worker_status["json_validation"], "pass")
                stored = (worker_status.get("result") or {}).get("totals", {}).get(
                    "extra", {}
                )
                self.assertEqual(stored.get("extraction_mode"), "gemini_bad_quality")
                self.assertEqual(stored.get("quality_classification"), "poor")
                self.assertEqual(stored.get("extraction_route"), "direct_gemini")
                self.assertEqual(gemini.call_count, 2)
                existing.assert_not_called()

                rejected = await client.post(
                    "/extract-sales-statement/submit",
                    data={"extraction_mode": "nope"},
                    files={"file": ("ok.xlsx", b"fake", "application/vnd.ms-excel")},
                )
                self.assertEqual(rejected.status_code, 422)
                self.assertIn("extraction_mode", rejected.text)

                bad_model = await client.post(
                    "/extract-sales-statement/submit",
                    data={
                        "extraction_mode": "gemini_all",
                        "direct_gemini_model": "gemini-3.5-flash-lite",
                    },
                    files={"file": ("ok.png", PNG_HEADER, "image/png")},
                )
                self.assertEqual(bad_model.status_code, 400)
                self.assertIn("direct_gemini_model", bad_model.json()["detail"])

                bad_media = await client.post(
                    "/extract-sales-statement/submit",
                    data={
                        "extraction_mode": "gemini_all",
                        "media_resolution": "HIGH",
                    },
                    files={"file": ("ok.png", PNG_HEADER, "image/png")},
                )
                self.assertEqual(bad_media.status_code, 400)
                self.assertIn("media_resolution", bad_media.json()["detail"])

                conflict = await client.post(
                    "/extract-sales-statement/submit",
                    data={"request_id": "body-id"},
                    files={"file": ("ok.xlsx", b"fake", "application/vnd.ms-excel")},
                    headers={"X-Request-ID": "header-id"},
                )
                self.assertEqual(conflict.status_code, 400)
                self.assertIn("does not match", conflict.json()["detail"])
                mismatched = await client.get(
                    "/extract-sales-statement/status/path-id",
                    headers={"X-Request-ID": "other-id"},
                )
                self.assertEqual(mismatched.status_code, 400)

        asyncio.run(run_case())


if __name__ == "__main__":
    unittest.main()
