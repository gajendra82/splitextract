"""GPT HTTP API. The provider's HTTP call is always a local fake."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import requests
from fastapi.testclient import TestClient

import openai_sales_api as api
from services import openai_sales_candidates as candidates
from tests.test_openai_sales_extraction import Base, api_error, config, image_bytes, ok, pdf_bytes, statement

TOKEN = "t" * 48
KEY = "sk-test-SECRETSECRETSECRET"
ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def environment(**overrides):
    env = {"GPT_SERVICE_API_TOKEN": TOKEN, "OPENAI_API_KEY": KEY, "OPENAI_SALES_ENABLED": "true"}
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


class ApiCase(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "c.sqlite3"
        self.post = mock.Mock(side_effect=lambda *a, **k: ok())

    def client(self, env=None, post=None):
        app = api.create_app(env=environment() if env is None else env, db_path=self.db, post=post or self.post)
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        client.service = app.state.service
        return client

    def submit(self, client, data=None, sid="101", key="key-000001", name="s.jpg", headers=AUTH):
        response = client.post(
            "/extract-sales-statement-openai",
            headers={**headers, "Idempotency-Key": key},
            files={"file": (name, data if data is not None else image_bytes(), "application/octet-stream")},
            data={"statement_id": sid},
        )
        client.service.wait_idle()
        return response

    def get(self, client, request_id, what):
        return client.get(f"/openai-sales-candidates/{request_id}/{what}", headers=AUTH)


class AuthTests(ApiCase):
    def test_every_route_needs_the_token(self):
        client = self.client()
        paths = ["/", "/docs", "/openapi.json", "/openai-sales-candidates/x/status"]
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
            for path in paths:
                self.assertEqual(client.get(path, headers=headers).status_code, 401, path)
            self.assertEqual(self.submit(client, headers=headers).status_code, 401)
        self.assertEqual(client.get("/docs", headers=AUTH).status_code, 404)
        self.assertEqual(self.submit(client).status_code, 202)
        self.assertEqual(self.post.call_count, 1)

    def test_missing_short_or_reused_token_rejects_all(self):
        for token in (None, "", "short", KEY + "x" * 20):
            env = environment(GPT_SERVICE_API_TOKEN=token)
            if token and token.startswith("sk-"):
                env["OPENAI_API_KEY"] = token
            response = self.submit(self.client(env), headers={"Authorization": f"Bearer {token or ''}"})
            self.assertEqual((response.status_code, response.json()["error"]), (503, "service_not_configured"))
        self.post.assert_not_called()

    def test_no_cors_and_no_secrets_in_responses(self):
        client = self.client()
        response = client.get("/x", headers={**AUTH, "Origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", response.headers)
        request_id = self.submit(client).json()["request_id"]
        text = self.get(client, request_id, "result").text + self.get(client, request_id, "status").text
        self.assertNotIn(KEY, text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(str(self.root), text)

    def test_missing_openai_key_or_disabled(self):
        for env, code in (
            (environment(OPENAI_API_KEY=None), "openai_not_configured"),
            (environment(OPENAI_SALES_ENABLED=None), "gpt_disabled"),
        ):
            response = self.submit(self.client(env))
            self.assertEqual((response.status_code, response.json()["error"]), (503, code))
        self.post.assert_not_called()
        self.assertFalse(list((self.root / "uploads").iterdir()))

    def test_key_comes_only_from_the_starting_environment(self):
        script = (
            "import os, openai_sales_api as a\n"
            "os.environ['OPENAI_API_KEY']='sk-late'; os.environ['GPT_SERVICE_API_TOKEN']='x'*40\n"
            "print(repr(a.app.state.service.config.api_key))\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=ROOT, env={"PATH": os.environ.get("PATH", "")},
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(done.stdout.strip().splitlines()[-1], "''", done.stderr[-500:])


class FileTests(ApiCase):
    def test_supported_types(self):
        client = self.client()
        samples = [image_bytes(f, c) for f, c in
                   (("JPEG", "white"), ("PNG", "red"), ("WEBP", "blue"), ("BMP", "green"), ("TIFF", "black"))]
        for index, data in enumerate([*samples, pdf_bytes(3)]):
            # The client's name and path are irrelevant to how the file is stored.
            response = self.submit(client, data, sid=str(index), key=f"key-{index:06}", name="../../etc/x")
            self.assertEqual(response.status_code, 202, response.text)
            result = self.get(client, response.json()["request_id"], "result")
            self.assertEqual(result.status_code, 200)
        self.assertEqual(self.post.call_count, 6)
        self.assertEqual(result.json()["page_count"], 3)
        self.assertFalse(list((self.root / "uploads").iterdir()), "uploads are removed when finished")

    def test_rejected_files(self):
        client = self.client()
        cases = [
            (b"\xd0\xcf\x11\xe0" + b"0" * 100, "s.xls"),
            (b"PK\x03\x04" + b"0" * 100, "s.xlsx"),
            (b"PK\x03\x04" + b"0" * 100, "s.jpg"),  # spreadsheet renamed as an image
            (image_bytes(), "s.xls"),
            (b"plain text", "s.pdf"),
            (b"\xff\xd8\xff" + b"0" * 100, "s.jpg"),  # right signature, not an image
            (b"%PDF-1.7 broken", "s.pdf"),
            (b"", "s.jpg"),
        ]
        for index, (data, name) in enumerate(cases):
            response = self.submit(client, data, key=f"key-{index:06}", name=name)
            self.assertEqual(response.status_code, 415, (name, response.text))
        self.post.assert_not_called()

    def test_size_limit(self):
        client = self.client()
        big = b"\xff\xd8\xff" + bytes(api.MAX_FILE_BYTES)
        self.assertEqual(self.submit(client, big).status_code, 413)
        self.assertEqual(self.submit(client, big + bytes(200_000)).status_code, 413)
        chunked = client.post(
            "/extract-sales-statement-openai", headers=AUTH,
            content=(bytes(1024 * 1024) for _ in range(22)),
        )
        self.assertEqual(chunked.status_code, 413)
        self.post.assert_not_called()

    def test_bad_identifiers(self):
        client = self.client()
        self.assertEqual(self.submit(client, sid="../1").status_code, 422)
        self.assertEqual(self.submit(client, key="short").status_code, 422)
        self.assertEqual(client.post("/extract-sales-statement-openai", headers=AUTH).status_code, 422)
        self.assertEqual(self.get(client, "openai-x", "status").status_code, 404)


class IdempotencyTests(ApiCase):
    def test_replay_and_conflict(self):
        client = self.client()
        first = self.submit(client).json()
        self.assertEqual((first["status"], first["duplicate"]), ("pending", False))
        again = self.submit(client).json()
        self.assertEqual(
            (again["request_id"], again["duplicate"], again["status"]), (first["request_id"], True, "completed")
        )
        for changed in ({"sid": "102"}, {"data": image_bytes(colour="red")}):
            response = self.submit(client, **changed)
            self.assertEqual((response.status_code, response.json()["error"]), (409, "idempotency_key_conflict"))
        self.assertEqual(self.post.call_count, 1)

    def test_replay_survives_restart_and_disabling(self):
        first = self.submit(self.client()).json()
        later = self.client(environment(OPENAI_SALES_ENABLED="false"))
        self.assertEqual(self.submit(later).json()["request_id"], first["request_id"])

    def test_same_file_under_a_new_key(self):
        client = self.client()
        first = self.submit(client).json()
        second = self.submit(client, key="key-000002").json()
        self.assertEqual((second["request_id"], second["duplicate"]), (first["request_id"], True))
        other = self.submit(client, sid="999", key="key-000003")
        self.assertEqual((other.status_code, other.json()["error"]), (409, "duplicate_file_other_statement"))
        self.assertEqual(self.post.call_count, 1)

    def test_uncertain_is_never_resent(self):
        post = mock.Mock(side_effect=requests.exceptions.ReadTimeout("t"))
        client = self.client(post=post)
        request_id = self.submit(client).json()["request_id"]
        status = self.get(client, request_id, "status").json()
        self.assertEqual(
            (status["status"], status["needs_manual_review"], status["failure_classification"]),
            ("uncertain", True, "provider_timeout"),
        )
        for key in ("key-000001", "key-000002"):
            self.assertEqual(self.submit(client, key=key).json()["request_id"], request_id)
        self.client(post=post).service.wait_idle()  # a restart sends nothing either
        self.assertEqual(post.call_count, 1)

    def test_file_already_run_from_the_command_line(self):
        image = self.root / "a.jpg"
        image.write_bytes(image_bytes())
        client = self.client()
        store = candidates.CandidateStore(self.db)
        run_id = store.create_run([("101", str(image))], client.service.config)
        response = self.submit(client)
        self.assertEqual((response.status_code, response.json()["error"]), (409, "duplicate_file_outside_api"))
        self.assertEqual(self.get(client, run_id, "status").status_code, 404)
        self.post.assert_not_called()

    def test_simultaneous_submissions_send_once(self):
        client = self.client()
        data, results = image_bytes(), []
        threads = [
            threading.Thread(target=lambda i=i: results.append(
                client.service.submit(data, "s.jpg", "101", f"key-{i % 3:06}")))
            for i in range(9)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        client.service.wait_idle()
        self.assertEqual(len({r["request_id"] for r in results}), 1)
        self.assertEqual(sum(not r["duplicate"] for r in results), 1)
        self.assertEqual(self.post.call_count, 1)

    def test_two_services_cannot_both_create_it(self):
        one, two = self.client(), self.client()
        first = self.submit(one, key="key-000001").json()
        second = self.submit(two, key="key-000002").json()
        self.assertEqual(second["request_id"], first["request_id"])
        self.assertEqual(self.post.call_count, 1)


class ProcessingTests(ApiCase):
    def test_background_does_not_block_and_status_is_pollable(self):
        release, started = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(10)
            return ok()

        client = self.client(post=mock.Mock(side_effect=slow))
        body = client.post(
            "/extract-sales-statement-openai", headers={**AUTH, "Idempotency-Key": "key-000001"},
            files={"file": ("s.jpg", image_bytes())}, data={"statement_id": "101"},
        )
        self.assertEqual(body.status_code, 202)
        request_id = body.json()["request_id"]
        self.assertTrue(started.wait(10))
        status = self.get(client, request_id, "status").json()
        self.assertEqual((status["status"], status["needs_manual_review"]), ("submitting", False))
        pending = self.get(client, request_id, "result")
        self.assertEqual((pending.status_code, pending.json()["error"]), (409, "result_not_available"))
        release.set()
        client.service.wait_idle()
        result = self.get(client, request_id, "result").json()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_json"], statement())
        self.assertTrue(result["normalised_statement"]["line_items"])
        self.assertIn("flags", result["normalisation_report"])
        self.assertEqual(result["usage"]["total_tokens"], 3500)
        self.assertEqual(
            (result["requested_service_tier"], result["returned_service_tier"]), ("default", "default")
        )
        self.assertGreater(result["cost"]["total_cost"], 0)
        self.assertEqual((result["openai_request_id"], result["validation_status"]), ("req_abc", "pass"))
        self.assertEqual(result["label"], candidates.NOT_PROMOTED_LABEL)

    def test_finished_jobs_leave_the_queue(self):
        client = self.client()
        with mock.patch.object(client.service, "_process", lambda run_id: None):
            for index in range(20):
                self.submit(client, image_bytes(colour=(index, 0, 0)), sid=str(index), key=f"key-{index:06}")
        self.assertEqual(client.service._jobs, {})

    def test_failed_extraction(self):
        client = self.client(post=mock.Mock(side_effect=[api_error(400)]))
        request_id = self.submit(client).json()["request_id"]
        status = self.get(client, request_id, "status").json()
        self.assertEqual((status["status"], status["failure_classification"]), ("failed", "provider_rejected"))
        self.assertEqual(self.get(client, request_id, "result").status_code, 409)

    def test_restart_resumes_only_never_sent_items(self):
        first = self.client()
        with mock.patch.object(first.service, "_schedule"):
            request_id = self.submit(first).json()["request_id"]
        self.post.assert_not_called()
        second = self.client()
        second.service.wait_idle()
        self.assertEqual(self.get(second, request_id, "status").json()["status"], "completed")
        self.assertEqual(self.post.call_count, 1)

    def test_pending_item_is_not_sent_under_changed_settings(self):
        first = self.client()
        with mock.patch.object(first.service, "_schedule"):
            request_id = self.submit(first).json()["request_id"]
        second = self.client(environment(OPENAI_SALES_TIMEOUT_SECONDS="900"))
        second.service.wait_idle()
        status = self.get(second, request_id, "status").json()
        self.assertEqual((status["status"], status["failure_detail"]), ("failed", "configuration_changed"))
        self.post.assert_not_called()

    def test_interrupted_item_is_flagged_not_resent(self):
        first = self.client()
        with mock.patch.object(first.service, "_schedule"):
            request_id = self.submit(first).json()["request_id"]
        first.service.store.claim_next(request_id)
        second = self.client()
        second.service.wait_idle()
        status = self.get(second, request_id, "status").json()
        self.assertEqual((status["status"], status["needs_manual_review"]), ("processing", True))
        self.post.assert_not_called()

    def test_only_the_candidate_database_is_used_and_no_mutating_routes(self):
        opened = set()
        real = sqlite3.connect

        def connect(target, *args, **kwargs):
            opened.add(Path(target))
            return real(target, *args, **kwargs)

        with mock.patch.object(sqlite3, "connect", side_effect=connect):
            client = self.client()
            request_id = self.submit(client).json()["request_id"]
        self.assertEqual(opened, {self.db})
        for method in ("put", "patch", "delete", "post"):
            response = getattr(client, method)(f"/openai-sales-candidates/{request_id}/result", headers=AUTH)
            self.assertEqual(response.status_code, 405)
        paths = {route.path for route in client.app.routes}
        self.assertFalse([p for p in paths if "release" in p or "resubmit" in p])
        source = (ROOT / "openai_sales_api.py").read_text()
        for name in ("pymysql", "mysql", "sqlalchemy", "allow_resubmit", "CORSMiddleware", "import app"):
            self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main()
