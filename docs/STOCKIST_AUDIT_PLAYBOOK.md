# Stockist Statement Audit — Playbook

Goal: for one month / division / AGM, open every uploaded stock & sales
statement, compare what the stockist printed with what the portal extracted,
fix the extractor when it is wrong, and keep an Excel record of what passed,
what failed, what was fixed and what was deleted (with the reason).

Tool: `python scripts/stockist_audit.py <command>`
Data: `audit_runs/<month>_<div>_<agm>/` (gitignored)
Tracker: `audit_runs/<run>/tracker.xlsx` (rewritten after every status change)

Credentials and URLs are in `.env` (`GS_USERNAME`, `GS_PASSWORD`,
`GS_EXPLORER_URL`, `AUDIT_LOCAL_API`). Never put them in code or commits.

---

## 0. Start a run (once)

```
python scripts/stockist_audit.py agms --division zeal          # AGM names
python scripts/stockist_audit.py queue --month oct --division zeal --agm "vijay dixit"
```

The queue comes from the explorer's `cube.js` (the same data as the explorer
link) and is ordered **ZM → RM → Team → Stockist → Statement**. On the portal,
ZM sits above RM. Re-running `queue` adds new uploads and keeps every status you
have already set. The **Not Uploaded** sheet lists linked stockists with no
statement.

## 1. Per statement loop

```
python scripts/stockist_audit.py next          # shows + downloads the next PENDING statement
```

`next` / `fetch <id>` saves to `statements/<id>/`:

| file | what it is |
|---|---|
| `files/` | original upload(s) from the batch (all pages) |
| `view/` | upright image + 3 overlapping strips per page; PDF pages as PNG (+ text layer `.txt`); Excel/CSV/TXT dumped to `.txt` |
| `site.json` | the portal's stored extraction (`download-json`) |
| `extraction.txt` | the portal extraction as a table, with an `ID` column (ok / x<gap>) for the stock identity |
| `site_sanity.json` | automatic flags (see §3) |

### 1a. Is the upload usable?

Open the views. If a person **cannot read it by eye**, do not try to audit it:

| case | reason code |
|---|---|
| blurred, dark, glare, too small to read digits, heavily cropped columns | `poor_image_quality` |
| only half the page / missing pages / no closing or no sales column visible / cut-off rows | `not_complete_data` |
| not a stock statement (invoice, ledger, selfie, wrong company, wrong month, duplicate photo of an already audited page) | `other` + `--text "why"` |

```
python scripts/stockist_audit.py propose-delete <id> --reason poor_image_quality
python scripts/stockist_audit.py propose-delete <id> --reason other --text "Sept statement uploaded for Oct"
```

This only **marks** it (`DELETE_PROPOSED`, listed in the Deleted sheet). Real
deletion happens in step 4 after review.

### 1b. Write `truth.json` from the document (independent read)

Read the **document**, not `extraction.txt`. Copying the extraction makes the
check meaningless. For PDFs with a text layer, `autotruth <id>` writes
`truth.draft.json` from the PDF words. Verify every row against the page image,
add printed totals, and save it as `truth.json`.

```json
{
  "source": "visual",
  "readable": true,
  "columns_printed": ["opening_qty","receipts_qty","sales_qty","sales_value","closing_qty","closing_value"],
  "column_map": {"Op.Qty": "opening_qty", "Issue Qty": "sales_qty", "Issue Value": "sales_value"},
  "line_items": [
    {"product_name": "GASEX TAB", "packing": "100TAB", "opening_qty": 42, "receipts_qty": 200,
     "sales_qty": 132, "sales_value": 18269.75, "closing_qty": 110, "closing_value": 14730.84}
  ],
  "totals": {"sales_qty": 2984, "sales_value": 389939.28, "closing_value": 268536.61},
  "notes": ""
}
```

Rules for truth:

- One entry per **product row as printed**. Skip headers, group/company subtotal rows, page footers, and `TOTAL` rows (those go in `totals`).
- Only put a field in `columns_printed` if that column is **printed**. If a statement has no closing value column, leave `closing_value` out of `columns_printed` and out of the rows. The extraction must then have `null`, and the check flags `unprinted_not_null` if it invented a value.
- A printed `-` or `0.00` is `0`. A blank cell in a printed column is `0` only if the sheet clearly uses blank for zero. Otherwise mention it in `notes`.
- Indian grouping: `1,30,774.28` = `130774.28`. Keep the decimals exactly as printed.
- `totals`: only totals **printed** on the document. If the printed TOTAL does not equal the sum of the rows (stale Excel totals, filtered sheets), leave it out and say so in `notes`. That is the stockist's error, not the extractor's.
- If you cannot decide a value, set `"readable": false` with a note. The statement becomes `REVIEW`.

### Column mapping (what printed header → which field)

