"""GPT provider and candidate store. Every API response is a local fake."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
from PIL import Image

from services import openai_sales_candidates as candidates
from services import openai_sales_extraction as gpt

KEY = "sk-test-SECRETSECRETSECRET"


def config(**overrides):
    values = dict(
        enabled=True, model="gpt-6.3-astra", timeout_seconds=180, max_retries=3,
        max_concurrent_requests=1, max_output_tokens=32000, reasoning_effort="medium",
        image_detail="high", api_key=KEY,
    )
    values.update(overrides)
    return gpt.OpenAISalesConfig(**values)


def image_bytes(fmt="JPEG", colour="white"):
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(buffer, format=fmt)
    return buffer.getvalue()


def pdf_bytes(pages=6):
    import fitz

    document = fitz.open()
    for _ in range(pages):
        document.new_page()
    data = document.tobytes()
    document.close()
    return data


def statement(**line):
    item = {
        "product_code": None, "product_name": "LIV 52 TAB", "packing": "60S",
        "opening_qty": 10, "receipts_qty": None, "sales_qty": 2, "sales_value": None,
        "closing_qty": 8, "closing_value": None,
        "extra": dict.fromkeys(gpt.STATEMENT_SCHEMA["properties"]["line_items"]["items"]["properties"]["extra"]["properties"]),
    }
    item.update(line)
    return {
        "stockist_name": "X AGENCIES", "stockist_address": None, "company_name": None,
        "period_from": "2026-11-01", "period_to": "2026-11-30", "report_title": None,
        "line_items": [item],
        "totals": {"sales_value": None, "closing_value": None,
                   "extra": {"opening_value": None, "purchase_value": None}},
    }


class Response:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = {"x-request-id": "req_abc", **(headers or {})}
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


def ok(payload=None, text=None, **body):
    text = json.dumps(payload or statement()) if text is None else text
    response = {
        "id": "resp_1", "model": "gpt-6.3-astra", "status": "completed", "service_tier": "default",
        "output": [{"type": "reasoning"},
                   {"type": "message", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 3000, "input_tokens_details": {"cached_tokens": 1000},
                  "output_tokens": 500, "output_tokens_details": {"reasoning_tokens": 200},
                  "total_tokens": 3500},
    }
    response.update(body)
    return Response(200, response)


def api_error(status, code=None, headers=None, message="boom"):
    return Response(status, {"error": {"type": "x", "code": code, "message": message}}, headers)


class Base(unittest.TestCase):
    def setUp(self):
        # A test that forgets to pass a fake must never reach the network.
        guard = mock.patch.object(gpt.requests, "post", side_effect=AssertionError("live call"))
        guard.start()
        self.addCleanup(guard.stop)

    def extract(self, *responses, data=None, name="s.jpg", **cfg):
        post = mock.Mock(side_effect=list(responses))
        sleeps = []
        outcome = gpt.run_extraction(
            data or image_bytes(), name, config=config(**cfg), post=post, sleep=sleeps.append
        )
        return outcome, post, sleeps


class ConfigTests(Base):
    def test_disabled_by_default_and_nothing_sent(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            loaded = gpt.load_config()
        self.assertFalse(loaded.enabled)
        self.assertEqual(loaded.model, "gpt-6.3-astra")
        self.assertEqual(
            (loaded.timeout_seconds, loaded.max_retries, loaded.max_concurrent_requests), (180, 3, 1)
        )
        post = mock.Mock()
        outcome = gpt.run_extraction(image_bytes(), "s.jpg", config=loaded, post=post)
        self.assertEqual(outcome.failure_classification, "provider_disabled")
        post.assert_not_called()

    def test_missing_key(self):
        outcome, post, _ = self.extract(api_key="")
        self.assertEqual(outcome.failure_classification, "provider_not_configured")
        post.assert_not_called()

    def test_key_never_in_repr_or_snapshot(self):
        self.assertNotIn(KEY, repr(config()))
        self.assertNotIn(KEY, json.dumps(config().snapshot()))


class RequestTests(Base):
    def test_image_request_and_structured_output(self):
        outcome, post, _ = self.extract(ok())
        self.assertEqual(outcome.status, "completed")
        url = post.call_args.args[0]
        kwargs = post.call_args.kwargs
        self.assertEqual(url, "https://api.openai.com/v1/responses")
        self.assertFalse(kwargs["allow_redirects"])
        payload = kwargs["json"]
        self.assertEqual(payload["model"], "gpt-6.3-astra")
        self.assertFalse(payload["store"])
        fmt = payload["text"]["format"]
        self.assertEqual((fmt["type"], fmt["strict"]), ("json_schema", True))
        content = payload["input"][0]["content"]
        self.assertEqual([c["type"] for c in content], ["input_text", "input_image"])
        self.assertTrue(content[1]["image_url"].startswith("data:image/jpeg;base64,"))

    def test_tiff_is_sent_as_png(self):
        _, post, _ = self.extract(ok(), data=image_bytes("TIFF"), name="s.tif")
        part = post.call_args.kwargs["json"]["input"][0]["content"][1]
        self.assertTrue(part["image_url"].startswith("data:image/png;base64,"))

    def test_pdf_sent_whole(self):
        outcome, post, _ = self.extract(ok(), data=pdf_bytes(6), name="s.pdf")
        part = post.call_args.kwargs["json"]["input"][0]["content"][1]
        self.assertEqual(part["type"], "input_file")
        self.assertTrue(part["file_data"].startswith("data:application/pdf;base64,"))
        self.assertEqual(outcome.page_count, 6)

    def test_unsupported_file(self):
        outcome, post, _ = self.extract(data=b"plain text", name="s.txt")
        self.assertEqual(outcome.failure_classification, "unsupported_file")
        post.assert_not_called()

    def test_schema_is_strict_and_matches_existing_prompt(self):
        def walk(node):
            if "properties" in node:
                self.assertEqual(node["required"], list(node["properties"]))
                self.assertFalse(node["additionalProperties"])
                for child in node["properties"].values():
                    walk(child)
            if "items" in node:
                walk(node["items"])

        walk(gpt.STATEMENT_SCHEMA)
        prompt = gpt._prompt()
        line = gpt.STATEMENT_SCHEMA["properties"]["line_items"]["items"]["properties"]
        for key in [*gpt.STATEMENT_SCHEMA["properties"], *line]:
            self.assertIn(f'"{key}"', prompt)


class ResponseTests(Base):
    def test_missing_values_stay_null_in_model_json(self):
        outcome, _, _ = self.extract(ok())
        self.assertIsNone(outcome.candidate_json["line_items"][0]["receipts_qty"])
        self.assertIsNone(outcome.candidate_json["totals"]["sales_value"])
        self.assertIsNone(outcome.statement["totals"]["sales_value"])
        self.assertEqual(
            outcome.statement["totals"]["extra"]["extraction_method"], "openai_sales_extraction"
        )

    def test_failures_are_classified_and_not_retried(self):
        missing_field = statement()
        del missing_field["stockist_name"]
        empty_rows = statement()
        empty_rows["line_items"] = []
        cases = [
            (ok(text="{oops"), "invalid_json"),
            (ok(text=""), "empty_response"),
            (ok(status="incomplete", incomplete_details={"reason": "max_output_tokens"}), "provider_incomplete"),
            (ok(missing_field), "schema_validation_failed"),
            (ok(statement(opening_qty="ten")), "schema_validation_failed"),
            (ok(empty_rows), "extraction_quality_failed"),
        ]
        for response, expected in cases:
            outcome, post, _ = self.extract(response)
            self.assertEqual((outcome.status, outcome.failure_classification), ("failed", expected))
            self.assertEqual(post.call_count, 1)
            self.assertEqual(outcome.request_id, "req_abc")
            self.assertIsNotNone(outcome.cost, "billed response must keep its cost")

    def test_429_retries_then_succeeds(self):
        outcome, post, sleeps = self.extract(
            api_error(429, "rate_limit_exceeded", {"Retry-After": "7"}), ok()
        )
        self.assertEqual((outcome.status, outcome.retry_count, post.call_count), ("completed", 1, 2))
        self.assertEqual(sleeps, [7.0])
        self.assertIsNone(outcome.provider_error)

    def test_quota_429_not_retried(self):
        outcome, post, _ = self.extract(api_error(429, "insufficient_quota"))
        self.assertEqual(outcome.failure_classification, "provider_rate_limited")
        self.assertEqual(post.call_count, 1)

    def test_5xx_retry_exhaustion(self):
        outcome, post, _ = self.extract(*[api_error(503) for _ in range(4)])
        self.assertEqual(outcome.failure_classification, "provider_unavailable")
        self.assertEqual((post.call_count, outcome.retry_count), (4, 3))
        self.assertEqual([a["request_id"] for a in outcome.attempts], ["req_abc"] * 4)

    def test_uncertain_outcomes_are_never_resent(self):
        for failure, expected in [
            (requests.exceptions.ReadTimeout("t"), "provider_timeout"),
            (requests.exceptions.ConnectionError("reset"), "provider_unavailable"),
            (api_error(504), "provider_timeout"),
        ]:
            outcome, post, _ = self.extract(failure)
            self.assertEqual((outcome.status, outcome.failure_classification), ("uncertain", expected))
            self.assertEqual(post.call_count, 1)

    def test_connect_timeout_is_safe_to_retry(self):
        outcome, post, _ = self.extract(requests.exceptions.ConnectTimeout("c"), ok())
        self.assertEqual((outcome.status, post.call_count), ("completed", 2))

    def test_key_redacted_from_errors(self):
        outcome, _, _ = self.extract(api_error(401, "invalid_api_key", message=f"bad key {KEY}"))
        self.assertEqual(outcome.failure_classification, "provider_rejected")
        self.assertNotIn(KEY, json.dumps(outcome.provider_error))


class CostTests(Base):
    def test_usage_and_cost(self):
        outcome, _, _ = self.extract(ok())
        self.assertEqual(outcome.usage["total_tokens"], 3500)
        self.assertEqual(outcome.usage["reasoning_tokens"], 200)
        # 2000 x $8 + 1000 x $0.40 + 500 x $40, per million.
        self.assertAlmostEqual(outcome.cost["total_cost"], 0.016 + 0.0004 + 0.02)

    def test_long_context_tier_and_unknowns(self):
        cost = gpt.compute_cost("gpt-6.3-astra", {"input_tokens": 300000, "output_tokens": 0}, "default")
        self.assertEqual(cost["context_band"], "long_context")
        self.assertAlmostEqual(cost["total_cost"], 4.8)
        self.assertIsNone(gpt.compute_cost("gpt-6.3-astra", None, "default"))
        self.assertIsNone(gpt.compute_cost("other-model", {"input_tokens": 1, "output_tokens": 1}, "default"))


class CandidateStoreTests(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = candidates.CandidateStore(self.root / "c.sqlite3")

    def source(self, name, colour="white"):
        path = self.root / name
        path.write_bytes(image_bytes(colour=colour))
        return str(path)

    def test_only_selected_items_processed_and_sources_untouched(self):
        one, two = self.source("1.jpg"), self.source("2.jpg", "black")
        self.source("unselected.jpg", "red")
        before = Path(one).read_bytes()
        run_id = self.store.create_run([("101", one), ("102", two)], config())
        post = mock.Mock(side_effect=[ok(), ok(text="")])
        summary = candidates.process_run(self.store, run_id, config=config(), post=post)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(summary["status_counts"], {"completed": 1, "failed": 1})
        self.assertEqual(summary["label"], candidates.NOT_PROMOTED_LABEL)
        self.assertEqual(summary["total_tokens"], 7000)
        self.assertEqual(Path(one).read_bytes(), before)
        row = self.store.items(run_id)[0]
        self.assertEqual((row["provider"], row["model"], row["request_id"]),
                         ("openai", "gpt-6.3-astra", "req_abc"))
        self.assertNotIn(KEY.encode(), (self.root / "c.sqlite3").read_bytes())

    def test_duplicate_submission_blocked_across_runs(self):
        path = self.source("1.jpg")
        first = self.store.create_run([("101", path)], config())
        candidates.process_run(
            self.store, first, config=config(),
            post=mock.Mock(side_effect=requests.exceptions.ReadTimeout("t")),
        )
        second = self.store.create_run([("101", path)], config())
        post = mock.Mock()
        summary = candidates.process_run(self.store, second, config=config(), post=post)
        post.assert_not_called()
        self.assertEqual(summary["status_counts"], {"skipped_duplicate": 1})
        self.assertEqual(self.store.summary(first)["status_counts"], {"uncertain": 1})
        self.assertEqual(self.store.summary(first)["items_without_cost"], 1)

    def test_rerun_of_finished_run_sends_nothing(self):
        run_id = self.store.create_run([("101", self.source("1.jpg"))], config())
        candidates.process_run(self.store, run_id, config=config(), post=mock.Mock(side_effect=[ok()]))
        post = mock.Mock()
        candidates.process_run(self.store, run_id, config=config(), post=post)
        post.assert_not_called()

    def test_selection_limits(self):
        path = self.source("1.jpg")
        for rows in ([], [("1", path), ("1", path)], [(str(i), path) for i in range(21)]):
            with self.assertRaises(ValueError):
                self.store.create_run(rows, config())

    def test_disabled_run_claims_nothing(self):
        run_id = self.store.create_run([("101", self.source("1.jpg"))], config(enabled=False))
        with self.assertRaises(RuntimeError):
            candidates.process_run(self.store, run_id, config=config(enabled=False))
        self.assertEqual(self.store.summary(run_id)["status_counts"], {"pending": 1})

    def test_run_created_while_disabled_runs_once_enabled(self):
        run_id = self.store.create_run([("101", self.source("1.jpg"))], config(enabled=False))
        summary = candidates.process_run(
            self.store, run_id, config=config(), post=mock.Mock(side_effect=[ok()])
        )
        self.assertEqual(summary["status_counts"], {"completed": 1})

    def test_changed_source_file_is_not_sent(self):
        path = self.source("1.jpg")
        run_id = self.store.create_run([("101", path)], config())
        self.source("1.jpg", "black")
        post = mock.Mock()
        candidates.process_run(self.store, run_id, config=config(), post=post)
        post.assert_not_called()


class IsolationTests(unittest.TestCase):
    def test_no_existing_module_imports_the_new_provider(self):
        root = Path(__file__).resolve().parent.parent
        files = [root / "app.py", *(root / "services").glob("*.py")]
        for path in files:
            if not path.name.startswith("openai_sales"):
                self.assertNotIn("openai_sales", path.read_text(encoding="utf-8", errors="ignore"), path.name)


if __name__ == "__main__":
    unittest.main()
