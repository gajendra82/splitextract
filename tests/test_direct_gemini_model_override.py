"""Request-scoped Direct Gemini model + media_resolution. Gemini is mocked."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from services.sales_extraction_mode import (
    DIRECT_GEMINI_38_TIMEOUT_SECONDS,
    ExtractionModeError,
    direct_gemini_request_timeout_seconds,
    extract_sales_statement_routed,
    normalize_direct_gemini_overrides,
)
from services.vertex_gemini_client import GeminiModelNotFoundError, _attach_http_timeout


PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _parsed_ok():
    return {
        "line_items": [
            {
                "product_name": "PARACETAMOL",
                "packing": "10S",
                "opening_qty": 1,
                "receipts_qty": 2,
                "sales_qty": 3,
                "sales_value": 30.0,
                "closing_qty": 0,
                "closing_value": None,
            }
        ],
        "stockist_name": "Acme",
        "period_from": "2026-11-01",
        "period_to": "2026-11-30",
    }


class DirectGeminiOverrideTests(unittest.TestCase):
    def test_normalize_accepts_38_flash_and_high(self):
        model, media = normalize_direct_gemini_overrides(
            "gemini-3.8-flash", "MEDIA_RESOLUTION_HIGH"
        )
        self.assertEqual(model, "gemini-3.8-flash")
        self.assertEqual(media, "MEDIA_RESOLUTION_HIGH")

    def test_normalize_rejects_unsupported_model(self):
        with self.assertRaises(ExtractionModeError) as ctx:
            normalize_direct_gemini_overrides("gemini-3.5-flash-lite", None)
        self.assertIn("direct_gemini_model", str(ctx.exception))

    def test_normalize_rejects_bad_media(self):
        with self.assertRaises(ExtractionModeError) as ctx:
            normalize_direct_gemini_overrides(None, "HIGH")
        self.assertIn("media_resolution", str(ctx.exception))

    def test_single_image_passes_model_and_media_to_call_gemini(self):
        captured = {}

        def fake_call(file_bytes, ext, parts, **kwargs):
            captured["kwargs"] = kwargs
            captured["parts"] = parts
            return _parsed_ok()

        finished = {
            "source_file": "stmt.png",
            "source_format": "png",
            "stockist_name": "Acme",
            "line_items": _parsed_ok()["line_items"],
            "totals": {"extra": {"extraction_method": "gemini_extraction_fallback"}},
        }

        with patch(
            "services.sales_extraction_mode._existing_extractor"
        ) as existing, patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=[
                {
                    "inline_data": {
                        "mime_type": "image/png",
                        "data": "abc",
                    }
                }
            ],
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=fake_call,
        ), patch(
            "services.gemini_extraction_fallback._finish_gemini_result",
            return_value=finished,
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "stmt.png",
                extraction_mode="gemini_all",
                direct_gemini_model="gemini-3.8-flash",
                media_resolution="MEDIA_RESOLUTION_HIGH",
            )

        existing.assert_not_called()
        self.assertEqual(captured["kwargs"]["model_name"], "gemini-3.8-flash")
        self.assertEqual(
            captured["kwargs"]["media_resolution"], "MEDIA_RESOLUTION_HIGH"
        )
        self.assertEqual(
            captured["kwargs"]["timeout_seconds"], DIRECT_GEMINI_38_TIMEOUT_SECONDS
        )
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["gemini_model"], "gemini-3.8-flash")
        self.assertEqual(audit["media_resolution"], "MEDIA_RESOLUTION_HIGH")
        self.assertEqual(audit["extraction_route"], "direct_gemini")

    def test_multi_image_skips_media_resolution(self):
        captured = {}

        def fake_call(file_bytes, ext, parts, **kwargs):
            captured["kwargs"] = kwargs
            return _parsed_ok()

        finished = {
            "source_file": "stmt.pdf",
            "source_format": "pdf",
            "stockist_name": "Acme",
            "line_items": _parsed_ok()["line_items"],
            "totals": {"extra": {"extraction_method": "gemini_extraction_fallback"}},
        }
        two_parts = [
            {"inline_data": {"mime_type": "image/png", "data": "a"}},
            {"inline_data": {"mime_type": "image/png", "data": "b"}},
        ]

        with patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=two_parts,
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=fake_call,
        ), patch(
            "services.gemini_extraction_fallback._finish_gemini_result",
            return_value=finished,
        ):
            result = extract_sales_statement_routed(
                b"%PDF-1.4",
                "stmt.pdf",
                extraction_mode="gemini_all",
                direct_gemini_model="gemini-3.8-flash",
                media_resolution="MEDIA_RESOLUTION_HIGH",
            )

        self.assertEqual(captured["kwargs"]["model_name"], "gemini-3.8-flash")
        self.assertNotIn("media_resolution", captured["kwargs"])
        self.assertEqual(
            captured["kwargs"]["timeout_seconds"], DIRECT_GEMINI_38_TIMEOUT_SECONDS
        )
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["gemini_model"], "gemini-3.8-flash")
        self.assertIsNone(audit["media_resolution"])

    def test_request_timeout_helper_scopes_to_explicit_38_only(self):
        self.assertEqual(
            direct_gemini_request_timeout_seconds("gemini-3.8-flash"), 120
        )
        self.assertIsNone(direct_gemini_request_timeout_seconds(None))
        self.assertIsNone(direct_gemini_request_timeout_seconds(""))
        # Other overrides must not unlock the 120s path from the helper.
        self.assertIsNone(
            direct_gemini_request_timeout_seconds("gemini-3.5-flash-lite")
        )

    def test_no_model_override_does_not_pass_timeout_seconds(self):
        captured = {}

        def fake_call(file_bytes, ext, parts, **kwargs):
            captured["kwargs"] = kwargs
            return _parsed_ok()

        finished = {
            "source_file": "stmt.png",
            "source_format": "png",
            "stockist_name": "Acme",
            "line_items": _parsed_ok()["line_items"],
            "totals": {"extra": {"extraction_method": "gemini_extraction_fallback"}},
        }

        with patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=[
                {"inline_data": {"mime_type": "image/png", "data": "abc"}}
            ],
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=fake_call,
        ), patch(
            "services.gemini_extraction_fallback._finish_gemini_result",
            return_value=finished,
        ):
            extract_sales_statement_routed(
                PNG_HEADER,
                "stmt.png",
                extraction_mode="gemini_all",
            )

        self.assertNotIn("model_name", captured["kwargs"])
        self.assertNotIn("timeout_seconds", captured["kwargs"])

    def test_model_not_found_stays_on_requested_model(self):
        with patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=[
                {"inline_data": {"mime_type": "image/png", "data": "abc"}}
            ],
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=GeminiModelNotFoundError("gemini-3.8-flash"),
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "stmt.png",
                extraction_mode="gemini_all",
                direct_gemini_model="gemini-3.8-flash",
            )

        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["gemini_model"], "gemini-3.8-flash")
        self.assertEqual(audit["json_validation"], "gemini_model_unsupported")
        self.assertNotEqual(audit["gemini_model"], "gemini-3.5-flash-lite")

    def test_call_gemini_serializes_media_resolution_in_generation_config(self):
        from services import gemini_extraction_fallback as fallback

        captured = {}

        def fake_vertex(*, model, payload, timeout, label):
            captured["model"] = model
            captured["payload"] = payload
            captured["timeout"] = timeout

            class _Resp:
                def json(self):
                    return {"usageMetadata": {}}

            return _Resp()

        with patch(
            "app.get_current_model_config",
            return_value={
                "name": "gemini-3.5-flash-lite",
                "timeout": 60,
                "max_output_tokens": 8192,
            },
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=fake_vertex,
        ), patch(
            "services.sales_statement_extractor._extract_json_object",
            return_value=_parsed_ok(),
        ), patch(
            "services.sales_statement_extractor._gemini_response_text",
            return_value="{}",
        ):
            fallback._call_gemini(
                PNG_HEADER,
                ".png",
                [
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": "abc",
                        }
                    }
                ],
                model_name="gemini-3.8-flash",
                media_resolution="MEDIA_RESOLUTION_HIGH",
                timeout_seconds=120,
            )

        self.assertEqual(captured["model"], "gemini-3.8-flash")
        self.assertEqual(captured["timeout"], 120)
        gen = captured["payload"]["generationConfig"]
        self.assertEqual(gen["mediaResolution"], "MEDIA_RESOLUTION_HIGH")
        self.assertNotEqual(captured["model"], "gemini-3.5-flash-lite")

    def test_call_gemini_without_timeout_kwarg_keeps_model_config_timeout(self):
        from services import gemini_extraction_fallback as fallback

        captured = {}

        def fake_vertex(*, model, payload, timeout, label):
            captured["timeout"] = timeout

            class _Resp:
                def json(self):
                    return {"usageMetadata": {}}

            return _Resp()

        with patch(
            "app.get_current_model_config",
            return_value={
                "name": "gemini-3.5-flash-lite",
                "timeout": 60,
                "max_output_tokens": 8192,
            },
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=fake_vertex,
        ), patch(
            "services.sales_statement_extractor._extract_json_object",
            return_value=_parsed_ok(),
        ), patch(
            "services.sales_statement_extractor._gemini_response_text",
            return_value="{}",
        ):
            fallback._call_gemini(
                PNG_HEADER,
                ".png",
                [{"inline_data": {"mime_type": "image/png", "data": "abc"}}],
            )

        self.assertEqual(captured["timeout"], 60)

    def test_model_name_alone_does_not_raise_timeout_to_120(self):
        """Timeout must come from timeout_seconds, not inferred from model name."""
        from services import gemini_extraction_fallback as fallback

        captured = {}

        def fake_vertex(*, model, payload, timeout, label):
            captured["timeout"] = timeout
            captured["model"] = model

            class _Resp:
                def json(self):
                    return {"usageMetadata": {}}

            return _Resp()

        with patch(
            "app.get_current_model_config",
            return_value={
                "name": "gemini-3.5-flash-lite",
                "timeout": 60,
                "max_output_tokens": 8192,
            },
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=fake_vertex,
        ), patch(
            "services.sales_statement_extractor._extract_json_object",
            return_value=_parsed_ok(),
        ), patch(
            "services.sales_statement_extractor._gemini_response_text",
            return_value="{}",
        ):
            fallback._call_gemini(
                PNG_HEADER,
                ".png",
                [{"inline_data": {"mime_type": "image/png", "data": "abc"}}],
                model_name="gemini-3.8-flash",
            )

        self.assertEqual(captured["model"], "gemini-3.8-flash")
        self.assertEqual(captured["timeout"], 60)

    def test_http_options_timeout_ms_for_120_seconds(self):
        cfg = _attach_http_timeout(None, 120)
        self.assertEqual(cfg.http_options.timeout, 120000)

    def test_job_deadline_bounds_effective_timeout(self):
        from services import sales_extraction_runtime as runtime

        with patch.object(
            runtime, "sales_deadline_remaining_seconds", return_value=45.0
        ):
            self.assertEqual(runtime.sales_gemini_timeout_seconds(120), 45)
        with patch.object(
            runtime, "sales_deadline_remaining_seconds", return_value=None
        ):
            self.assertEqual(runtime.sales_gemini_timeout_seconds(120), 120)

    def test_shared_vision_call_signature_has_no_timeout_seconds(self):
        import inspect

        from services import stock_vision_table

        # Shared vision must not grow a Direct-Gemini-only timeout kwarg dependency.
        src = inspect.getsource(stock_vision_table)
        self.assertNotIn("timeout_seconds=", src)
        self.assertNotIn("DIRECT_GEMINI_38_TIMEOUT", src)

    def test_pro_column_paths_untouched_by_direct_gemini_timeout_constant(self):
        import inspect

        from services import sales_statement_extractor

        src = inspect.getsource(sales_statement_extractor)
        self.assertNotIn("DIRECT_GEMINI_38_TIMEOUT_SECONDS", src)
        self.assertNotIn("GSTL_DIRECT_GEMINI_TIMEOUT", src)

    def test_exhausted_transient_retries_do_not_call_quota_path(self):
        from services import gemini_extraction_fallback as fallback
        from services.vertex_gemini_client import GeminiProviderError

        with patch(
            "app.get_current_model_config",
            return_value={
                "name": "gemini-3.5-flash-lite",
                "timeout": 60,
                "max_output_tokens": 8192,
            },
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=GeminiProviderError(504, "Deadline expired"),
        ) as sales_vertex, patch(
            "app.call_gemini_with_quota"
        ) as quota:
            with self.assertRaises(GeminiProviderError) as ctx:
                fallback._call_gemini(
                    PNG_HEADER,
                    ".png",
                    [{"inline_data": {"mime_type": "image/png", "data": "abc"}}],
                    model_name="gemini-3.8-flash",
                    timeout_seconds=120,
                )
        self.assertEqual(ctx.exception.code, 504)
        sales_vertex.assert_called_once()
        quota.assert_not_called()

    def test_http_504_classifies_as_provider_timeout(self):
        from services.vertex_gemini_client import GeminiProviderError

        with patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=[
                {"inline_data": {"mime_type": "image/png", "data": "abc"}}
            ],
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=GeminiProviderError(504, "Deadline expired"),
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "stmt.png",
                extraction_mode="gemini_all",
                direct_gemini_model="gemini-3.8-flash",
            )
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["json_validation"], "provider_timeout")
        self.assertEqual(
            result["totals"]["extra"]["provider_http_status"], 504
        )
        self.assertFalse(
            __import__(
                "services.sales_extraction_mode", fromlist=["should_persist_extraction"]
            ).should_persist_extraction(result)
        )

    def test_malformed_success_response_is_invalid_json(self):
        from services.gemini_extraction_fallback import GeminiInvalidJsonError

        with patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=[
                {"inline_data": {"mime_type": "image/png", "data": "abc"}}
            ],
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=GeminiInvalidJsonError("not json"),
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "stmt.png",
                extraction_mode="gemini_all",
            )
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["json_validation"], "invalid_json")
        self.assertNotEqual(audit["json_validation"], "provider_timeout")

    def test_empty_success_response_is_empty_response(self):
        from services.gemini_extraction_fallback import GeminiEmptyResponseError

        with patch(
            "services.sales_extraction_mode._configured_gemini_model",
            return_value="gemini-3.5-flash-lite",
        ), patch(
            "services.gemini_extraction_fallback._enabled", return_value=True
        ), patch(
            "services.gemini_extraction_fallback._document_parts",
            return_value=[
                {"inline_data": {"mime_type": "image/png", "data": "abc"}}
            ],
        ), patch(
            "services.gemini_extraction_fallback._call_gemini",
            side_effect=GeminiEmptyResponseError("empty"),
        ):
            result = extract_sales_statement_routed(
                PNG_HEADER,
                "stmt.png",
                extraction_mode="gemini_all",
            )
        audit = result["totals"]["extra"]["extraction_route_audit"]
        self.assertEqual(audit["json_validation"], "empty_response")

    def test_sales_generate_retries_504_then_raises_without_extra_call(self):
        """sales_generate_content_via_vertex retries 5xx then raises once."""
        from services import sales_extraction_runtime as runtime
        from services.vertex_gemini_client import GeminiProviderError

        calls = {"n": 0}

        def fake_raw(*, model, payload, timeout, label):
            calls["n"] += 1
            raise GeminiProviderError(504, "Deadline expired")

        with patch.object(runtime, "GEMINI_PROVIDER_429_MAX_RETRIES", 3), patch.object(
            runtime, "check_sales_deadline"
        ), patch.object(
            runtime, "sales_deadline_remaining_seconds", return_value=1800.0
        ), patch.object(
            runtime, "wait_gemini_provider_cooldown"
        ), patch.object(
            runtime, "sales_gemini_timeout_seconds", side_effect=lambda t: int(t)
        ), patch.object(
            runtime, "gemini_call_slot"
        ) as slot, patch.object(
            runtime, "sales_sleep_respecting_deadline"
        ), patch.object(
            runtime, "note_gemini_provider_transient"
        ), patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=fake_raw,
        ), patch(
            "services.vertex_gemini_client.gemini_model_is_unavailable",
            return_value=False,
        ):
            slot.return_value.__enter__ = lambda s: None
            slot.return_value.__exit__ = lambda *a: None
            with self.assertRaises(GeminiProviderError) as ctx:
                runtime.sales_generate_content_via_vertex(
                    model="gemini-3.8-flash",
                    payload={"contents": []},
                    timeout=120,
                    label="gemini_extraction_fallback",
                )
        self.assertEqual(ctx.exception.code, 504)
        # Same budget as 429/503: max_retries attempts, then stop (no 4th call).
        self.assertEqual(calls["n"], 3)

    def test_429_still_retries_inside_sales_generate(self):
        from services import sales_extraction_runtime as runtime
        from services.vertex_gemini_client import GeminiProviderError

        calls = {"n": 0}

        def fake_raw(*, model, payload, timeout, label):
            calls["n"] += 1
            if calls["n"] < 3:
                raise GeminiProviderError(429, "RESOURCE_EXHAUSTED", retry_after_seconds=0.01)

            class _Resp:
                def json(self):
                    return {}

            return _Resp()

        with patch.object(runtime, "GEMINI_PROVIDER_429_MAX_RETRIES", 3), patch.object(
            runtime, "check_sales_deadline"
        ), patch.object(
            runtime, "sales_deadline_remaining_seconds", return_value=1800.0
        ), patch.object(
            runtime, "wait_gemini_provider_cooldown"
        ), patch.object(
            runtime, "sales_gemini_timeout_seconds", side_effect=lambda t: int(t)
        ), patch.object(
            runtime, "gemini_call_slot"
        ) as slot, patch.object(
            runtime, "note_gemini_provider_429"
        ), patch.object(
            runtime, "note_gemini_provider_success"
        ), patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=fake_raw,
        ), patch(
            "services.vertex_gemini_client.gemini_model_is_unavailable",
            return_value=False,
        ):
            slot.return_value.__enter__ = lambda s: None
            slot.return_value.__exit__ = lambda *a: None
            resp = runtime.sales_generate_content_via_vertex(
                model="gemini-3.8-flash",
                payload={"contents": []},
                timeout=60,
                label="test",
            )
        self.assertIsNotNone(resp)
        self.assertEqual(calls["n"], 3)


if __name__ == "__main__":
    unittest.main()
