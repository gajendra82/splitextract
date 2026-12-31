"""Publisher-model 404s must not be retried. Successful Pro calls stay on Pro."""

import io
import json
import os
import threading
import unittest
from unittest.mock import patch

from services.sales_extraction_runtime import (
    reset_gemini_provider_cooldown_state_for_tests,
    sales_generate_content_via_vertex,
)
from services.sales_statement_extractor import (
    _columnwise_grid_reread,
    _grid_columnwise_read_once,
    _recover_value_scale_total_row_vision,
    _ssa_oric_columnwise_consensus_reads,
    _ssa_oric_columnwise_read_once,
    _ssa_oric_columnwise_vision_call,
    extract_sales_statement,
)
from services.stock_image_vision import invoke_stock_gemini
from services.vertex_gemini_client import (
    GeminiProviderError,
    _log_vertex_call_diag,
    clear_gemini_model_unavailable,
    gemini_model_is_unavailable,
    sdk_response_to_rest_dict,
)
from tests.gemini_offline import _ORIGINALS as _GEMINI_ORIGINALS


def _publisher_404(model="gemini-2.5-pro"):
    class _Err(Exception):
        def __init__(self):
            self.code = 404
            self.message = (
                "Publisher model `projects/split-extract/locations/global/"
                f"publishers/google/models/{model}` was not found or your "
                "project does not have access to it."
            )
            super().__init__(f"404 NOT_FOUND. {self.message}")

    return _Err()


def _json_response(body):
    text = json.dumps(body)

    class _Resp:
        def json(self):
            return {
                "candidates": [
                    {"content": {"parts": [{"text": text}]}}
                ]
            }

    return _Resp()


def _balanced_body(names):
    n = len(names)
    return {
        "names": names,
        "packs": ["10s"] * n,
        "opening": [1] * n,
        "receipt": [1] * n,
        "issue": [1] * n,
        "closing": [1] * n,
        "total_row": [n, n, n, n],
    }


