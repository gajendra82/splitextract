# GPT Secondary Sales API

A separate service (`openai_sales_api.py`) that lets Laravel request GPT-6.3 Astra
extraction. It does not import or change `app.py`, and results are candidates only.

**Status: not deployed.** No live OpenAI request has been made with this code.

## Authentication

Every request needs `Authorization: Bearer <GPT_SERVICE_API_TOKEN>`.
The service refuses everything (503 `service_not_configured`) if the token is
missing, shorter than 32 characters, or equal to the OpenAI key. Generate one with
`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.

## Endpoints

### POST /extract-sales-statement-openai

Header `Idempotency-Key` (8-128 of `A-Z a-z 0-9 . _ : -`). Multipart fields
`file` and `statement_id` (1-64 of `A-Z a-z 0-9 . _ -`).

```bash
curl -X POST http://127.0.0.1:8012/extract-sales-statement-openai \
  -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -F statement_id=123 -F file=@statement.jpg
```

`202`:

```json
{"request_id": "openai-20261217120000-1a2b3c4d", "statement_id": "123",
 "status": "pending", "duplicate": false}
```

### GET /openai-sales-candidates/{request_id}/status

```json
{"request_id": "openai-...", "statement_id": "123", "status": "uncertain",
 "failure_classification": "provider_timeout", "failure_detail": "no_response_in_time",
 "needs_manual_review": true, "created_at": "...", "submitted_at": "...", "completed_at": "..."}
```

| status | meaning | Laravel should |
|---|---|---|
| `pending`, `processing`, `submitting` | in progress | poll again |
| `completed` | candidate ready | fetch the result |
| `failed` | finished without a candidate | show the reason |
| `uncertain` | may have been billed; never resent | stop and ask an operator |
| `skipped_duplicate` | file already handled elsewhere | stop |

`needs_manual_review: true` also marks an item left in progress by a restart.

### GET /openai-sales-candidates/{request_id}/result

`200` only when `completed`; otherwise `409 result_not_available`. Fields:
`label`, `request_id`, `statement_id`, `status`, `model`, `model_json` (what GPT
returned; compare accuracy on this), `normalised_statement`,
`normalisation_report`, `validation_status`, `quality`, `usage`, `page_count`,
`requested_service_tier`, `returned_service_tier`, `cost` (`null` if it could not
be calculated), `openai_request_id`, `duration_seconds`, `completed_at`.

### Errors

| code | `error` |
|---|---|
| 401 | `unauthorized` |
| 404 | `unknown_request_id` |
| 409 | `idempotency_key_conflict`, `duplicate_file_other_statement`, `duplicate_file_outside_api`, `result_not_available` |
| 413 | `file_too_large` (20 MB) |
| 415 | `unsupported_file_type`, `unreadable_file` |
| 422 | `invalid_statement_id`, `invalid_idempotency_key`, `invalid_request` |
| 503 | `service_not_configured`, `openai_not_configured`, `gpt_disabled`, `queue_full` |

Accepted files: JPG, PNG, WEBP, BMP, TIFF, PDF, identified by content.
Spreadsheets are refused and are not converted.

## Idempotency and recovery

- Same key, statement and file: the original `request_id`, with `duplicate: true`.
- Same key, different statement or file: 409.
- New key, same file and statement, while the earlier run is pending, in progress,
  uncertain or completed: the earlier `request_id`. Nothing is sent.
- After a `failed` run, a **new** key submits again (it may bill again).
- After a restart only never-sent items resume. If settings changed meanwhile they
  are marked `failed` / `configuration_changed`.
- There is no HTTP resubmit or release. An operator uses
  `scripts/openai_sales_candidates.py release` after checking OpenAI's logs, and
  Laravel then submits with a new key.

## Deployment requirements (not done)

1. Root-owned env file, mode `600`, outside the repository:
   `OPENAI_API_KEY`, `GPT_SERVICE_API_TOKEN`, `OPENAI_SALES_ENABLED=false`,
   `OPENAI_SALES_TIMEOUT_SECONDS=900`. Optional: `OPENAI_SALES_MODEL`,
   `OPENAI_SALES_MAX_RETRIES`, `OPENAI_SALES_MAX_OUTPUT_TOKENS`,
   `OPENAI_SALES_REASONING_EFFORT`, `OPENAI_SALES_IMAGE_DETAIL`.
   No `.env` file is read for these.
2. systemd unit: `WorkingDirectory=/var/www/html/splitextract`,
   `EnvironmentFile=<that file>`,
   `ExecStart=/var/www/html/venv/bin/python3 -m uvicorn openai_sales_api:app --host 127.0.0.1 --port 8012 --workers 1`,
   and `TimeoutStopSec` longer than the OpenAI timeout.
   Run exactly one worker.
3. nginx, on a TLS host only:

   ```nginx
   location /openai-sales/ {
       allow <Laravel outgoing IP>;
       deny all;
       client_max_body_size 21m;
       proxy_pass http://127.0.0.1:8012/;   # trailing slash strips the prefix
   }
   ```
4. Never bind the service to a public address.

## Security limitations

- One shared static token; no rotation, request signing or per-user identity.
- Any token holder can read any API candidate whose `request_id` they know.
- No rate limit or spending cap beyond a 50-item queue.
- Statement data and raw responses are stored unencrypted in
  `audit_runs/openai_sales/candidates.sqlite3` with no retention limit. Source
  uploads are deleted when an item finishes, and kept when `uncertain`.
- Duplicate detection needs identical bytes; a re-saved image counts as new.
- No check that every row or page was extracted.

## Prompt v2 and forced re-runs

Two optional form fields on `POST /extract-sales-statement-openai`:

| Field | Default | Meaning |
| --- | --- | --- |
| `prompt_version` | `v1` | `v2` uses the packs / line-check / column-header prompt and schema (`services/openai_sales_prompt_v2.py`). |
| `force` | `false` | Run again even if this file already has a completed result. A new `Idempotency-Key` is still required, and a run already in flight is never sent twice. |
| `reasoning_effort` | `medium` | `medium` or `high`. `high` (a double-read) needs `force=true` and at most 10 pages (PDF pages or image frames); otherwise `422 high_effort_requires_force` / `high_effort_too_many_pages`. Stored with the run and returned as `reasoning_effort` in the result. |

Forced re-runs are limited to `OPENAI_SALES_RERUN_BUDGET_USD` (default 10) over the
last 24 hours; past it the request gets `429 rerun_budget_exceeded`. A temporary raise is
`OPENAI_SALES_RERUN_BUDGET_USD` plus `OPENAI_SALES_RERUN_BUDGET_UNTIL` (a UTC date, `YYYY-MM-DD`):
from that date on the limit is 10 again, with no restart. Ordinary
requests are not counted or limited by this.

A v2 result adds `column_headers`, `page_row_counts`, `total_check`, `prompt_version`
and `server_checks` (the line and total checks recomputed by this service) to
`normalised_statement`.
