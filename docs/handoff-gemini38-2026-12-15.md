# Handoff context — Gemini 3.8 Flash Direct Gemini (2026-12-15)

Paste this into a new Claude chat. Host is the Python Invoice Splitter + Extractor API.

## Environment

| Item | Value |
|---|---|
| Host / API | `147.93.18.158` port **8002** |
| Service | systemd `split-extract` |
| Working dir | `/var/www/html/splitextract` (symlink `/var/www/html/split-extract`) |
| Venv | `/var/www/html/venv` |
| Branch | `dilip` |
| HEAD commit (committed) | `0c3e890e976d70e4cbeb69faaf7077ad1a4b0436` (ahead of origin by 61) |
| Live PID (as of handoff) | **2763716** — still running **old process** (started before timeout change on disk) |
| Global model | `gemini-3.5-flash-lite` (`GEMINI_MODELS[].timeout` = **60**) |
| google-genai | 2.17.0 |
| Laravel Secondary Sales app | **Not on this host** (remote client IP `20.207.239.62`). Local `pill-reminder-api` has no `secondary_sales_*` tables. |

**Binding rules (dilip):** no arithmetic rewrite of printed qty/value; no stockist-named routes; no new `.env` keys for feature toggles; smallest diffs; do not touch `/split-and-extract` / app endpoint signatures unless tasked; Gemini max 2/file for statements; commit only when asked.

**Do not** restart while Laravel bulk Gemini jobs are in flight. `/health` can show `idle` / `active_requests=0` even when sales background workers are calling Vertex — verify via journal + per-request status.

---

## Goal of today’s work

Support Laravel bulk **candidate-only** reprocessing of November 2026 Secondary Sales statements via Direct Gemini with:

- `direct_gemini_model=gemini-3.8-flash`
- `media_resolution=MEDIA_RESOLUTION_HIGH`
- later: request-scoped Vertex call timeout **120s** (because ~60s caused mass HTTP 504)

Without changing: global Lite default, shared vision, Gemini 2.5 Pro column-wise/footer, prompts/schemas, retries, concurrency, queue config.

---

## What was implemented (on disk, mostly uncommitted)

### Files modified / added

| Path | Role |
|---|---|
| `app.py` | Optional Form fields `direct_gemini_model`, `media_resolution` on submit + sync; status payload includes `media_resolution` |
| `services/sales_extraction_mode.py` | Override validation; route wiring; `DIRECT_GEMINI_38_TIMEOUT_SECONDS=120`; `direct_gemini_request_timeout_seconds()` keyed off **explicit** submit override only |
| `services/gemini_extraction_fallback.py` | `_call_gemini(..., model_name=, media_resolution=, timeout_seconds=)`; mediaResolution in generationConfig; `GSTL_DIRECT_GEMINI_*` logs |
| `services/sales_extraction_runtime.py` | Job dict passes overrides into `routed_extract_callable` |
| `tests/test_gstl_extraction_mode.py` | OpenAPI + invalid override 400s |
| `tests/test_direct_gemini_model_override.py` | **new** — model/media/timeout tests |

### Request-scoped behavior

1. **Model:** only if Form `direct_gemini_model=gemini-3.8-flash` (allowlist). Else global Lite.
2. **Media:** `MEDIA_RESOLUTION_HIGH` only when **exactly one** inline image part; skipped for multi-image/PDF multi-page.
3. **Timeout 120s:** only when **explicit** `direct_gemini_model=gemini-3.8-flash` passes `timeout_seconds=120` into `_call_gemini`.  
   - Do **not** infer 120 from resolved model name alone.  
   - Flows to `sales_generate_content_via_vertex` → `_bounded_timeout_seconds` (cap 180) → `HttpOptions(timeout=120000 ms)` → `run_callable_with_timeout`.  
   - Job deadline (`SALES_EXTRACTION_MAX_EXECUTION_SECONDS=1800`) still bounds via `sales_gemini_timeout_seconds`.
4. Greppable log: `GSTL_DIRECT_GEMINI_TIMEOUT model=gemini-3.8-flash timeout_seconds=120`

### Tests

Focused: **30 passed**  
`pytest tests/test_direct_gemini_model_override.py tests/test_gstl_extraction_mode.py`

Full suite: not required for this handoff; some pre-existing collection errors exist elsewhere (`test_invoice_no_extraction`, `test_marg_erp_xls_statement`).

---

## Live verification already done (before timeout change)

Controlled extracts confirmed Vertex accepts `gemini-3.8-flash` + HIGH:

- Example: `gemini38-ctrl2-1797331125` → completed, model `gemini-3.8-flash`, media `MEDIA_RESOLUTION_HIGH`
- OpenAPI documents both optional fields on `/extract-sales-statement/submit`

