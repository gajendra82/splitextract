"""HTTP API for GPT Secondary Sales candidates. A service separate from ``app.py``.

    uvicorn openai_sales_api:app --host 127.0.0.1 --port 8012 --workers 1

Settings come only from the environment the process was started with; no
``.env`` file is read here. Results are candidates and are never promoted.
See docs/OPENAI_SALES_API.md.
"""

from __future__ import annotations

import os

# Copied before any project import: some shared modules call load_dotenv(),
# which must not be able to supply this service's key or settings.
_PROCESS_ENV = dict(os.environ)

import asyncio  # noqa: E402
import hashlib  # noqa: E402
import hmac  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402
import uuid  # noqa: E402
from concurrent.futures import ThreadPoolExecutor, wait  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from datetime import date, datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any, Callable, Dict, Mapping, Optional  # noqa: E402

from fastapi import FastAPI, File, Form, Header, Request, UploadFile  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from services import openai_sales_candidates as candidates  # noqa: E402
from services import openai_sales_extraction as provider  # noqa: E402

logger = logging.getLogger("openai_sales_api")

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_BODY_BYTES = MAX_FILE_BYTES + 64 * 1024  # multipart framing
MAX_QUEUED = 50
MIN_TOKEN_CHARS = 32
SWEEP_SECONDS = 60  # how often stranded items are looked for
CLAIM_STALE_SECONDS = 300  # claimed, never sent, no worker: back to pending
SEND_MARGIN_SECONDS = 120  # added to the run's timeout before "uncertain"
UNSENT_REVIEW_SECONDS = 300  # pending this long with no job is flagged
MAX_WORKER_ERRORS = 3
# Spend limit for forced re-runs over the last 24 hours. Ordinary requests are not affected.
DEFAULT_RERUN_BUDGET_USD = 10.0
RERUN_RESERVE_USD = 1.5  # held for a re-run whose cost is not yet known
HIGH_EFFORT_MAX_PAGES = 10  # "high" effort (double-read) is refused for longer documents
_STATEMENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{8,128}")
_REQUEST_ID = re.compile(r"openai-\d{14}-[0-9a-f]{8}")
_TERMINAL = ("completed", "failed", "skipped_duplicate")

_API_TABLE = """
CREATE TABLE IF NOT EXISTS openai_api_requests (
    idempotency_key TEXT PRIMARY KEY,
    statement_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    run_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS openai_api_requests_run ON openai_api_requests(run_id);
"""


class ApiError(Exception):
    def __init__(self, http_status: int, code: str, /, **extra: Any):
        super().__init__(code)
        self.status, self.body = http_status, {"error": code, **extra}


class _Duplicate(Exception):
    def __init__(self, run_id: str, statement_id: str, from_api: bool):
        super().__init__(run_id)
        self.run_id, self.statement_id, self.from_api = run_id, statement_id, from_api


class _KeyTaken(Exception):
    pass


# --------------------------------------------------------------------------- files


