"""Stranded items: what is recovered, and that nothing is sent twice."""

import sqlite3
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import openai_sales_api as api
from services import openai_sales_candidates as candidates
from tests.test_openai_sales_api import ApiCase, environment
from tests.test_openai_sales_extraction import api_error, config, ok
from tests.test_openai_sales_hardening import StoreBase

LIMITS = {"claim_stale_seconds": 300, "send_margin_seconds": 120}


def later(seconds=3600):
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


class StoreRecoveryTests(StoreBase):
    def claim(self):
        run_id = self.new_run()
        return run_id, self.store.claim_next(run_id)["claim_token"]

    def test_fresh_claim_is_left_alone(self):
        run_id, _ = self.claim()
        self.assertEqual(self.store.recover_stale(run_id, **LIMITS), [])
        self.assertEqual(self.item(run_id)["status"], "processing")

    def test_never_sent_goes_back_to_pending_and_old_owner_cannot_send(self):
        run_id, token = self.claim()
        self.assertEqual(self.store.recover_stale(run_id, now=later(), **LIMITS), [("101", "pending")])
        stale = self.store.journal(run_id, "101", token)
        with self.assertRaises(candidates.ClaimLost):
            stale.before_send(1, "old")
        new = self.store.claim_next(run_id)["claim_token"]
        with self.assertRaises(candidates.ClaimLost):  # still refused once reclaimed
            stale.before_send(1, "old")
        self.assertEqual(self.store.attempts(run_id, "101"), [])
        self.store.journal(run_id, "101", new).before_send(1, "new")
        self.assertEqual(len(self.store.attempts(run_id, "101")), 1)

    def test_stale_owner_cannot_overwrite_a_result(self):
        run_id, token = self.claim()
        self.store.recover_stale(run_id, now=later(), **LIMITS)
        self.store.mark_unsaved(run_id, "101", "late", token)
        self.assertEqual(self.item(run_id)["status"], "pending")

    def test_sent_item_becomes_uncertain_and_is_never_resent(self):
        for sent_status in ("submitting", "processing"):
            self.store = candidates.CandidateStore(self.root / f"{sent_status}.sqlite3")
            run_id, token = self.claim()
            journal = self.store.journal(run_id, "101", token)
            journal.before_send(1, "c1")
            if sent_status == "processing":
                journal.after_response(1, 429, "req_1", "{}", None, None)
            before = self.item(run_id)
            self.assertEqual(self.store.recover_stale(run_id, now=later(60), **LIMITS), [])
            self.assertEqual(self.store.recover_stale(run_id, now=later(), **LIMITS), [("101", "uncertain")])
            after = self.item(run_id)
            for column in ("client_request_id", "request_id", "submitted_at", "retry_count"):
                self.assertEqual(after[column], before[column], column)
            self.assertEqual(after["failure_detail"], "interrupted_after_submission")
            with self.assertRaises(candidates.ClaimLost):
                journal.before_send(2, "c2")
            self.assertEqual(self.process(run_id, allow_resubmit=True).call_count, 0)
            self.assertEqual(len(self.store.attempts(run_id, "101")), 1)

    def test_live_owner_may_still_save_after_being_marked_uncertain(self):
        run_id = self.new_run()

        def post(*args, **kwargs):
            self.store.recover_stale(run_id, now=later(), **LIMITS)
            self.assertEqual(self.item(run_id)["status"], "uncertain")
            return ok()

        candidates.process_run(self.store, run_id, config=config(), post=post)
        self.assertEqual(self.item(run_id)["status"], "completed")

    def test_terminal_uncertain_and_released_items_are_untouched(self):
        run_id = self.new_run()
        self.process(run_id, api_error(400))
        self.assertEqual(self.store.recover_stale(run_id, now=later(10**6), **LIMITS), [])
        self.store = candidates.CandidateStore(self.root / "r.sqlite3")
        run_id, token = self.claim()
        with self.store._db() as db:
            db.execute("UPDATE openai_items SET released_at='2026-01-01T00:00:00+00:00'")
        self.assertEqual(self.store.recover_stale(run_id, now=later(10**6), **LIMITS), [])
        with self.assertRaises(candidates.ClaimLost):
            self.store.journal(run_id, "101", token).before_send(1, "c")

    def test_concurrent_claims_give_one_owner(self):
        run_id, barrier, claims = self.new_run(), threading.Barrier(8), []

        def claim():
            barrier.wait()
            claims.append(candidates.CandidateStore(self.db).claim_next(run_id))

        threads = [threading.Thread(target=claim) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(c is not None for c in claims), 1)

    def test_worker_error_before_sending_is_not_uncertain(self):
        run_id, post = self.new_run(), mock.Mock()
        with mock.patch.object(candidates.StoreJournal, "before_send", side_effect=sqlite3.OperationalError):
            with self.assertRaises(RuntimeError):
                candidates.process_run(self.store, run_id, config=config(), post=post)
        item = self.item(run_id)
        self.assertEqual((item["status"], item["failure_classification"]), ("failed", "not_submitted"))
        post.assert_not_called()

    def test_older_database_gains_the_claim_column(self):
        with self.store._db() as db:
            db.execute("ALTER TABLE openai_items DROP COLUMN claim_token")
        self.store = candidates.CandidateStore(self.db)
        self.assertTrue(self.claim()[1])


