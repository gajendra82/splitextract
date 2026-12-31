#!/usr/bin/env python3
"""CLI for candidate-only GPT extraction of explicitly selected statements.

  create --manifest ids.csv      register statements (columns: statement_id,file_path). No API call.
  run    --run-id ID --confirm-live   submit pending items (spends OpenAI credits).
  status --run-id ID             counts, tokens and cost.
  show   --run-id ID --statement-id SID   candidate, normalised JSON and change report.
  release --run-id ID --statement-id SID  manual recovery of a stuck request. Shows the
         record; with --operator, --reason and --confirm-release SID it records the
         decision so a NEW run may include the file. It never sends anything.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

from services import openai_sales_candidates as candidates  # noqa: E402
from services import openai_sales_extraction as provider  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", help=f"candidate database (default {candidates.DEFAULT_DB})")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--manifest", required=True)
    create.add_argument("--max-items", type=int, default=20)
    run = commands.add_parser("run")
    run.add_argument("--run-id", required=True)
    run.add_argument("--confirm-live", action="store_true")
    run.add_argument(
        "--allow-resubmit",
        action="store_true",
        help="resend files already completed; never processing, submitting or uncertain ones",
    )
    release = commands.add_parser("release")
    release.add_argument("--run-id", required=True)
    release.add_argument("--statement-id", required=True)
    release.add_argument("--operator")
    release.add_argument("--reason")
    release.add_argument("--confirm-release", metavar="STATEMENT_ID")
    status = commands.add_parser("status")
    status.add_argument("--run-id", required=True)
    show = commands.add_parser("show")
    show.add_argument("--run-id", required=True)
    show.add_argument("--statement-id", required=True)
    args = parser.parse_args(argv)

    # Variables already in the environment win over .env.
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    store = candidates.CandidateStore(args.db)

    try:
        if args.command == "create":
            with open(args.manifest, newline="", encoding="utf-8-sig") as handle:
                rows = [(r["statement_id"], r["file_path"]) for r in csv.DictReader(handle)]
            run_id = store.create_run(rows, provider.load_config(), args.max_items)
            print(run_id)
        elif args.command == "run":
            if not args.confirm_live:
                print("Refusing to call OpenAI without --confirm-live.", file=sys.stderr)
                return 2
            summary = candidates.process_run(store, args.run_id, allow_resubmit=args.allow_resubmit)
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        elif args.command == "status":
            summary = store.summary(args.run_id)
            summary["items"] = [
                {k: i[k] for k in ("statement_id", "status", "failure_classification", "failure_detail",
                                   "request_id", "client_request_id", "submitted_at", "released_at",
                                   "returned_service_tier", "total_tokens", "total_cost_usd",
                                   "duration_seconds")}
                for i in store.items(args.run_id)
            ]
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            item = next((i for i in store.items(args.run_id) if i["statement_id"] == args.statement_id), None)
            if item is None:
                print("No such item.", file=sys.stderr)
                return 1
            if args.command == "release":
                print(f"previous status : {item['status']}")
                print(f"submitted at    : {item['submitted_at'] or 'never recorded as sent'}")
                print(f"OpenAI request  : {item['request_id'] or 'none received'}")
                print(f"client request  : {item['client_request_id'] or 'none'}")
                if not (args.operator and args.reason and args.confirm_release):
                    print(
                        "Nothing changed. Check OpenAI's logs first, then repeat with --operator, "
                        "--reason and --confirm-release <statement id>.",
                        file=sys.stderr,
                    )
                    return 2
                config = provider.load_config()
                store.release(
                    args.run_id,
                    args.statement_id,
                    operator=args.operator,
                    reason=args.reason,
                    confirm=args.confirm_release,
                    min_age_seconds=config.timeout_seconds + 60,
                )
                print("Released. Nothing was sent; create a new run to submit this file.")
                return 0
            print(json.dumps(
                {
                    "label": candidates.NOT_PROMOTED_LABEL,
                    "status": item["status"],
                    "model_json": json.loads(item["candidate_json"] or "null"),
                    "normalised_statement": json.loads(item["statement_json"] or "null"),
                    "normalisation_report": json.loads(item["diagnostics_json"] or "null"),
                },
                indent=2,
                ensure_ascii=False,
            ))
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