| printed header (any of) | field |
|---|---|
| Opening, Op., Op.Stk, OpBal, Open Qty, Opening Qty, B/F | `opening_qty` (value column → `opening_value`, not compared: the portal does not store it) |
| Receipt, Rcpt, Recd, Purchase, Purch, Inward, Primary, In Qty | `receipts_qty` |
| **Issue, Issue Qty, Sale, Sales, Sold, Sales Qty, Out Qty, Secondary** | `sales_qty` |
| **Issue Value, Sales Value, Sale Amt, Sales Amount, Net Sales** | `sales_value` |
| Closing, Cl.Stk, Close, Balance, Bal Qty, Clos. Stock | `closing_qty` |
| Closing Value, Cl.Value, Stock Value, Clos. Amt, Stk.Value | `closing_value` |
| Free / Sch / Bonus (receipt side) | `purchase_free` |
| Free (sales side) | `sales_free` |
| Sales Return, S.Ret, Return In | `sales_return` |
| Purchase Return, P.Ret | `purchase_return` |
| Expiry, Breakage, Damage, Exp/Brk | `exp_damage` |
| Dump Qty, Order Qty, LMS / Last Month Sale, Pending, Rate, PTR, MRP | **not part of the stock identity**. Ignore for compare. Never let these land in sales/closing. |

**Stock identity:** `opening + receipts (+free in, +sales return) − sales (−free out, −purchase return, −expiry) = closing`
(qty only, tolerance ±0.5). When a row breaks it, re-read that row before you
blame the extractor.

**Issue qty vs sales qty:** on "Stock & Sales Analysis" style sheets, **Issue**
is the sale. Issue value is the sales value. Totals to check are:
total sales qty (sum of issue qty), total sales value (sum of issue value) and
total closing value. The portal's "Raw sales ₹" in the explorer should equal the
extraction's total sales value.

### 1c. Check

```
python scripts/stockist_audit.py check <id>
```

This compares `truth.json` with `site.json` (deterministic row matching from
`qa/compare.py`, tolerance 0.1% / 0.05):

- `PASS` → status PASS, go to the next statement.
- `FAIL` → lists MISSING / EXTRA rows, CELL mismatches, TOTAL mismatches. Status FAIL. Go to §2.
- `TRUTH?` lines mean your own rows don't add up to the printed total. Re-read before trusting the result.

## 2. When it fails: fix, verify locally, confirm with Postman

1. **Classify** the failure (one primary): lost decimal (`14730.84 → 1473084`),
   column shift (rate/value parked in qty, LMS in opening), sales↔closing swap,
   footer/total row ingested as a product, missing rows (page/strip skipped),
   invented value for an unprinted column, wrong period.
2. **Fix the extractor** following `.cursor/rules/stock-extraction.mdc` and
   `stockist-layout-extraction.mdc`: layout family, not stockist-named routes;
   one allowed lever; enabled in code (no new `.env` keys); never rewrite printed
   numbers from arithmetic. Add a test (synthetic fixture from the truth numbers
   is enough) and run the suite.
3. **Run locally** (start the API first: `python app.py`, port 8001):
   ```
   python scripts/stockist_audit.py local <id>      # POSTs the original file(s), compares with truth.json
   ```
   Repeat fix → `local` until `PASS`.
4. **Postman confirmation**:
   ```
   python scripts/stockist_audit.py postman <id> --note "lost-decimal fix in vision value parser"
   ```
   This generates `statements/<id>/postman/postman_collection.json` (one request
   to `/extract-sales-statement`, or `/extract-sales-statement-multi` for
   multi-page images, plus a `pm.test` per truth row and total) and runs it with
   Postman CLI. Exit 0 means status `FIXED_LOCAL`, with the note saved in the tracker.
5. Before moving on, re-run `local` on 2–3 earlier `PASS` statements of the same
   layout family so the fix doesn't break them.
6. If it cannot be fixed with an allowed lever: `mark <id> REVIEW --note "why"`,
   then move on.

## 3. Automatic flags in `site_sanity.json` (hints, not verdicts)

| flag | meaning |
|---|---|
| `stock_identity` | open + rcpt − sales ≠ closing on that row |
| `value_in_qty_column` | closing qty equals closing value and is fractional (value parked in qty column) |
| `rate_mismatch` | sales value/qty and closing value/qty differ 20×+: lost decimal or column shift |
| `sales_value_missing` | sales qty > 0 but value 0/empty while other rows have values. Check the document: it may really print 0.00 |
| `totals_vs_lines` | extraction totals ≠ sum of its rows |
| `period_month` | statement month ≠ run month |
| `no_line_items` | nothing extracted |

## 4. Batch actions on the live portal (always review first)

```
python scripts/stockist_audit.py delete                 # dry run: lists DELETE_PROPOSED
python scripts/stockist_audit.py delete --apply --yes   # deletes on the portal with the reason code
```
Each deletion is recorded in the **Deleted** sheet with: ID, reason code, reason
text, ZM/RM/team, stockist, file, uploader, proposed at, deleted at, portal
response.

After the fix is **deployed** to the live extractor:
```
python scripts/stockist_audit.py reprocess --all-fixed          # dry run
python scripts/stockist_audit.py reprocess --all-fixed --yes    # reprocess, wait, re-download, re-check vs truth
```
Result: `REPROCESSED_PASS` or `REPROCESS_FAIL`. The **Reprocess Later** sheet always
lists FAIL / FIXED_LOCAL / REPROCESS_FAIL rows.

## 5. Statuses

`PENDING` → `PASS` | `FAIL` → `FIXED_LOCAL` → `REPROCESSED_PASS` / `REPROCESS_FAIL`;
`REVIEW`; `DELETE_PROPOSED` → `DELETED`; `SKIPPED`.
Manual override: `mark <id> <STATUS> --note "..."`.
Progress: `status`, `status --list FAIL`, `export`.