class ServiceRecoveryTests(ApiCase):
    def stranded(self):
        """A request accepted by a process that died before its worker ran."""
        first = self.client()
        with mock.patch.object(first.service, "_schedule"):
            return first, self.submit(first).json()["request_id"]

    def status(self, client, request_id):
        return self.get(client, request_id, "status").json()

    def age(self, client, column="created_at"):
        with client.service.store._db() as db:
            db.execute(f"UPDATE openai_items SET {column}='2026-01-01T00:00:00+00:00'")

    def test_disabled_restart_flags_pending_and_sends_nothing(self):
        _, request_id = self.stranded()
        off = self.client(environment(OPENAI_SALES_ENABLED="false"))
        off.service.sweep()
        status = self.status(off, request_id)
        self.assertEqual((status["status"], status["needs_manual_review"]), ("pending", True))
        self.post.assert_not_called()
        on = self.client()  # enabled again: the never-sent item goes once
        on.service.wait_idle()
        self.assertEqual(self.status(on, request_id)["status"], "completed")
        self.assertEqual(self.post.call_count, 1)

    def test_old_unscheduled_pending_is_flagged(self):
        first, request_id = self.stranded()
        self.assertFalse(self.status(first, request_id)["needs_manual_review"])
        self.age(first)
        self.assertTrue(self.status(first, request_id)["needs_manual_review"])

    def test_stale_claim_is_requeued_and_sent_once(self):
        first, request_id = self.stranded()
        first.service.store.claim_next(request_id)
        self.age(first, "started_at")
        second = self.client()
        second.service.wait_idle()
        second.service.sweep()
        second.service.wait_idle()
        self.assertEqual(self.status(second, request_id)["status"], "completed")
        self.assertEqual(self.post.call_count, 1)

    def test_stale_sent_item_is_uncertain_even_when_disabled(self):
        first, request_id = self.stranded()
        store = first.service.store
        token = store.claim_next(request_id)["claim_token"]
        store.journal(request_id, "101", token).before_send(1, "c1")
        self.age(first, "submitted_at")
        off = self.client(environment(OPENAI_SALES_ENABLED="false"))
        status = self.status(off, request_id)
        self.assertEqual((status["status"], status["needs_manual_review"]), ("uncertain", True))
        self.assertEqual(self.submit(off).json()["request_id"], request_id)  # same key
        on = self.client()
        on.service.wait_idle()
        self.assertEqual(self.submit(on, key="key-000002").json()["request_id"], request_id)
        self.post.assert_not_called()

    def test_periodic_sweep_runs_without_a_restart(self):
        with mock.patch.object(api, "SWEEP_SECONDS", 0.05):
            first, request_id = self.stranded()
            deadline = time.monotonic() + 10
            while self.post.call_count == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            first.service.wait_idle()
            time.sleep(0.2)
        self.assertEqual(self.status(first, request_id)["status"], "completed")
        self.assertEqual(self.post.call_count, 1)

    def test_repeated_worker_errors_end_as_not_submitted(self):
        client = self.client()
        with mock.patch.object(candidates.CandidateStore, "claim_next", side_effect=sqlite3.OperationalError):
            request_id = self.submit(client).json()["request_id"]
            self.assertEqual(self.status(client, request_id)["status"], "pending")
            deadline = time.monotonic() + 10
            while self.status(client, request_id)["status"] == "pending" and time.monotonic() < deadline:
                client.service.sweep()
                client.service.wait_idle()
            self.assertEqual(client.service._worker_errors[request_id], api.MAX_WORKER_ERRORS)
        status = self.status(client, request_id)
        self.assertEqual(
            (status["status"], status["failure_classification"], status["failure_detail"]),
            ("failed", "not_submitted", "worker_error"),
        )
        self.post.assert_not_called()
        self.assertFalse(list((self.root / "uploads").iterdir()))


if __name__ == "__main__":
    unittest.main()
