"""Candidate-only run/item store and runner for OpenAI Secondary Sales extraction.

A local SQLite file, separate from every production table. It only reads source
files; there is no code here that updates or promotes a production statement.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from services import openai_sales_extraction as provider

# audit_runs/ is already gitignored; candidates contain statement data.
DEFAULT_DB = Path(__file__).resolve().parent.parent / "audit_runs" / "openai_sales" / "candidates.sqlite3"
NOT_PROMOTED_LABEL = "PROVISIONAL — NOT PROMOTED TO PRODUCTION"

# The request may be in flight or billed with no result. No flag resends these.
PROTECTED_STATES = ("processing", "submitting", "uncertain")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS openai_runs (
    run_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    config_json TEXT NOT NULL,
    statement_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS openai_items (
    run_id TEXT NOT NULL REFERENCES openai_runs(run_id),
    statement_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    client_request_id TEXT,
    requested_service_tier TEXT,
    returned_service_tier TEXT,
    response_model TEXT,
    submitted_at TEXT,
    released_at TEXT,
    diagnostics_json TEXT,
    request_id TEXT,
    response_id TEXT,
    candidate_json TEXT,
    statement_json TEXT,
    raw_response_json TEXT,
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    total_tokens INTEGER,
    page_count INTEGER,
    cost_json TEXT,
    total_cost_usd REAL,
    duration_seconds REAL,
    retry_count INTEGER,
    attempts_json TEXT,
    validation_result TEXT,
    quality_json TEXT,
    failure_classification TEXT,
    failure_detail TEXT,
    provider_error_json TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    claim_token TEXT,
    PRIMARY KEY (run_id, statement_id)
);
CREATE TABLE IF NOT EXISTS openai_attempts (
    run_id TEXT NOT NULL,
    statement_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    client_request_id TEXT NOT NULL,
    model TEXT NOT NULL,
    requested_service_tier TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    received_at TEXT,
    http_status INTEGER,
    request_id TEXT,
    returned_service_tier TEXT,
    usage_json TEXT,
    raw_response TEXT,
    PRIMARY KEY (run_id, statement_id, client_request_id)
);
CREATE TABLE IF NOT EXISTS openai_operator_decisions (
    run_id TEXT NOT NULL,
    statement_id TEXT NOT NULL,
    action TEXT NOT NULL,
    previous_status TEXT NOT NULL,
    client_request_id TEXT,
    request_id TEXT,
    submitted_at TEXT,
    operator TEXT NOT NULL,
    reason TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS openai_items_source ON openai_items(source_sha256, model);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ClaimLost(Exception):
    """This worker no longer owns the item. Raised before anything is sent."""


def _age_seconds(since: Optional[str], now: datetime) -> float:
    return (now - datetime.fromisoformat(since)).total_seconds() if since else float("inf")


def _dumps(value: Any) -> Optional[str]:
    return None if value is None else json.dumps(value, ensure_ascii=False, default=str)


class CandidateStore:
    def __init__(self, path: Optional[os.PathLike] = None):
        self.path = Path(path or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(_SCHEMA)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(openai_items)")}
            if "claim_token" not in columns:  # database created before claims were fenced
                db.execute("ALTER TABLE openai_items ADD COLUMN claim_token TEXT")
        os.chmod(self.path, 0o600)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create_run(
        self,
        statements: Iterable[Tuple[str, str]],
        config: provider.OpenAISalesConfig,
        max_items: int = 20,
        in_transaction: Optional[Callable[[sqlite3.Connection, str, str], None]] = None,
    ) -> str:
        """Register explicitly listed ``(statement_id, file_path)`` pairs. No API call.

        ``in_transaction(db, run_id, source_sha256_of_first)`` runs before the
        commit; if it raises, the run is not created.
        """
        rows = [(str(sid).strip(), str(path).strip()) for sid, path in statements]
        if not rows:
            raise ValueError("no statements selected")
        if len(rows) > max_items:
            raise ValueError(f"{len(rows)} statements selected; limit is {max_items}")
        ids = [sid for sid, _ in rows]
        if not all(ids) or len(set(ids)) != len(ids):
            raise ValueError("statement ids must be non-empty and unique")
        hashed = [(sid, path, hashlib.sha256(Path(path).read_bytes()).hexdigest()) for sid, path in rows]
        run_id = f"openai-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
        with self._db() as db:
            db.execute(
                "INSERT INTO openai_runs VALUES (?,?,?,?,?,?)",
                (run_id, provider.PROVIDER, config.model, _dumps(config.snapshot()), _dumps(ids), _now()),
            )
            db.executemany(
                "INSERT INTO openai_items (run_id, statement_id, provider, model, source_path,"
                " source_sha256, status, created_at) VALUES (?,?,?,?,?,?,'pending',?)",
                [(run_id, sid, provider.PROVIDER, config.model, path, digest, _now()) for sid, path, digest in hashed],
            )
            if in_transaction is not None:
                in_transaction(db, run_id, hashed[0][2])
        return run_id

    def abandon_pending(self, run_id: str, detail: str) -> None:
        """Fail items that were never sent and will not be."""
        with self._db() as db:
            db.execute(
                "UPDATE openai_items SET status='failed', failure_classification='not_submitted',"
                " failure_detail=?, completed_at=? WHERE run_id=? AND status='pending'",
                (detail, _now(), run_id),
            )

    def claim_next(self, run_id: str, allow_resubmit: bool = False) -> Optional[Dict[str, Any]]:
        """Atomically move one pending item to processing."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            while True:
                row = db.execute(
                    "SELECT * FROM openai_items WHERE run_id=? AND status='pending' ORDER BY rowid LIMIT 1",
                    (run_id,),
                ).fetchone()
                if row is None:
                    return None
                key = (run_id, row["statement_id"])
                # An operator release clears an old record; it stays in the table.
                blocking = PROTECTED_STATES if allow_resubmit else (*PROTECTED_STATES, "completed")
                earlier = db.execute(
                    "SELECT run_id, statement_id, status FROM openai_items WHERE source_sha256=?"
                    f" AND model=? AND released_at IS NULL AND status IN ({','.join('?' * len(blocking))}) LIMIT 1",
                    (row["source_sha256"], row["model"], *blocking),
                ).fetchone()
                if earlier is None:
                    token = uuid.uuid4().hex
                    db.execute(
                        "UPDATE openai_items SET status='processing', started_at=?, claim_token=?"
                        " WHERE run_id=? AND statement_id=?",
                        (_now(), token, *key),
                    )
                    return {**dict(row), "claim_token": token}
                db.execute(
                    "UPDATE openai_items SET status='skipped_duplicate', failure_detail=?, completed_at=?"
                    " WHERE run_id=? AND statement_id=?",
                    (
                        f"same file already {earlier['status']} in {earlier['run_id']} ({earlier['statement_id']})",
                        _now(),
                        *key,
                    ),
                )

    def journal(self, run_id: str, statement_id: str, claim_token: str) -> "StoreJournal":
        return StoreJournal(self, run_id, statement_id, claim_token)

    def recover_stale(
        self,
        run_id: str,
        *,
        claim_stale_seconds: float,
        send_margin_seconds: float,
        now: Optional[datetime] = None,
    ) -> List[Tuple[str, str]]:
        """Settle items whose worker is gone. Sends nothing.

        An attempt row is committed before every POST. Without one the item was
        never sent and goes back to ``pending``; clearing the claim stops the old
        worker from sending it later. With one it may have reached the provider,
        so it becomes ``uncertain``. Returns ``(statement_id, new_status)``.
        """
        now = now or datetime.now(timezone.utc)
        changed: List[Tuple[str, str]] = []
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT config_json FROM openai_runs WHERE run_id=?", (run_id,)).fetchone()
            if run is None:
                return changed
            timeout = int(json.loads(run["config_json"]).get("timeout_seconds") or 0)
            stuck = db.execute(
                "SELECT i.*, (SELECT COUNT(*) FROM openai_attempts a WHERE a.run_id=i.run_id"
                " AND a.statement_id=i.statement_id) AS sent FROM openai_items i WHERE i.run_id=?"
                " AND i.status IN ('processing','submitting') AND i.released_at IS NULL",
                (run_id,),
            ).fetchall()
            for item in stuck:
                key = (run_id, item["statement_id"])
                if not item["sent"] and item["status"] == "processing":
                    if _age_seconds(item["started_at"], now) < claim_stale_seconds:
                        continue
                    db.execute(
                        "UPDATE openai_items SET status='pending', claim_token=NULL, started_at=NULL"
                        " WHERE run_id=? AND statement_id=?", key,
                    )
                    changed.append((item["statement_id"], "pending"))
                else:
                    since = item["submitted_at"] or item["started_at"]
                    if _age_seconds(since, now) < timeout + send_margin_seconds:
                        continue
                    # The claim is kept: a worker that is in fact alive can still save its result.
                    db.execute(
                        "UPDATE openai_items SET status='uncertain', failure_classification='processing_error',"
                        " failure_detail='interrupted_after_submission', completed_at=?"
                        " WHERE run_id=? AND statement_id=?", (_now(), *key),
                    )
                    changed.append((item["statement_id"], "uncertain"))
        return changed

    def release(
        self,
        run_id: str,
        statement_id: str,
        *,
        operator: str,
        reason: str,
        confirm: str,
        min_age_seconds: int,
    ) -> None:
        """Record an operator's decision that a stuck item no longer blocks its file.

        Sends nothing and deletes nothing; the item keeps its status.
        """
        if confirm != statement_id:
            raise ValueError("confirmation must repeat the statement id")
        if not operator.strip() or not reason.strip():
            raise ValueError("operator and reason are required")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute(
                "SELECT * FROM openai_items WHERE run_id=? AND statement_id=?", (run_id, statement_id)
            ).fetchone()
            if item is None:
                raise ValueError("no such item")
            if item["status"] not in PROTECTED_STATES:
                raise ValueError(f"status '{item['status']}' is not a stuck request")
            if item["released_at"]:
                raise ValueError("already released")
            run = db.execute("SELECT config_json FROM openai_runs WHERE run_id=?", (run_id,)).fetchone()
            # The run's own timeout governs, whatever the current shell is set to.
            run_timeout = int(json.loads(run["config_json"]).get("timeout_seconds") or 0)
            min_age_seconds = max(min_age_seconds, run_timeout + 60)
            since = item["submitted_at"] or item["started_at"]
            if item["status"] != "uncertain" and since:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds()
                if age < min_age_seconds:
                    raise ValueError(
                        f"started {int(age)}s ago and may still be running; wait {min_age_seconds}s"
                    )
            db.execute(
                "INSERT INTO openai_operator_decisions VALUES (?,?,?,?,?,?,?,?,?,?)",
                (run_id, statement_id, "release", item["status"], item["client_request_id"],
                 item["request_id"], item["submitted_at"], operator.strip(), reason.strip(), _now()),
            )
            db.execute(
                "UPDATE openai_items SET released_at=? WHERE run_id=? AND statement_id=?",
                (_now(), run_id, statement_id),
            )

    def attempts(self, run_id: str, statement_id: str) -> List[Dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM openai_attempts WHERE run_id=? AND statement_id=? ORDER BY rowid",
                (run_id, statement_id),
            )]

    def record(
        self, run_id: str, statement_id: str, outcome: provider.ExtractionOutcome, claim_token: str
    ) -> None:
        """Save a result, unless the claim it was produced under is gone."""
        usage = outcome.usage or {}
        cost = outcome.cost or {}
        values = {
            "status": outcome.status,
            "client_request_id": outcome.client_request_id,
            "request_id": outcome.request_id,
            "requested_service_tier": outcome.requested_service_tier,
            "returned_service_tier": outcome.returned_service_tier,
            "response_model": outcome.response_model,
            "diagnostics_json": _dumps(outcome.diagnostics),
            "response_id": outcome.response_id,
            "candidate_json": _dumps(outcome.candidate_json),
            "statement_json": _dumps(outcome.statement),
            "raw_response_json": _dumps(outcome.raw_response),
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "cache_write_tokens": usage.get("cache_write_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "reasoning_tokens": usage.get("reasoning_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "page_count": outcome.page_count,
            "cost_json": _dumps(outcome.cost),
            "total_cost_usd": cost.get("total_cost"),
            "duration_seconds": outcome.duration_seconds,
            "retry_count": outcome.retry_count,
            "attempts_json": _dumps(outcome.attempts),
            "validation_result": outcome.validation,
            "quality_json": _dumps(outcome.quality),
            "failure_classification": outcome.failure_classification,
            "failure_detail": outcome.failure_detail,
            "provider_error_json": _dumps(outcome.provider_error),
            "completed_at": _now(),
        }
        if outcome.raw_response is None:
            del values["raw_response_json"]  # keep what the journal already saved
        assignments = ", ".join(f"{column}=?" for column in values)
        with self._db() as db:
            db.execute(
                f"UPDATE openai_items SET {assignments} WHERE run_id=? AND statement_id=? AND claim_token=?",
                (*values.values(), run_id, statement_id, claim_token),
            )

    def mark_unsaved(self, run_id: str, statement_id: str, detail: str, claim_token: str) -> None:
        """Close an item whose processing raised.

        With no attempt row nothing was sent, so it is ``failed``/``not_submitted``.
        """
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            sent = db.execute(
                "SELECT 1 FROM openai_attempts WHERE run_id=? AND statement_id=? LIMIT 1",
                (run_id, statement_id),
            ).fetchone()
            status, classification = (
                ("uncertain", "persistence_failed") if sent else ("failed", "not_submitted")
            )
            db.execute(
                "UPDATE openai_items SET status=?, failure_classification=?, failure_detail=?,"
                " completed_at=? WHERE run_id=? AND statement_id=? AND claim_token=?",
                (status, classification, detail, _now(), run_id, statement_id, claim_token),
            )

    def items(self, run_id: str) -> List[Dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM openai_items WHERE run_id=? ORDER BY rowid", (run_id,))]

    def run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._db() as db:
            row = db.execute("SELECT * FROM openai_runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def summary(self, run_id: str) -> Dict[str, Any]:
        run = self.run(run_id)
        if run is None:
            raise ValueError(f"unknown run {run_id}")
        items = self.items(run_id)
        counts: Dict[str, int] = {}
        for item in items:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        sent = [i for i in items if i["submitted_at"]]
        priced = [i for i in sent if i["total_cost_usd"] is not None]
        cost = round(sum(i["total_cost_usd"] for i in priced), 6) if priced else None
        pages = [i["page_count"] for i in priced]
        return {
            "label": NOT_PROMOTED_LABEL,
            "run_id": run_id,
            "provider": run["provider"],
            "model": run["model"],
            "total_selected": len(items),
            "status_counts": counts,
            "product_lines_completed": sum(
                len(json.loads(i["statement_json"])["line_items"])
                for i in items
                if i["status"] == "completed"
            ),
            "input_tokens": sum(i["input_tokens"] or 0 for i in items),
            "output_tokens": sum(i["output_tokens"] or 0 for i in items),
            "total_tokens": sum(i["total_tokens"] or 0 for i in items),
            "known_cost_usd": cost,
            "items_without_cost": len(sent) - len(priced),
            "returned_service_tiers": sorted({i["returned_service_tier"] for i in items if i["returned_service_tier"]}),
            "items_needing_review": [
                i["statement_id"] for i in items
                if i["diagnostics_json"] and json.loads(i["diagnostics_json"])["needs_review"]
            ],
            "cost_per_priced_statement_usd": round(cost / len(priced), 6) if priced else None,
            "cost_per_page_usd": round(cost / sum(pages), 6) if pages and all(pages) else None,
        }


class StoreJournal(provider.RequestJournal):
    """Writes each attempt to the candidate database as it happens."""

    def __init__(self, store: CandidateStore, run_id: str, statement_id: str, claim_token: str):
        self.store, self.run_id, self.statement_id = store, run_id, statement_id
        self.claim_token = claim_token

    def before_send(self, attempt: int, client_request_id: str) -> None:
        now = _now()
        key = (self.run_id, self.statement_id)
        with self.store._db() as db:
            # First write of the transaction: ownership is checked and the item is
            # marked before the attempt row, all or nothing.
            owned = db.execute(
                "UPDATE openai_items SET status='submitting', client_request_id=?, request_id=NULL,"
                " requested_service_tier=?, submitted_at=?, retry_count=? WHERE run_id=? AND statement_id=?"
                " AND claim_token=? AND released_at IS NULL AND status IN ('processing','submitting')",
                (client_request_id, provider.REQUESTED_SERVICE_TIER, now, attempt - 1, *key, self.claim_token),
            )
            if owned.rowcount != 1:
                raise ClaimLost(f"{self.run_id} {self.statement_id}")
            item = db.execute(
                "SELECT model, source_sha256 FROM openai_items WHERE run_id=? AND statement_id=?", key
            ).fetchone()
            db.execute(
                "INSERT INTO openai_attempts (run_id, statement_id, attempt, client_request_id, model,"
                " requested_service_tier, source_sha256, submitted_at) VALUES (?,?,?,?,?,?,?,?)",
                (*key, attempt, client_request_id, item["model"], provider.REQUESTED_SERVICE_TIER,
                 item["source_sha256"], now),
            )

    def after_response(self, attempt, http_status, request_id, raw_body, usage, service_tier) -> None:
        usage = usage or {}
        key = (self.run_id, self.statement_id)
        with self.store._db() as db:
            db.execute(
                "UPDATE openai_attempts SET received_at=?, http_status=?, request_id=?,"
                " returned_service_tier=?, usage_json=?, raw_response=?"
                " WHERE run_id=? AND statement_id=? AND attempt=?",
                (_now(), http_status, request_id, service_tier, _dumps(usage or None), raw_body, *key, attempt),
            )
            db.execute(
                "UPDATE openai_items SET status='processing', request_id=?, returned_service_tier=?,"
                " raw_response_json=?, input_tokens=?, cached_input_tokens=?, cache_write_tokens=?,"
                " output_tokens=?, reasoning_tokens=?, total_tokens=? WHERE run_id=? AND statement_id=?",
                (request_id, service_tier, raw_body,
                 *(usage.get(k) for k in ("input_tokens", "cached_input_tokens", "cache_write_tokens",
                                          "output_tokens", "reasoning_tokens", "total_tokens")),
                 *key),
            )


def config_for_run(config: provider.OpenAISalesConfig, stored_json: str) -> provider.OpenAISalesConfig:
    """``config`` with the prompt version, re-run flag and reasoning effort the run was created with."""
    stored = json.loads(stored_json)
    return provider.versioned(
        config,
        stored.get("prompt_version", provider.DEFAULT_PROMPT_VERSION),
        bool(stored.get("rerun")),
        stored.get("reasoning_effort"),
    )


def process_run(
    store: CandidateStore,
    run_id: str,
    *,
    config: Optional[provider.OpenAISalesConfig] = None,
    allow_resubmit: bool = False,
    post: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Process a run's pending items one at a time.

    Items left ``processing`` by a crash are never picked up again. The run stops
    early when the provider rejects requests for a reason every item will share.
    """
    config = config or provider.load_config()
    run = store.run(run_id)
    if run is None:
        raise ValueError(f"unknown run {run_id}")
    if not config.enabled:
        raise RuntimeError("OPENAI_SALES_ENABLED is not true; nothing was submitted")
    if not config.api_key:
        raise RuntimeError("OPENAI_API_KEY is empty; nothing was submitted")
    config = config_for_run(config, run["config_json"])
    allow_resubmit = allow_resubmit or config.rerun
    if json.loads(run["config_json"]) != config.snapshot():
        raise RuntimeError("configuration changed since the run was created; create a new run")
    while True:
        item = store.claim_next(run_id, allow_resubmit)
        if item is None:
            break
        statement_id, token = item["statement_id"], item["claim_token"]
        try:
            data = Path(item["source_path"]).read_bytes()
        except OSError:
            data = b""
        if hashlib.sha256(data).hexdigest() != item["source_sha256"]:
            outcome = provider.ExtractionOutcome(
                status="failed",
                model=config.model,
                failure_classification="unreadable_file",
                failure_detail="source file missing or changed since run creation",
            )
        else:
            outcome = None
        try:
            if outcome is None:
                outcome = provider.run_extraction(
                    data,
                    os.path.basename(item["source_path"]),
                    config=config,
                    post=post,
                    journal=store.journal(run_id, statement_id, token),
                )
            store.record(run_id, statement_id, outcome, token)
        except ClaimLost:
            continue  # recovered or released meanwhile; nothing was sent by this worker
        except Exception as exc:
            try:
                store.mark_unsaved(run_id, statement_id, type(exc).__name__, token)
            except Exception:
                pass  # the item stays processing/submitting, which is also protected
            raise RuntimeError(
                f"could not save statement {statement_id}; run stopped, nothing will be resent: {exc}"
            ) from exc
        error = outcome.provider_error or {}
        if outcome.failure_classification == "provider_rejected" and error.get("http_status") in (401, 403, 404):
            break
        if outcome.failure_classification == "provider_rate_limited":
            break
    return store.summary(run_id)
