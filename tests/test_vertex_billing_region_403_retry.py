"""Targeted Vertex billing-region 403 retries and MediVision orchestration."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from google.genai import errors as genai_errors

import services.vertex_gemini_client as vertex_mod
from services.vertex_gemini_client import (
    GeminiProviderError,
    GeminiRestResponse,
    _is_billing_region_403,
)
from tests.gemini_offline import (
    ensure_gemini_offline_guard,
    uninstall_gemini_offline_guard,
)


BILLING_REGION_403_BODY = {
    "error": {
        "code": 403,
        "message": (
            "Access requires an eligible paid billing account in a supported "
            "region, subject to our terms and policies."
        ),
        "status": "PERMISSION_DENIED",
    }
}

OTHER_403_BODY = {
    "error": {
        "code": 403,
        "message": "Permission denied on resource.",
        "status": "PERMISSION_DENIED",
    }
}


def _api_error(code: int, body: dict) -> genai_errors.APIError:
    return genai_errors.APIError(code, body, None)


class _SeqModels:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = 0

    def generate_content(self, **_kwargs):
        self.calls += 1
        item = self._outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _SeqClient:
    def __init__(self, outcomes):
        self.models = _SeqModels(outcomes)


class _OkResponse:
    text = '{"ok": true}'
    candidates = []
    usage_metadata = None


class TestBillingRegion403Detection(unittest.TestCase):
    def test_matches_only_specific_message(self):
        self.assertTrue(_is_billing_region_403(_api_error(403, BILLING_REGION_403_BODY)))
        self.assertFalse(_is_billing_region_403(_api_error(403, OTHER_403_BODY)))
        self.assertFalse(
            _is_billing_region_403(
                _api_error(429, {"error": {"code": 429, "message": "busy"}})
            )
        )


class TestGenerateContentBillingRegionRetry(unittest.TestCase):
    _payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": "ping"},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": "AAAA",
                        }
                    },
                ],
            }
        ]
    }

    def setUp(self):
        uninstall_gemini_offline_guard()

    def tearDown(self):
        ensure_gemini_offline_guard()

    def test_billing_region_403_then_200_retries_once(self):
        client = _SeqClient(
            [_api_error(403, BILLING_REGION_403_BODY), _OkResponse()]
        )
        with patch(
            "services.vertex_gemini_client.get_vertex_gemini_client",
            return_value=client,
        ), patch(
            "services.vertex_gemini_client._sleep_vertex_retry"
        ) as sleep_mock, patch(
            "services.vertex_gemini_client._api_key_fallback_enabled",
            return_value=False,
        ):
            resp = vertex_mod.generate_content_via_vertex(
                "gemini-3.5-flash-lite",
                self._payload,
                timeout=5,
                label="unit_retry_ok",
            )
        self.assertIsInstance(resp, GeminiRestResponse)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(client.models.calls, 2)
        self.assertEqual(sleep_mock.call_count, 1)

    def test_three_matching_403_exhausted(self):
        err = _api_error(403, BILLING_REGION_403_BODY)
        client = _SeqClient([err, err, err])
        with patch(
            "services.vertex_gemini_client.get_vertex_gemini_client",
            return_value=client,
        ), patch(
            "services.vertex_gemini_client._sleep_vertex_retry"
        ), patch(
            "services.vertex_gemini_client._api_key_fallback_enabled",
            return_value=False,
        ):
            with self.assertRaises(genai_errors.APIError) as caught:
                vertex_mod.generate_content_via_vertex(
                    "gemini-3.5-flash-lite",
                    self._payload,
                    timeout=5,
                    label="unit_retry_fail",
                )
        self.assertEqual(caught.exception.code, 403)
        self.assertEqual(client.models.calls, 3)

    def test_unrelated_403_not_retried(self):
        err = _api_error(403, OTHER_403_BODY)
        client = _SeqClient([err])
        with patch(
            "services.vertex_gemini_client.get_vertex_gemini_client",
            return_value=client,
        ), patch(
            "services.vertex_gemini_client._sleep_vertex_retry"
        ) as sleep_mock, patch(
            "services.vertex_gemini_client._api_key_fallback_enabled",
            return_value=False,
        ):
            with self.assertRaises(genai_errors.APIError):
                vertex_mod.generate_content_via_vertex(
                    "gemini-3.5-flash-lite",
                    self._payload,
                    timeout=5,
                    label="unit_other_403",
                )
        self.assertEqual(client.models.calls, 1)
        sleep_mock.assert_not_called()

    def test_429_still_provider_error_no_billing_retry(self):
        err = _api_error(
            429,
            {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "busy"}},
        )
        client = _SeqClient([err])
        with patch(
            "services.vertex_gemini_client.get_vertex_gemini_client",
            return_value=client,
        ), patch(
            "services.vertex_gemini_client._sleep_vertex_retry"
        ) as sleep_mock, patch(
            "services.vertex_gemini_client._api_key_fallback_enabled",
            return_value=False,
        ):
            with self.assertRaises(GeminiProviderError) as caught:
                vertex_mod.generate_content_via_vertex(
                    "gemini-3.5-flash-lite",
                    self._payload,
                    timeout=5,
                )
        self.assertEqual(caught.exception.code, 429)
        self.assertEqual(client.models.calls, 1)
        sleep_mock.assert_not_called()

    def test_503_still_provider_error_no_billing_retry(self):
        err = _api_error(
            503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}}
        )
        client = _SeqClient([err])
        with patch(
            "services.vertex_gemini_client.get_vertex_gemini_client",
            return_value=client,
        ), patch(
            "services.vertex_gemini_client._api_key_fallback_enabled",
            return_value=False,
        ):
            with self.assertRaises(GeminiProviderError) as caught:
                vertex_mod.generate_content_via_vertex(
                    "gemini-3.5-flash-lite",
                    self._payload,
                    timeout=5,
                )
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(client.models.calls, 1)


class TestMediVisionUsesSalesOrchestration(unittest.TestCase):
    def setUp(self):
        uninstall_gemini_offline_guard()

    def tearDown(self):
        ensure_gemini_offline_guard()

    def test_medivision_routes_through_sales_generate_content(self):
        from services import sales_statement_extractor as sse

        fake_resp = GeminiRestResponse(
            status_code=200,
            _data={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": (
                                        '{"line_items":[{"product_name":"X",'
                                        '"opening_qty":1,"closing_qty":1}]}'
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        with patch.object(sse, "_ocr_image_to_text", return_value="Op Purc Sale WSale"), patch.object(
            sse, "_is_medivision_op_wsale_header", return_value=True
        ), patch.object(
            sse, "_looks_like_opstk_opv_pair_text", return_value=False
        ), patch.object(
            sse, "_apply_parsed_sales_json", side_effect=lambda result, parsed: result
        ), patch.object(
            sse, "_medivision_op_wsale_realign_from_ocr", side_effect=lambda r, _t: r
        ), patch.object(
            sse, "_finalize_medivision_op_wsale", side_effect=lambda r: r
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            return_value=fake_resp,
        ) as sales_mock, patch(
            "services.vertex_gemini_client.generate_content_via_vertex"
        ) as raw_mock:
            # Ensure request-scoped cache exists
            from services.sales_extraction_runtime import _deadline_local

            _deadline_local.request_id = "unit-medivision"
            _deadline_local.medivision_op_wsale_cache = {}
            try:
                first = sse._extract_medivision_op_wsale_photo(
                    b"fake-image-bytes", "unit.jpg", ".jpg", force=True
                )
                second = sse._extract_medivision_op_wsale_photo(
                    b"fake-image-bytes", "unit.jpg", ".jpg", force=True
                )
            finally:
                for attr in (
                    "request_id",
                    "medivision_op_wsale_cache",
                ):
                    if hasattr(_deadline_local, attr):
                        delattr(_deadline_local, attr)

        self.assertIsNotNone(first)
        self.assertIs(first, second)
        self.assertEqual(sales_mock.call_count, 1)
        kwargs = sales_mock.call_args.kwargs
        self.assertEqual(kwargs.get("label"), "medivision_op_wsale")
        self.assertEqual(kwargs.get("model"), "gemini-3.5-flash-lite")
        raw_mock.assert_not_called()


class TestStockImageGeminiStillUsesSalesWrapper(unittest.TestCase):
    def test_invoke_stock_gemini_label(self):
        from services import stock_image_vision as siv

        with patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex"
        ) as sales_mock:
            sales_mock.return_value = MagicMock()
            siv.invoke_stock_gemini(
                {"contents": [{"role": "user", "parts": [{"text": "x"}]}]}
            )
        self.assertEqual(sales_mock.call_count, 1)
        self.assertEqual(
            sales_mock.call_args.kwargs.get("label"), "stock_image_gemini"
        )


if __name__ == "__main__":
    unittest.main()
