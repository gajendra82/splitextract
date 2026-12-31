# GPT Secondary Sales API: proposed contract corrections

**Status: proposal.** `OPENAI_SALES_API.md` is unchanged. Nothing is deployed.

The Laravel copy of the contract
(`/home/azureuser/pm_oct2026/OPENAI_SALES_API.md`) was not found on the Python
server, so **nothing below has been checked against Laravel**. Please check the
"Laravel to confirm" column against the Laravel code.

## Compatibility

No endpoint, field or status name has changed.

| item | Python behaviour | current Python doc | Laravel to confirm |
|---|---|---|---|
| `POST /extract-sales-statement-openai` | `202`, also for duplicates | correct | accepts 202, not only 200 |
| `Idempotency-Key`, `file`, `statement_id` | as documented | correct | same key reused when retrying a submit |
| submit response | `request_id`, `statement_id`, `status`, `duplicate` | correct | `status` may be any of the seven on a duplicate |
| status response | the nine documented fields | correct | `failure_*` and timestamps may be `null` |
| seven statuses | `pending`, `processing`, `submitting`, `completed`, `failed`, `uncertain`, `skipped_duplicate` | correct | all seven handled |
| `needs_manual_review` | see below; **meaning widened** | incomplete | may be `true` on `pending`, and may later return to `false` |
| `failure_classification` | values below | not listed | unknown values tolerated |
| `500 internal_error` | returned on an unexpected error | missing | treated as "outcome unknown": retry the submit with the **same** key |
| unknown route, wrong method | `404` / `405` with `{"detail": ...}`, no `error` field | missing | parser does not require `error` |
| extra error fields | listed below | missing | extra fields ignored |
| result | 20 fields below | partly described | field types |

## Additions to the Errors section

| code | `error` | extra fields |
|---|---|---|
| 409 | `result_not_available` | `request_id`, `status`, `failure_classification`, `needs_manual_review` |
| 409 | `duplicate_file_other_statement` | `request_id`, `statement_id` (of the earlier request) |
| 413 | `file_too_large` | `max_bytes`, only when the file itself is over the limit; absent when the whole request body is |
| 422 | `invalid_request` | `fields`: names of the missing or malformed inputs |
| 500 | `internal_error` | none |

Authentication is checked first, so without a valid token every path returns
`401` (or `503 service_not_configured`). A request with a valid token to an
unknown path returns `404 {"detail":"Not Found"}`; a wrong method returns
`405 {"detail":"Method Not Allowed"}`. Do not add a trailing slash to any path.

After a `500` or a network error on submit, repeat it with the same key and file.
This cannot send a second request.

## `failure_classification` values

| value | status | billed? |
|---|---|---|
| `provider_timeout` | `uncertain` | possibly |
| `provider_unavailable` | `failed` (never connected, or 503) or `uncertain` (other transport or 5xx errors) | `uncertain`: possibly |
| `provider_rate_limited` | `failed` | not expected |
| `provider_rejected` | `failed` | not expected |
| `provider_failed` | `failed` | possibly |
| `provider_incomplete` | `failed` (output cut off) or `uncertain` (still running or unknown state) | yes / possibly |
| `provider_refused`, `empty_response`, `schema_validation_failed`, `extraction_quality_failed` | `failed` | yes |
| `invalid_json` | `failed`, or `uncertain` if the whole reply was unreadable | yes |
| `processing_error` | `uncertain` | possibly |
| `persistence_failed` | `uncertain` | possibly |
| `not_submitted` | `failed` | no |
| `unreadable_file`, `unsupported_file` | `failed` | no |
| `provider_disabled`, `provider_not_configured` | `failed`; not expected over HTTP, which refuses these at submit | no |

`failure_detail` is free text for operators; do not branch on it.
`skipped_duplicate` has a `null` classification.

## Replacement for "needs_manual_review"

`true` when any of these holds:

- `status` is `uncertain`;
- `status` is `processing` or `submitting` and no worker in the running service
  owns the item;
- `status` is `pending`, no worker owns it, and either the service cannot send
  (disabled or no key) or the item is more than 5 minutes old.

The flag can clear by itself: a never-sent item is queued again once it is safe.
Laravel should show it to an operator but keep polling `pending`, `processing`
and `submitting`.

## Replacement for the restart rule in "Idempotency and recovery"

The service looks for stranded items at startup and every 60 seconds. It never
sends an item that already has a recorded attempt.

| stranded item | becomes |
|---|---|
| never sent, `pending` | queued, if enabled and a key is set |
| never sent, `processing`, claimed over 5 minutes ago | `pending`, then queued |
| sent at least once, older than the run's timeout plus 2 minutes | `uncertain` / `processing_error` / `interrupted_after_submission` |
| never sent, worker failed 3 times | `failed` / `not_submitted` / `worker_error` |

The 3-failure count restarts when the service restarts. Items created by the
command-line tool are not swept.

## Result fields

`label`, `request_id`, `statement_id`, `status`, `model` (strings);
`model_json`, `normalised_statement`, `normalisation_report`, `quality`
(objects); `validation_status` (string); `usage` (object: `input_tokens`,
`cached_input_tokens`, `cache_write_tokens`, `output_tokens`,
`reasoning_tokens`, `total_tokens`, each integer or `null`); `page_count`
(integer for PDF, else `null`); `requested_service_tier`,
`returned_service_tier`, `openai_request_id` (string or `null`); `cost` (`null`,
or `input_cost`, `cached_input_cost`, `cache_write_cost`, `output_cost`,
`total_cost`, `currency`, `service_tier`, `context_band`);
`duration_seconds` (number); `completed_at` (ISO 8601 UTC).

## Addition to "Security limitations"

Never restore an older copy of the candidate database into an enabled service.
Recovery relies on the recorded attempts; a restored copy can lack the record of
a request that was sent, and it would be sent again.
