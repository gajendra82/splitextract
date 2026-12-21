# GPT Secondary Sales: completeness checks (proposal, not implemented)

## What is already caught

These end as `failed` today, so none can appear `completed`: output cut off at
the token cap (`provider_incomplete`), unparseable JSON (`invalid_json`), a
missing or mistyped field (`schema_validation_failed`), and no product rows.

## The gap

A reply that finishes normally, with valid JSON, but with rows or pages left
out is reported as `completed`. Nothing checks for that.

## Design

A new advisory field on completed results:

```json
"completeness": {"verdict": "complete | suspect | unverifiable",
                 "checks": [{"name": "...", "outcome": "pass | fail | not_applicable", "detail": "..."}]}
```

`suspect` if any check fails; `complete` if at least one applies and none fails;
otherwise `unverifiable`. It never changes `status`, rejects a candidate, or
alters normalisation or quality rules. Checks read `model_json`, before
normalisation.

### Stage 1: no prompt or schema change

| check | method | limits |
|---|---|---|
| `sales_total` | sum of row `sales_value` against printed `totals.sales_value`; tolerance the larger of 1.00 and 0.5% | not applicable without a printed total; returns or section subtotals can cause false alarms |
| `closing_total` | the same for `closing_value` | the same |
| `page_coverage` | PDF with a text layer only: every page holding table-like lines contains at least one extracted product name | not applicable to scans and images |
| `text_row_count` | PDF with a text layer only: extracted rows against table-like lines; fail below a threshold | threshold must be set from pilot data |
| `near_output_cap` | output tokens at 90% or more of the configured cap | a hint only |

A zero is a value, not a signal: a statement whose sales are all zero and whose
printed total is zero passes. A `null` total is `not_applicable`, never zero.

### Stage 2: only if the pilot shows Stage 1 is not enough

A GPT-only, versioned schema addition: pages seen, a page number per row, and
the printed serial number or item count, enabling serial-gap and item-count
checks. It changes the prompt and token use, and the model's own report of what
it saw is weak evidence, so measure it against Stage 1 before adopting it.

## Tests to write with Stage 1

- matching totals pass; a dropped row makes `suspect`; rounding within tolerance passes;
- all-zero statement with zero total passes; no printed total is `unverifiable`;
- three-page text PDF with page 2 omitted fails `page_coverage`;
- scanned PDF and JPG report `not_applicable` for the text checks;
- no check changes `status`, `model_json` or `normalised_statement`;
- an error inside a check yields `unverifiable`, not a failed extraction.

## Rollout

Add the field to the result only after Laravel confirms it ignores unknown
fields. Set thresholds from pilot statements whose true row counts are known.
No bulk processing is involved.
