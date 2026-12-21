"""Service tier, retry safety, response parsing, persistence, resubmission and
normalisation reporting for the GPT provider. Every API response is a fake."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from scripts import openai_sales_candidates as cli
from services import openai_sales_candidates as candidates
from services import openai_sales_extraction as gpt
from tests.test_openai_sales_extraction import (
    KEY, Base, Response, api_error, config, image_bytes, ok, statement,
)

FIELDS = ("opening_qty", "receipts_qty", "sales_qty", "sales_value", "closing_qty", "closing_value")


def message(text, phase=None, kind="output_text"):
    part = {"type": "output_text", "text": text} if kind == "output_text" else {"type": "refusal", "refusal": text}
    item = {"type": "message", "role": "assistant", "content": [part]}
    if phase:
        item["phase"] = phase
    return item


def rows(*lines):
    payload = statement()
    payload["line_items"] = []
    for line in lines:
        rate = line.pop("rate", None)
        row = statement(**line)["line_items"][0]
        row["extra"]["rate"] = rate
        payload["line_items"].append(row)
    return payload


class ServiceTierTests(Base):
    def test_standard_requested_and_returned_tier_recorded(self):
        outcome, post, _ = self.extract(ok())
        self.assertEqual(post.call_args.kwargs["json"]["service_tier"], "default")
        self.assertEqual(
            (outcome.requested_service_tier, outcome.returned_service_tier), ("default", "default")
        )
        self.assertEqual(config().snapshot()["service_tier"], "default")

    def test_cost_follows_returned_tier(self):
        standard, _, _ = self.extract(ok())
        for tier in ("fast", "priority"):
            faster, _, _ = self.extract(ok(service_tier=tier))
            self.assertEqual(faster.returned_service_tier, tier)
            self.assertEqual(faster.requested_service_tier, "default")
            self.assertAlmostEqual(faster.cost["total_cost"], 2 * standard.cost["total_cost"])

    def test_unknown_or_missing_tier_has_no_cost(self):
        for tier in ("flex", "scale", "auto", None):
            outcome, _, _ = self.extract(ok(service_tier=tier))
            self.assertEqual(outcome.status, "completed")
            self.assertIsNone(outcome.cost, tier)
            self.assertEqual(outcome.usage["total_tokens"], 3500)


class RetryTests(Base):
    def test_429_and_503_are_bounded(self):
        for response in (api_error(429, "rate_limit_exceeded"), api_error(503)):
            outcome, post, _ = self.extract(*[response] * 3, max_retries=2)
            self.assertEqual((post.call_count, outcome.status), (3, "failed"))

    def test_other_server_errors_are_uncertain_and_sent_once(self):
        for code in (408, 500, 501, 502, 504, 520, 522, 524):
            outcome, post, _ = self.extract(api_error(code))
            self.assertEqual((code, post.call_count, outcome.status), (code, 1, "uncertain"))

    def test_only_unestablished_connections_are_retried(self):
        refused = requests.exceptions.ConnectionError(
            MaxRetryError(None, "/", NewConnectionError(None, "refused"))
        )
        outcome, post, _ = self.extract(refused, ok())
        self.assertEqual((post.call_count, outcome.status), (2, "completed"))
        reset = requests.exceptions.ConnectionError(ProtocolError("Connection aborted."))
        for failure in (reset, requests.exceptions.ReadTimeout("t"), requests.exceptions.SSLError("s"), OSError("?")):
            outcome, post, _ = self.extract(failure)
            self.assertEqual((post.call_count, outcome.status), (1, "uncertain"), failure)

    def test_unreadable_success_is_uncertain(self):
        outcome, post, _ = self.extract(Response(200, "{cut"))
        self.assertEqual((outcome.status, outcome.failure_classification), ("uncertain", "invalid_json"))

    def test_request_id_belongs_to_the_latest_attempt(self):
        first = api_error(429, "rate_limit_exceeded", {"x-request-id": "req_old"})
        outcome, _, _ = self.extract(first, requests.exceptions.ReadTimeout("t"))
        self.assertIsNone(outcome.request_id)
        self.assertEqual(outcome.attempts[0]["request_id"], "req_old")
        self.assertEqual(outcome.client_request_id, outcome.attempts[1]["client_request_id"])
        outcome, _, _ = self.extract(first, ok())
        self.assertEqual(outcome.request_id, "req_abc")


class ParsingTests(Base):
    def answer(self, *output, **body):
        return self.extract(ok(output=list(output), **body))[0]

    def test_final_answer_selected_among_messages(self):
        good = json.dumps(statement())
        for output in (
            [message("Reading the table.", "commentary"), message(good, "final_answer")],
            [message(good, "final_answer"), message("{}", "commentary")],
            [message("Reading the table."), {"type": "reasoning"}, message(good)],
            [message(good), message("Done.")],
        ):
            outcome = self.answer(*output)
            self.assertEqual(outcome.status, "completed", output)
            self.assertEqual(outcome.candidate_json["stockist_name"], "X AGENCIES")

    def test_classifications(self):
        cases = [
            (self.answer(status="failed", error={"code": "server_error", "message": "m"}), "failed", "provider_failed"),
            (self.answer(status="incomplete", incomplete_details={"reason": "content_filter"}), "failed", "provider_incomplete"),
            (self.answer(status="in_progress"), "uncertain", "provider_incomplete"),
            (self.answer(message("no", kind="refusal")), "failed", "provider_refused"),
            (self.answer(), "failed", "empty_response"),
            (self.answer(message("Looking.", "commentary")), "failed", "empty_response"),
            (self.answer(message("Sorry, I cannot.")), "failed", "invalid_json"),
            (self.answer(message('{"a": 1}')), "failed", "schema_validation_failed"),
        ]
        for outcome, status, classification in cases:
            self.assertEqual((outcome.status, outcome.failure_classification), (status, classification))
            self.assertEqual(outcome.raw_response["id"], "resp_1")
        self.assertEqual(cases[0][0].provider_error["code"], "server_error")


class StoreBase(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "c.sqlite3"
        self.store = candidates.CandidateStore(self.db)
        self.image = self.root / "1.jpg"
        self.image.write_bytes(image_bytes())

    def new_run(self, sid="101", path=None):
        return self.store.create_run([(sid, str(path or self.image))], config())

    def process(self, run_id, *responses, **kwargs):
        post = mock.Mock(side_effect=list(responses))
        candidates.process_run(self.store, run_id, config=config(), post=post, **kwargs)
        return post

    def item(self, run_id):
        return self.store.items(run_id)[0]


class PersistenceTests(StoreBase):
    def test_request_is_recorded_before_it_is_sent(self):
        run_id = self.new_run()

        def post(url, headers, **kwargs):
            item, attempt = self.item(run_id), self.store.attempts(run_id, "101")[0]
            self.assertEqual(item["status"], "submitting")
            self.assertEqual(item["client_request_id"], headers["X-Client-Request-Id"])
            self.assertEqual(attempt["client_request_id"], headers["X-Client-Request-Id"])
            self.assertEqual(
                (attempt["model"], attempt["requested_service_tier"], attempt["source_sha256"]),
                ("gpt-6.3-astra", "default", item["source_sha256"]),
            )
            self.assertTrue(attempt["submitted_at"])
            return ok()

        candidates.process_run(self.store, run_id, config=config(), post=post)
        item = self.item(run_id)
        self.assertEqual(
            (item["status"], item["request_id"], item["returned_service_tier"]),
            ("completed", "req_abc", "default"),
        )

    def test_raw_response_saved_before_parsing(self):
        run_id = self.new_run()
        seen = {}

        def parse(body, outcome, *args):
            item = self.item(run_id)
            seen.update(raw=json.loads(item["raw_response_json"]), tokens=item["total_tokens"],
                        tier=item["returned_service_tier"], request_id=item["request_id"])
            raise ValueError("parser bug")

        with mock.patch.object(gpt, "_read_response", side_effect=parse):
            self.process(run_id, ok())
        self.assertEqual((seen["tokens"], seen["tier"], seen["request_id"]), (3500, "default", "req_abc"))
        self.assertEqual(seen["raw"]["id"], "resp_1")
        item = self.item(run_id)
        self.assertEqual((item["status"], item["failure_classification"]), ("uncertain", "processing_error"))
        self.assertTrue(item["raw_response_json"])

    def test_crash_after_submission_leaves_traceable_item(self):
        run_id = self.new_run()
        with self.assertRaises(KeyboardInterrupt):
            self.process(run_id, KeyboardInterrupt())
        item = self.item(run_id)
        self.assertEqual(item["status"], "submitting")
        self.assertTrue(item["client_request_id"] and item["submitted_at"])
        self.assertEqual(self.process(run_id).call_count, 0)

    def test_failed_save_is_never_completed(self):
        run_id = self.new_run()
        with mock.patch.object(self.store, "record", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(RuntimeError):
                self.process(run_id, ok())
        item = self.item(run_id)
        self.assertEqual((item["status"], item["failure_classification"]), ("uncertain", "persistence_failed"))
        self.assertEqual(json.loads(item["raw_response_json"])["id"], "resp_1")

    def test_nothing_is_sent_if_it_cannot_be_recorded(self):
        run_id = self.new_run()
        post = mock.Mock()
        with mock.patch.object(candidates.StoreJournal, "before_send", side_effect=sqlite3.OperationalError("ro")):
            with self.assertRaises(RuntimeError):
                candidates.process_run(self.store, run_id, config=config(), post=post)
        post.assert_not_called()

    def test_odd_usage_block_does_not_lose_the_response(self):
        run_id = self.new_run()
        self.process(run_id, ok(usage={"input_tokens": 1, "input_tokens_details": "?"}))
        item = self.item(run_id)
        self.assertEqual((item["status"], item["failure_classification"]), ("uncertain", "processing_error"))
        self.assertEqual(json.loads(item["raw_response_json"])["id"], "resp_1")

    def test_key_not_stored_even_if_echoed(self):
        run_id = self.new_run()
        self.process(run_id, api_error(401, "invalid_api_key", message=f"bad {KEY}"))
        self.assertNotIn(KEY.encode(), self.db.read_bytes())


class ResubmissionTests(StoreBase):
    def stuck(self, status):
        run_id = self.new_run()
        if status == "uncertain":
            self.process(run_id, requests.exceptions.ReadTimeout("t"))
        elif status == "submitting":
            with self.assertRaises(KeyboardInterrupt):
                self.process(run_id, KeyboardInterrupt())
        else:
            self.store.claim_next(run_id)
        self.assertEqual(self.item(run_id)["status"], status)
        return run_id

    def test_allow_resubmit_never_resends_stuck_requests(self):
        for index, status in enumerate(("processing", "submitting", "uncertain")):
            self.store = candidates.CandidateStore(self.root / f"{index}.sqlite3")
            first = self.stuck(status)
            self.assertEqual(self.process(first, allow_resubmit=True).call_count, 0, status)
            second = self.new_run()
            self.assertEqual(self.process(second, allow_resubmit=True).call_count, 0, status)
            self.assertEqual(self.item(second)["status"], "skipped_duplicate")

    def test_allow_resubmit_only_covers_completed(self):
        self.process(self.new_run(), ok())
        self.assertEqual(self.process(self.new_run()).call_count, 0)
        self.assertEqual(self.process(self.new_run(), ok(), allow_resubmit=True).call_count, 1)

    def release(self, run_id, *extra):
        return cli.main(["--db", str(self.db), "release", "--run-id", run_id, "--statement-id", "101", *extra])

    def test_release_is_explicit_audited_and_sends_nothing(self):
        run_id = self.stuck("uncertain")
        before = self.item(run_id)
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(self.release(run_id), 2)
            self.assertEqual(
                self.release(run_id, "--operator", "me", "--reason", "r", "--confirm-release", "999"), 1
            )
            self.assertIsNone(self.item(run_id)["released_at"])
            self.assertEqual(
                self.release(run_id, "--operator", "me", "--reason", "not in logs", "--confirm-release", "101"), 0
            )
        after = self.item(run_id)
        self.assertEqual((after["status"], after["client_request_id"]), ("uncertain", before["client_request_id"]))
        with self.store._db() as db:
            decision = db.execute("SELECT * FROM openai_operator_decisions").fetchone()
        self.assertEqual(
            (decision["operator"], decision["reason"], decision["previous_status"]), ("me", "not in logs", "uncertain")
        )
        self.assertEqual(self.process(run_id).call_count, 0)
        self.assertEqual(self.process(self.new_run(), ok()).call_count, 1)

    def test_release_refuses_a_request_that_may_be_running(self):
        run_id = self.stuck("submitting")
        with self.assertRaisesRegex(ValueError, "still be running"):
            # Even a caller asking for no wait is held to the run's timeout.
            self.store.release(run_id, "101", operator="me", reason="r", confirm="101", min_age_seconds=0)


class DiagnosticsTests(Base):
    """The report on what the shared normaliser does, with the figure restore off."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(gpt, "_restore_model_figures", lambda source, statement: None)
        patch.start()
        self.addCleanup(patch.stop)

    def report(self, payload):
        outcome, _, _ = self.extract(ok(payload))
        self.assertEqual(outcome.candidate_json, payload, "model JSON must be untouched")
        self.assertNotIn(gpt._ROW_MARKER, json.dumps(outcome.statement))
        return outcome, outcome.diagnostics

    def test_marker_does_not_change_normalisation(self):
        from services.gemini_extraction_fallback import _finish_gemini_result

        payload = rows(
            dict(product_name="CYSTONE A TAB", sales_value=500, closing_value=None, rate=50),
            dict(product_name="TOTAL"),
        )
        plain = _finish_gemini_result(json.loads(json.dumps(payload)), "s.jpg", ".jpg")
        outcome, _ = self.report(payload)
        outcome.statement["totals"]["extra"]["extraction_method"] = "gemini_extraction_fallback"
        self.assertEqual(outcome.statement, plain)

    def test_dropped_rows(self):
        names = ["LIV 52 TAB", "HIMALAYA ZEAL LIV SYP", "TOTAL", "LIV 52 TAB"]
        _, report = self.report(rows(*[dict(product_name=n) for n in names]))
        self.assertEqual((report["source_rows"], report["retained_rows"], report["dropped_rows"]), (4, 2, 2))
        self.assertEqual([r["retained"] for r in report["rows"]], [True, False, False, True])
        self.assertEqual(report["rows"][1]["original_product_name"], "HIMALAYA ZEAL LIV SYP")
        self.assertTrue(report["rows"][1]["drop_reason"])
        self.assertIn("row_dropped_as_heading", report["flags"])
        self.assertTrue(report["needs_review"])

    def test_null_and_zero_stay_distinct(self):
        blank = dict(product_name="CYSTONE A TAB", **dict.fromkeys(FIELDS))
        zero = dict(product_name="CYSTONE B TAB", **dict.fromkeys(FIELDS, 0))
        outcome, report = self.report(rows(blank, zero))
        raw = outcome.candidate_json["line_items"]
        self.assertEqual([raw[0][f] for f in FIELDS], [None] * 6)
        self.assertEqual([raw[1][f] for f in FIELDS], [0] * 6)
        changes = {c["field"]: c for c in report["rows"][0]["changes"]}
        self.assertEqual(changes["opening_qty"]["change"], "null_to_zero")
        self.assertEqual((changes["opening_qty"]["original"], changes["opening_qty"]["normalised"]), (None, 0.0))
        self.assertIn("null_to_zero", report["flags"])

    def test_values_moved_between_columns(self):
        lines = [
            dict(product_name=f"CYSTONE {letter} TAB", opening_qty=q + 2, receipts_qty=0, sales_qty=2,
                 closing_qty=q, sales_value=q * r, rate=r)
            for letter, q, r in (("A", 10, 50), ("B", 12, 40), ("C", 7, 30), ("D", 9, 20))
        ]
        _, report = self.report(rows(*lines))
        change = next(c for c in report["rows"][0]["changes"] if c["field"] == "sales_value")
        self.assertEqual((change["change"], change["original"], change["normalised"]), ("value_moved", 500, None))
        self.assertIn("closing_value", change["reason"])
        self.assertIn("total_created", report["flags"])

    def test_money_cleared_total_removed_and_names_swapped(self):
        payload = rows(dict(product_name="CYSTONE A TAB"))
        payload["totals"].update(sales_value=12345.5, closing_value=999.0)
        payload.update(stockist_name="ABC PHARMA LTD", company_name="XYZ AGENCIES")
        _, report = self.report(payload)
        self.assertIn("printed_total_removed", report["flags"])
        self.assertIn("identity_swapped", report["flags"])
        lines = [
            dict(product_name=f"CYSTONE {letter} TAB", opening_qty=q + 89, receipts_qty=0, sales_qty=q,
                 closing_qty=89, sales_value=q)
            for letter, q in (("A", 2551), ("B", 120), ("C", 75), ("D", 40))
        ]
        payload = rows(*lines)
        payload["report_title"] = "SALES AND STOCK"
        _, report = self.report(payload)
        self.assertIn("money_cleared", report["flags"])


class IsolationTests(StoreBase):
    def test_only_the_candidate_database_is_opened(self):
        opened = []
        real = sqlite3.connect

        def connect(target, *args, **kwargs):
            opened.append(Path(target))
            return real(target, *args, **kwargs)

        with mock.patch.object(sqlite3, "connect", side_effect=connect):
            self.process(self.new_run(), ok())
        self.assertTrue(opened)
        self.assertEqual(set(opened), {self.db})
        self.assertEqual(self.image.read_bytes(), image_bytes())


if __name__ == "__main__":
    unittest.main()
