---
description: Audit the next PENDING stockist statement (fetch → read upload → truth.json → check → fix/verify or propose delete)
argument-hint: "[statement id] (optional; default = next PENDING)"
---

Follow `docs/STOCKIST_AUDIT_PLAYBOOK.md` exactly for ONE statement.

1. If `$ARGUMENTS` is a statement id run `python scripts/stockist_audit.py fetch $ARGUMENTS`, otherwise `python scripts/stockist_audit.py next`.
2. Read every file in `statements/<id>/view/` (strips for small digits). Do NOT read `extraction.txt` before writing truth.
3. If a person could not read it by eye, or it is half/incomplete/not a stock statement: `propose-delete <id> --reason ...` (never `delete --apply` without the user's go-ahead), then stop.
4. Write `statements/<id>/truth.json` from the document using the column-mapping table (Issue = sales, Dump/LMS/Rate ignored, only printed columns, Indian number grouping, stale printed totals left out with a note).
5. Run `check <id>`. On PASS: report one line and stop.
6. On FAIL: classify the cause, fix the extractor per `.cursor/rules/stock-extraction.mdc` (layout family, allowed lever, no new env keys, tests), then `local <id>` until PASS, then `postman <id> --note "<fix>"`, and re-run `local` on 2–3 earlier PASS statements of the same layout. If it cannot be fixed, `mark <id> REVIEW --note "..."`.
7. Finish with: id, stockist, result, cause/fix, and the run's `status` counts.