class GeminiModelNotFoundRetryTests(unittest.TestCase):
    def setUp(self):
        clear_gemini_model_unavailable()
        reset_gemini_provider_cooldown_state_for_tests()
        self._env = patch.dict(
            os.environ,
            {
                "ORIC_COLUMNWISE_VISION_MODEL": "gemini-2.5-pro",
                "TOTAL_ROW_VISION_MODEL": "gemini-2.5-pro",
                "VISION_MODEL": "gemini-3.5-flash-lite",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        clear_gemini_model_unavailable()
        reset_gemini_provider_cooldown_state_for_tests()

    def test_model_not_found_404_makes_one_http_attempt(self):
        calls = []

        def _raw(**kwargs):
            calls.append(kwargs.get("model"))
            raise _publisher_404()

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw,
        ):
            got = _ssa_oric_columnwise_read_once(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertIsNone(got)
        self.assertEqual(calls, ["gemini-2.5-pro"])
        self.assertTrue(gemini_model_is_unavailable("gemini-2.5-pro"))

    def test_404_does_not_trigger_another_consensus_read(self):
        reads = []
        real = _ssa_oric_columnwise_read_once

        def _wrapped(file_bytes, **kwargs):
            reads.append(file_bytes)
            return real(file_bytes, **kwargs)

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=lambda **kwargs: (_ for _ in ()).throw(_publisher_404()),
        ), patch(
            "services.sales_statement_extractor._ssa_oric_columnwise_read_once",
            side_effect=_wrapped,
        ):
            got = _ssa_oric_columnwise_consensus_reads(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertEqual(got, [])
        self.assertEqual(len(reads), 2)

    def test_404_does_not_resend_full_page_or_remaining_slices(self):
        seen = []
        real = _ssa_oric_columnwise_consensus_reads

        def _wrapped(file_bytes, **kwargs):
            seen.append(file_bytes)
            return real(file_bytes, **kwargs)

        http = []

        def _raw(**kwargs):
            http.append(kwargs.get("model"))
            raise _publisher_404()

        with patch(
            "services.sales_statement_extractor._ssa_oric_columnwise_slice_jpegs",
            return_value=[b"slice-a", b"slice-b", b"slice-c"],
        ), patch(
            "services.sales_statement_extractor._ssa_oric_columnwise_consensus_reads",
            side_effect=_wrapped,
        ), patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw,
        ):
            got = _ssa_oric_columnwise_vision_call(
                b"FULLPAGE", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertIsNone(got)
        self.assertEqual(seen, [b"slice-a"])
        self.assertNotIn(b"FULLPAGE", seen)
        self.assertNotIn(b"slice-b", seen)
        self.assertLessEqual(len(http), 2)
        self.assertGreaterEqual(len(http), 1)

    def test_404_grid_reread_keeps_the_original_rows(self):
        seen = []
        real = _ssa_oric_columnwise_consensus_reads

        def _wrapped(file_bytes, **kwargs):
            seen.append(file_bytes)
            return real(file_bytes, **kwargs)

        items = [
            {
                "product_name": f"P{i}",
                "opening_qty": 10.0,
                "receipts_qty": 0.0,
                "sales_qty": 50.0,
                "closing_qty": 10.0,
            }
            for i in range(16)
        ]
        result = {
            "line_items": items,
            "totals": {
                "extra": {
                    "extraction_method": "vision_table",
                    "stock_reconciliation_fail_count": 4,
                }
            },
        }
        with patch(
            "services.sales_statement_extractor._grid_columnwise_slices",
            return_value=[b"g0", b"g1", b"g2", b"g3"],
        ), patch(
            "services.sales_statement_extractor._ssa_oric_columnwise_consensus_reads",
            side_effect=_wrapped,
        ), patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=lambda **kwargs: (_ for _ in ()).throw(_publisher_404()),
        ):
            out = _columnwise_grid_reread(result, b"photo", "tall.jpg", ".jpg")
        self.assertIs(out, result)
        self.assertEqual(out["line_items"][0]["sales_qty"], 50.0)
        self.assertNotIn("grid_columnwise_reread", out["totals"]["extra"])
        self.assertEqual(seen, [b"g0"])

    def test_transient_and_other_404_still_retry(self):
        calls = {"n": 0}

        def _raw(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                err = Exception("Requested entity was not found")
                err.code = 404
                raise err
            return _json_response(_balanced_body([f"Item {i}" for i in range(5)]))

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw,
        ), patch("services.sales_statement_extractor.time.sleep"):
            got = _ssa_oric_columnwise_read_once(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertEqual(calls["n"], 2)
        self.assertIsNotNone(got)
        self.assertFalse(gemini_model_is_unavailable("gemini-2.5-pro"))

        reset_gemini_provider_cooldown_state_for_tests()
        provider = {"n": 0}

        def _raw_503(**kwargs):
            provider["n"] += 1
            if provider["n"] == 1:
                raise GeminiProviderError(503, "unavailable")
            return _json_response({})

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw_503,
        ), patch(
            "services.sales_extraction_runtime.sales_sleep_respecting_deadline"
        ):
            sales_generate_content_via_vertex(
                model="gemini-3.5-flash-lite",
                payload={"contents": [{"role": "user", "parts": [{"text": "x"}]}]},
                timeout=30,
                label="stock_image_gemini",
            )
        self.assertEqual(provider["n"], 2)

    def test_successful_consensus_still_uses_two_reads_and_a_third_on_disagreement(self):
        names = [f"Item {i}" for i in range(5)]
        agreed = {"n": 0}
        lock = threading.Lock()

        def _raw_agree(**kwargs):
            with lock:
                agreed["n"] += 1
            self.assertEqual(kwargs.get("model"), "gemini-2.5-pro")
            self.assertEqual(kwargs.get("label"), "ssa_oric_columnwise")
            return _json_response(_balanced_body(names))

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw_agree,
        ):
            got = _ssa_oric_columnwise_consensus_reads(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertEqual(agreed["n"], 2)
        self.assertEqual(len(got), 2)
        self.assertEqual(len(got[0]["line_items"]), 5)

        clear_gemini_model_unavailable()
        split = {"n": 0}

        def _raw_split(**kwargs):
            with lock:
                split["n"] += 1
                n = split["n"]
            self.assertEqual(kwargs.get("model"), "gemini-2.5-pro")
            label = "A" if n % 2 else "B"
            rows = [f"{label} {i}" for i in range(5)]
            return _json_response(_balanced_body(rows))

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw_split,
        ):
            got = _ssa_oric_columnwise_consensus_reads(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertEqual(split["n"], 3)
        self.assertGreaterEqual(len(got), 2)

    def test_grid_columnwise_and_total_row_still_request_pro(self):
        seen = []

        def _raw(**kwargs):
            seen.append((kwargs.get("model"), kwargs.get("label")))
            return _json_response({"names": []})

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw,
        ):
            _grid_columnwise_read_once(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertEqual(seen, [("gemini-2.5-pro", "grid_columnwise")])

        seen.clear()

        def _raw_total(**kwargs):
            seen.append((kwargs.get("model"), kwargs.get("label")))
            return _json_response(
                {"column_headings": ["Op"], "total_row": None}
            )

        result = {
            "line_items": [
                {
                    "product_name": "A",
                    "opening_qty": 1,
                    "receipts_qty": 0,
                    "sales_qty": 1,
                    "closing_qty": 0,
                },
                {
                    "product_name": "B",
                    "opening_qty": 2,
                    "receipts_qty": 0,
                    "sales_qty": 1,
                    "closing_qty": 1,
                },
                {
                    "product_name": "C",
                    "opening_qty": 3,
                    "receipts_qty": 0,
                    "sales_qty": 1,
                    "closing_qty": 2,
                },
            ],
            "totals": {
                "extra": {
                    "qty_only": True,
                    "extraction_method": "vision_table",
                }
            },
        }
        with patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=_raw_total,
        ):
            out = _recover_value_scale_total_row_vision(
                result, b"photo", "tall.jpg", ".jpg"
            )
        self.assertEqual(
            seen, [("gemini-2.5-pro", "value_scale_total_row_vision")]
        )
        self.assertIsNone(out["totals"].get("sales_value"))

    def test_flash_lite_path_is_not_blocked_by_a_pro_404(self):
        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=lambda **kwargs: (_ for _ in ()).throw(_publisher_404()),
        ):
            _ssa_oric_columnwise_read_once(
                b"photo", filename="tall.jpg", mime="image/jpeg"
            )
        self.assertTrue(gemini_model_is_unavailable("gemini-2.5-pro"))
        seen = []

        def _raw(**kwargs):
            seen.append(kwargs.get("model"))
            return _json_response({})

        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw,
        ):
            invoke_stock_gemini(
                {"contents": [{"role": "user", "parts": [{"text": "x"}]}]}
            )
        self.assertEqual(seen, ["gemini-3.5-flash-lite"])
        self.assertFalse(gemini_model_is_unavailable("gemini-3.5-flash-lite"))

    def test_spreadsheet_and_txt_make_no_gemini_call(self):
        calls = []

        def _raw(**kwargs):
            calls.append(kwargs.get("model"))
            raise AssertionError("gemini was called")

        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.append(["Item", "Opening", "Receipt", "Sales", "Closing"])
        sheet.append(["Abana", 1, 0, 0, 1])
        buf = io.BytesIO()
        book.save(buf)
        txt = (
            "Item Opening Receipt Sales Closing\n"
            "Abana 1 0 0 1\n"
        ).encode("utf-8")
        with patch(
            "services.vertex_gemini_client.generate_content_via_vertex",
            side_effect=_raw,
        ), patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=_raw,
        ):
            extract_sales_statement(txt, "statement.txt")
            extract_sales_statement(buf.getvalue(), "statement.xlsx")
        self.assertEqual(calls, [])

    def test_successful_vertex_diag_logs_tokens_not_prompt_text(self):
        secret = "CUSTOMER_ROW_BONNISAN_SECRET"
        usage = type(
            "Usage",
            (),
            {
                "prompt_token_count": 120,
                "candidates_token_count": 40,
                "response_token_count": 0,
                "thoughts_token_count": 15,
            },
        )()
        response = type(
            "Resp",
            (),
            {"text": "{}", "candidates": [], "usage_metadata": usage},
        )()
        counted = sdk_response_to_rest_dict(response)["usageMetadata"]
        self.assertEqual(counted["promptTokenCount"], 120)
        self.assertEqual(counted["candidatesTokenCount"], 40)
        self.assertEqual(counted["thoughtsTokenCount"], 15)

        with self.assertLogs("services.vertex_gemini_client", level="INFO") as logs:
            _log_vertex_call_diag(
                label="ssa_oric_columnwise",
                model="gemini-2.5-pro",
                attempt=1,
                http_status=200,
                duration_ms=12.5,
                payload_stats={
                    "mime_type": "image/jpeg",
                    "image_bytes": 10,
                    "prompt_chars": len(secret),
                },
                api_version="v1beta1",
                usage={
                    "prompt_token_count": 120,
                    "candidates_token_count": 40,
                    "thoughts_token_count": 15,
                },
            )
        line = "\n".join(logs.output)
        self.assertIn('"model": "gemini-2.5-pro"', line)
        self.assertIn('"label": "ssa_oric_columnwise"', line)
        self.assertIn('"prompt_token_count": 120', line)
        self.assertIn('"candidates_token_count": 40', line)
        self.assertIn('"thoughts_token_count": 15', line)
        self.assertIn('"http_status": 200', line)
        self.assertNotIn(secret, line)

        class _Client:
            class models:
                @staticmethod
                def generate_content(**kwargs):
                    return response

        # The offline guard replaces the leaf. Call the saved original so this
        # checks the success-path log without a live Vertex request.
        original = _GEMINI_ORIGINALS[
            "services.vertex_gemini_client.generate_content_via_vertex"
        ]
        with patch(
            "services.vertex_gemini_client.get_vertex_gemini_client",
            return_value=_Client(),
        ), self.assertLogs("services.vertex_gemini_client", level="INFO") as logs:
            original(
                model="gemini-2.5-pro",
                payload={
                    "contents": [
                        {"role": "user", "parts": [{"text": secret}]}
                    ]
                },
                timeout=30,
                label="value_scale_total_row_vision",
            )
        line = "\n".join(logs.output)
        self.assertIn("value_scale_total_row_vision", line)
        self.assertIn("thoughts_token_count", line)
        self.assertNotIn(secret, line)


if __name__ == "__main__":
    unittest.main()