**Timeout 120s was implemented on disk but never safely restarted into PID 2763716** because Laravel bulk stayed continuously busy.

---

## 504 investigation (evidence)

Window after ~10:38 UTC 2026-12-15:

- Vertex diags for `gemini-3.8-flash`: **36** calls → **29× HTTP 504**, **7× 200**
- 504 durations tightly ~**57.5–59.2s** (avg ~58.49s); error: `Deadline expired before operation could complete.`
- Successful 200s also often ~53–58s → **60s client/HttpOptions deadline is too tight**
- Failure is Vertex **504**, not local `http_status: "timeout"`
- Source of 60s: `get_current_model_config()["timeout"]` still 60 even when model name overridden to 3.8

Example successes after same-model retry (not a Lite fallback):

- `aa3f0291-0be5-4b76-a610-542610bbaffd` — 504 then 200 on **3.8**, `final_status=completed`, `fallback_route=null`, 40 line items  
  Note: `extraction_method=gemini_extraction_fallback` is the **module name** for Direct Gemini, not a quality-gate model downgrade.

Example failure:

- `f220492e-36b0-4125-88f3-2dab13fbdd07` — repeated 504s on 3.8 → `extraction_failed` / `invalid_json`

Stage UI label “Calling Gemini Vision” = stage `gemini_request` (same Direct Gemini path / retry), not a different extractor.

`/health` **lies** for sales BG workers: use journal + `/extract-sales-statement/status/{id}` for drain decisions.

---

## Deploy status (critical)

| Step | Status |
|---|---|
| Code + focused tests | Done on disk |
| Safe drain for restart | **Blocked** — Laravel bulk kept ~2 Gemini jobs in flight; never hit 90s quiet window |
| `systemctl restart split-extract` for 120s timeout | **Not done** |
| Controlled verify of 120s / `GSTL_DIRECT_GEMINI_TIMEOUT` / HttpOptions 120000 | **Not done** on live process |

When draining: known terminals included `9b2f3843-…` and `c7ee9543-…` (`extraction_failed`). New IDs kept appearing from `20.207.239.62`.

**Next Claude must:** pause/finish Laravel bulk → confirm zero non-terminal statuses + no `gemini_request_attempt` for ≥90s → restart once → one controlled single-image submit with 3.8 + HIGH → verify logs `GSTL_DIRECT_GEMINI_TIMEOUT … 120` and no Lite/Pro switch → confirm Lite global still 60.

Do not: raise concurrency, change retries, resubmit 892 from Python, pull/reset/stash local work, add new `.env` keys.

---

## Useful commands

```bash
# Health (incomplete for sales BG — also check journal)
curl -s http://127.0.0.1:8002/health | python3 -m json.tool | head

# Status
curl -s http://127.0.0.1:8002/extract-sales-statement/status/<request_id>

# Journal greps
journalctl -u split-extract --since "10 min ago" --no-pager | \
  rg "GSTL_DIRECT_GEMINI_TIMEOUT|GSTL_DIRECT_GEMINI_CALL|VERTEX_CALL_DIAG|sales_background_|gemini_request_attempt"

# Focused tests
cd /var/www/html/splitextract
/var/www/html/venv/bin/python3 -m pytest \
  tests/test_direct_gemini_model_override.py tests/test_gstl_extraction_mode.py -q

# Safe restart ONLY when drained
sudo systemctl restart split-extract
```

Controlled submit (after deploy):

```bash
curl -s -X POST http://127.0.0.1:8002/extract-sales-statement/submit \
  -F "file=@/path/to/single.png;type=image/png" \
  -F "extraction_mode=gemini_all" \
  -F "direct_gemini_model=gemini-3.8-flash" \
  -F "media_resolution=MEDIA_RESOLUTION_HIGH" \
  -H "X-Request-ID: gemini38-timeout-ctrl-<ts>"
```

---

## Open / next tasks for Claude

1. **Drain + deploy** the 120s timeout change into live `split-extract` without killing in-flight bulk jobs.
2. Controlled live proof: model 3.8, HIGH, timeout 120 / 120000 ms, audit pass, no Lite fallback.
3. Optionally commit when user asks (working tree currently dirty; do not commit secrets).
4. Laravel integration / 892 cohort orchestration is **remote** — not fully operable from this Python host alone.

---

## Explicit non-goals already enforced

- No change to `GEMINI_MODELS` Lite timeout 60  
- No shared vision / 2.5 Pro timeout or prompt changes  
- No silent fallback to Lite while reporting 3.8  
- No production 892 resubmit from this server during controlled tests  