def detect_extension(data: bytes) -> Optional[str]:
    """Extension from the file's own signature, or None if unsupported."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return ".tif"
    if data.startswith(b"%PDF-"):
        return ".pdf"
    return None


def _readable(data: bytes, ext: str) -> bool:
    try:
        if ext == ".pdf":
            import fitz

            with fitz.open(stream=data, filetype="pdf") as document:
                return not document.needs_pass and document.page_count > 0
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        return True
    except Exception:
        return False


def _page_count(data: bytes, ext: str) -> int:
    """Pages of a PDF, or frames of an image; the file was already checked readable."""
    if ext == ".pdf":
        import fitz

        with fitz.open(stream=data, filetype="pdf") as document:
            return document.page_count
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        return int(getattr(image, "n_frames", 1) or 1)


# --------------------------------------------------------------------------- service


class SalesService:
    def __init__(
        self,
        config: provider.OpenAISalesConfig,
        db_path: Optional[os.PathLike],
        post: Optional[Callable[..., Any]] = None,
        rerun_budget_usd: float = DEFAULT_RERUN_BUDGET_USD,
        rerun_budget_until: Optional[date] = None,
    ):
        self._rerun_budget_usd = rerun_budget_usd
        self.rerun_budget_until = rerun_budget_until
        self.config = config
        self.db_path = db_path
        self.post = post
        self.store: candidates.CandidateStore = None  # type: ignore[assignment]
        self._lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._jobs: Dict[str, Any] = {}
        self._worker_errors: Dict[str, int] = {}
        self._stopping = threading.Event()

    @property
    def _can_send(self) -> bool:
        return bool(self.config.enabled and self.config.api_key)

    # ---- lifecycle

    def start(self) -> None:
        self.store = candidates.CandidateStore(self.db_path)
        self.uploads = self.store.path.parent / "uploads"
        self.uploads.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.store._db() as db:
            db.executescript(_API_TABLE)
        # One worker: items are processed one at a time.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openai-sales")
        self._stopping.clear()
        self.sweep()
        threading.Thread(target=self._sweep_forever, name="openai-sales-sweep", daemon=True).start()

    def stop(self) -> None:
        self._stopping.set()
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    # ---- recovery

    def _sweep_forever(self) -> None:
        while not self._stopping.wait(SWEEP_SECONDS):
            try:
                self.sweep()
            except Exception as exc:
                logger.error("sweep_failed error=%s", type(exc).__name__)

    def sweep(self) -> None:
        """Settle items with no live job. Only never-sent items are ever queued."""
        with self._lock:
            if self._stopping.is_set():
                return
            for run_id in self._unfinished():
                if run_id in self._jobs:
                    continue
                for statement_id, status in self.store.recover_stale(
                    run_id,
                    claim_stale_seconds=CLAIM_STALE_SECONDS,
                    send_margin_seconds=SEND_MARGIN_SECONDS,
                ):
                    logger.warning("recovered run_id=%s statement_id=%s status=%s", run_id, statement_id, status)
                if self._can_send and self.store.items(run_id)[0]["status"] == "pending":
                    self._schedule(run_id)

    def _unfinished(self) -> list:
        with self.store._db() as db:
            return [row[0] for row in db.execute(
                "SELECT DISTINCT i.run_id FROM openai_items i JOIN openai_api_requests a"
                " ON a.run_id = i.run_id WHERE i.status IN ('pending','processing','submitting')"
                " ORDER BY i.rowid"
            )]

    def wait_idle(self, timeout: float = 10.0) -> None:
        wait(list(self._jobs.values()), timeout=timeout)

    # ---- background

    def _schedule(self, run_id: str) -> None:
        job = self._executor.submit(self._process, run_id)
        self._jobs[run_id] = job
        # Registered after the entry exists, so a very fast job cannot leave it behind.
        job.add_done_callback(lambda _: self._jobs.pop(run_id, None))

    def _process(self, run_id: str) -> None:
        try:
            run = self.store.run(run_id)
            config = candidates.config_for_run(self.config, run["config_json"])
            if json.loads(run["config_json"]) != config.snapshot():
                # Never sent, and its recorded settings no longer apply.
                self.store.abandon_pending(run_id, "configuration_changed")
            else:
                candidates.process_run(self.store, run_id, config=config, post=self.post)
            self._discard_upload(run_id)
            self._worker_errors.pop(run_id, None)
        except Exception as exc:  # the item keeps its protected or pending state
            logger.error("run_id=%s processing_stopped error=%s", run_id, type(exc).__name__)
            self._after_worker_error(run_id)

    def _after_worker_error(self, run_id: str) -> None:
        """A still-pending item is retried by the sweep, a limited number of times."""
        errors = self._worker_errors[run_id] = self._worker_errors.get(run_id, 0) + 1
        try:
            if errors >= MAX_WORKER_ERRORS:
                self.store.abandon_pending(run_id, "worker_error")  # pending only
            self._discard_upload(run_id)
        except Exception as exc:
            logger.error("run_id=%s cleanup_failed error=%s", run_id, type(exc).__name__)

    def _discard_upload(self, run_id: str) -> None:
        for item in self.store.items(run_id):
            path = Path(item["source_path"])
            if item["status"] in _TERMINAL and path.parent == self.uploads:
                path.unlink(missing_ok=True)

    # ---- submit

    def _request_for_key(self, key: str) -> Optional[Dict[str, Any]]:
        with self.store._db() as db:
            row = db.execute(
                "SELECT * FROM openai_api_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
        return dict(row) if row else None

    def _replay(self, known: Dict[str, Any], statement_id: str, digest: str) -> Dict[str, Any]:
        if known["statement_id"] != statement_id or known["source_sha256"] != digest:
            raise ApiError(409, "idempotency_key_conflict")
        return self._accepted(known["run_id"], statement_id, duplicate=True)

    def _accepted(self, run_id: str, statement_id: str, duplicate: bool) -> Dict[str, Any]:
        return {
            "request_id": run_id,
            "statement_id": statement_id,
            "status": self.store.items(run_id)[0]["status"],
            "duplicate": duplicate,
        }

    @property
    def rerun_budget_usd(self) -> float:
        """The re-run limit; a temporary raise lapses on ``rerun_budget_until`` (UTC)."""
        if self.rerun_budget_until and datetime.now(timezone.utc).date() >= self.rerun_budget_until:
            return DEFAULT_RERUN_BUDGET_USD
        return self._rerun_budget_usd

    def rerun_spend(self) -> float:
        """USD spent or reserved by forced re-runs created in the last 24 hours."""
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
        with self.store._db() as db:
            rows = db.execute(
                "SELECT i.status, i.total_cost_usd, i.submitted_at, r.config_json FROM openai_items i"
                " JOIN openai_runs r ON r.run_id = i.run_id WHERE i.created_at >= ?", (since,)
            ).fetchall()
        total = 0.0
        for row in rows:
            if not json.loads(row["config_json"]).get("rerun"):
                continue
            if row["total_cost_usd"] is not None:
                total += row["total_cost_usd"]
            elif row["submitted_at"] or row["status"] in ("pending", "processing"):
                total += RERUN_RESERVE_USD
        return total

    def submit(
        self,
        data: bytes,
        client_name: str,
        statement_id: str,
        key: str,
        prompt_version: str = provider.DEFAULT_PROMPT_VERSION,
        force: bool = False,
        reasoning_effort: str = provider.DEFAULT_REASONING_EFFORT,
    ) -> Dict[str, Any]:
        if prompt_version not in provider.PROMPT_VERSIONS:
            raise ApiError(422, "invalid_prompt_version", allowed=list(provider.PROMPT_VERSIONS))
        if reasoning_effort not in provider.REQUEST_EFFORTS:
            raise ApiError(422, "invalid_reasoning_effort", allowed=list(provider.REQUEST_EFFORTS))
        if reasoning_effort == "high" and not force:
            raise ApiError(422, "high_effort_requires_force",
                           detail="reasoning_effort=high is only for forced double-reads (force=true)")
        if not _STATEMENT_ID.fullmatch(statement_id or ""):
            raise ApiError(422, "invalid_statement_id")
        if not _IDEMPOTENCY_KEY.fullmatch(key or ""):
            raise ApiError(422, "invalid_idempotency_key")
        if len(data) > MAX_FILE_BYTES:
            raise ApiError(413, "file_too_large", max_bytes=MAX_FILE_BYTES)
        ext = detect_extension(data)
        # The client's name is used only to refuse spreadsheets; never as a path.
        if str(client_name or "").lower().endswith((".xls", ".xlsx", ".xlsm")) or ext is None:
            raise ApiError(415, "unsupported_file_type")
        if not _readable(data, ext):
            raise ApiError(415, "unreadable_file")
        if reasoning_effort == "high":
            pages = _page_count(data, ext)
            if pages > HIGH_EFFORT_MAX_PAGES:
                raise ApiError(422, "high_effort_too_many_pages", pages=pages, max_pages=HIGH_EFFORT_MAX_PAGES)
        digest = hashlib.sha256(data).hexdigest()

        with self._lock:
            known = self._request_for_key(key)
            if known:
                return self._replay(known, statement_id, digest)
            if not self.config.enabled:
                raise ApiError(503, "gpt_disabled")
            if not self.config.api_key:
                raise ApiError(503, "openai_not_configured")
            if len(self._jobs) >= MAX_QUEUED:
                raise ApiError(503, "queue_full")
            config = provider.versioned(self.config, prompt_version, force, reasoning_effort)
            return self._create(data, ext, digest, statement_id, key, config)

    def _create(
        self, data: bytes, ext: str, digest: str, statement_id: str, key: str,
        config: provider.OpenAISalesConfig,
    ) -> Dict[str, Any]:
        path = self.uploads / f"{uuid.uuid4().hex}{ext}"
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(data)

        spent = self.rerun_spend() if config.rerun else 0.0  # before this run exists

        def claim_key(db, run_id: str, source_sha256: str) -> None:
            # Same transaction as the new run, so both exist or neither does.
            taken = db.execute(
                "SELECT 1 FROM openai_api_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
            if taken:
                raise _KeyTaken()
            # A forced re-run ignores a finished result, never one still in flight.
            states = (*candidates.PROTECTED_STATES, "pending")
            if not config.rerun:
                states += ("completed",)
            earlier = db.execute(
                "SELECT i.run_id, i.statement_id, EXISTS(SELECT 1 FROM openai_api_requests a"
                " WHERE a.run_id = i.run_id) AS from_api FROM openai_items i"
                " WHERE i.source_sha256=? AND i.model=? AND i.run_id<>? AND i.released_at IS NULL"
                f" AND i.status IN ({','.join('?' * len(states))}) ORDER BY i.rowid LIMIT 1",
                (source_sha256, self.config.model, run_id, *states),
            ).fetchone()
            if earlier:
                raise _Duplicate(earlier["run_id"], earlier["statement_id"], bool(earlier["from_api"]))
            # Checked after the duplicate test: a replay of a run in flight costs nothing.
            if config.rerun and spent + RERUN_RESERVE_USD > self.rerun_budget_usd:
                raise ApiError(429, "rerun_budget_exceeded", budget_usd=self.rerun_budget_usd,
                               spent_or_reserved_usd=round(spent, 4))
            db.execute(
                "INSERT INTO openai_api_requests VALUES (?,?,?,?,?)",
                (key, statement_id, source_sha256, run_id, candidates._now()),
            )

        try:
            run_id = self.store.create_run(
                [(statement_id, str(path))], config, in_transaction=claim_key
            )
        except _Duplicate as dup:
            path.unlink(missing_ok=True)
            if not dup.from_api:
                # Submitted through the command line; not readable over HTTP.
                raise ApiError(409, "duplicate_file_outside_api")
            if dup.statement_id != statement_id:
                raise ApiError(
                    409, "duplicate_file_other_statement",
                    request_id=dup.run_id, statement_id=dup.statement_id,
                )
            with self.store._db() as db:
                db.execute(
                    "INSERT OR IGNORE INTO openai_api_requests VALUES (?,?,?,?,?)",
                    (key, statement_id, digest, dup.run_id, candidates._now()),
                )
            return self._accepted(dup.run_id, statement_id, duplicate=True)
        except _KeyTaken:  # another process took the key just now
            path.unlink(missing_ok=True)
            return self._replay(self._request_for_key(key), statement_id, digest)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        logger.info(
            "accepted run_id=%s statement_id=%s bytes=%s sha256=%s",
            run_id, statement_id, len(data), digest[:12],
        )
        response = self._accepted(run_id, statement_id, duplicate=False)
        self._schedule(run_id)
        return response

    # ---- read

    def item(self, request_id: str) -> Dict[str, Any]:
        """Only requests made through this API are visible over HTTP."""
        if _REQUEST_ID.fullmatch(request_id):
            with self.store._db() as db:
                known = db.execute(
                    "SELECT 1 FROM openai_api_requests WHERE run_id=?", (request_id,)
                ).fetchone()
            if known:
                return self.store.items(request_id)[0]
        raise ApiError(404, "unknown_request_id")

    def status(self, request_id: str) -> Dict[str, Any]:
        idle = request_id not in self._jobs  # read first: a job may finish meanwhile
        item = self.item(request_id)
        state = item["status"]
        orphaned = idle and state in ("processing", "submitting")
        # Never sent, but nothing is going to send it soon.
        stranded = idle and state == "pending" and (
            not self._can_send
            or candidates._age_seconds(item["created_at"], datetime.now(timezone.utc)) >= UNSENT_REVIEW_SECONDS
        )
        return {
            "request_id": request_id,
            "statement_id": item["statement_id"],
            "status": state,
            "failure_classification": item["failure_classification"],
            "failure_detail": item["failure_detail"],
            "needs_manual_review": state == "uncertain" or orphaned or stranded,
            "created_at": item["created_at"],
            "submitted_at": item["submitted_at"],
            "completed_at": item["completed_at"],
        }

    def result(self, request_id: str) -> Dict[str, Any]:
        item = self.item(request_id)
        if item["status"] != "completed":
            raise ApiError(409, "result_not_available", **{
                k: v for k, v in self.status(request_id).items()
                if k in ("request_id", "status", "failure_classification", "needs_manual_review")
            })

        def load(column: str) -> Any:
            return json.loads(item[column]) if item[column] else None

        run_config = json.loads(self.store.run(request_id)["config_json"])
        return {
            "label": candidates.NOT_PROMOTED_LABEL,
            "prompt_version": run_config.get("prompt_version", provider.DEFAULT_PROMPT_VERSION),
            "reasoning_effort": run_config.get("reasoning_effort"),
            "request_id": request_id,
            "statement_id": item["statement_id"],
            "status": item["status"],
            "model": item["response_model"] or item["model"],
            "model_json": load("candidate_json"),
            "normalised_statement": load("statement_json"),
            "normalisation_report": load("diagnostics_json"),
            "validation_status": item["validation_result"],
            "quality": load("quality_json"),
            "usage": {
                k: item[k]
                for k in ("input_tokens", "cached_input_tokens", "cache_write_tokens",
                          "output_tokens", "reasoning_tokens", "total_tokens")
            },
            "page_count": item["page_count"],
            "requested_service_tier": item["requested_service_tier"],
            "returned_service_tier": item["returned_service_tier"],
            "cost": load("cost_json"),  # null when it could not be calculated
            "openai_request_id": item["request_id"],
            "duration_seconds": item["duration_seconds"],
            "completed_at": item["completed_at"],
        }


# --------------------------------------------------------------------------- HTTP


class _Gate:
    """Authentication and body limit, applied before any request body is parsed."""

    def __init__(self, app: Any, token: str):
        self.app, self.token = app, token.encode("utf-8")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})

        async def reject(status: int, code: str):
            headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
            await JSONResponse({"error": code}, status_code=status, headers=headers)(scope, receive, send)

        if not self.token:
            return await reject(503, "service_not_configured")
        headers = dict(scope.get("headers") or [])
        scheme, _, given = headers.get(b"authorization", b"").partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(given.strip(), self.token):
            return await reject(401, "unauthorized")

        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return await reject(413, "file_too_large")
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            if len(body) > MAX_BODY_BYTES:
                return await reject(413, "file_too_large")
            if not message.get("more_body"):
                break
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


def _quiet_shared_loggers() -> None:
    """Shared normaliser logs include product names; keep them out of this service."""
    logging.getLogger("services").setLevel(logging.CRITICAL + 1)
    logging.getLogger("services.openai_sales_extraction").setLevel(logging.INFO)
    logger.setLevel(logging.INFO)
    if not logging.getLogger().handlers:
        logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s")


def create_app(
    env: Optional[Mapping[str, str]] = None,
    db_path: Optional[os.PathLike] = None,
    post: Optional[Callable[..., Any]] = None,
) -> FastAPI:
    env = _PROCESS_ENV if env is None else env
    config = provider.load_config(env)
    token = str(env.get("GPT_SERVICE_API_TOKEN", "")).strip()
    if token and (len(token) < MIN_TOKEN_CHARS or token == config.api_key):
        logger.error("GPT_SERVICE_API_TOKEN is too short or equals the OpenAI key; refusing all requests")
        token = ""
    try:
        budget = float(env.get("OPENAI_SALES_RERUN_BUDGET_USD", DEFAULT_RERUN_BUDGET_USD))
    except (TypeError, ValueError):
        budget = DEFAULT_RERUN_BUDGET_USD
    until = None
    raw_until = str(env.get("OPENAI_SALES_RERUN_BUDGET_UNTIL", "")).strip()
    if raw_until:
        try:
            until = date.fromisoformat(raw_until)
        except ValueError:
            logger.error("OPENAI_SALES_RERUN_BUDGET_UNTIL is not a date; the default re-run limit applies")
            budget = DEFAULT_RERUN_BUDGET_USD
    service = SalesService(config, db_path, post, budget, until)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        _quiet_shared_loggers()
        service.start()
        try:
            yield
        finally:
            service.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.add_middleware(_Gate, token=token)

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError):
        return JSONResponse(exc.body, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        fields = sorted({str(e["loc"][-1]) for e in exc.errors()})
        return JSONResponse({"error": "invalid_request", "fields": fields}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception):
        logger.error("unhandled error=%s", type(exc).__name__)
        return JSONResponse({"error": "internal_error"}, status_code=500)

    @app.post("/extract-sales-statement-openai", status_code=202)
    async def extract(
        file: UploadFile = File(...),
        statement_id: str = Form(...),
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        prompt_version: str = Form(provider.DEFAULT_PROMPT_VERSION),
        force: bool = Form(False),
        reasoning_effort: str = Form(provider.DEFAULT_REASONING_EFFORT),
    ):
        data = await file.read(MAX_FILE_BYTES + 1)
        return await run_in_threadpool(
            service.submit, data, file.filename or "", statement_id, idempotency_key, prompt_version, force,
            reasoning_effort
        )

    @app.get("/openai-sales-candidates/{request_id}/status")
    def status(request_id: str):
        return service.status(request_id)

    @app.get("/openai-sales-candidates/{request_id}/result")
    def result(request_id: str):
        return service.result(request_id)

    return app


app = create_app()
