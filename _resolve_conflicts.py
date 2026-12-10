"""Resolve merge conflicts in sales_statement_extractor.py keeping both sides.

For all 12 conflict hunks, ours is a strict superset of theirs (theirs is
empty or a weaker subset). Take ours, then restore two pieces of ours-only
follow-on logic that git left in a mangled common-context state.
"""
from __future__ import annotations

import re
import subprocess
import sys


PATH = r"services/sales_statement_extractor.py"


def main() -> int:
    with open(PATH, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    conflict_re = re.compile(
        r"^<<<<<<< ours\n(.*?)^=+\n(.*?)^>>>>>>> theirs\n",
        re.M | re.S,
    )
    matches = list(conflict_re.finditer(text))
    print(f"Found {len(matches)} conflict blocks")
    if len(matches) != 12:
        print(f"ERROR: expected 12 conflicts, got {len(matches)}")
        return 1
    for i, m in enumerate(matches, 1):
        ours = m.group(1)
        theirs = m.group(2)
        print(
            f"  #{i}: ours={len(ours.splitlines())} lines, "
            f"theirs={len(theirs.splitlines())} lines"
        )

    # Take ours everywhere (superset of theirs).
    resolved = conflict_re.sub(lambda m: m.group(1), text)
    if "<<<<<<<" in resolved or ">>>>>>>" in resolved:
        print("ERROR: conflict markers remain after taking ours")
        return 1
    print("Cleared markers by taking ours")

    # Wire preserve_saleable / preserve_xls into the qty-footer elif (ours).
    old_elif = (
        "    elif (\n"
        "        preserve_prompt_datewise_footer_qty\n"
        "        or preserve_pack_rate_printed_qty\n"
        "        or preserve_main_stock_printed_qty\n"
        "    ):\n"
        '        if totals["extra"].get("sales_qty") is None:\n'
        '            totals["extra"]["sales_qty"] = sum_sales_qty\n'
        '        if totals["extra"].get("closing_qty") is None:\n'
        '            totals["extra"]["closing_qty"] = sum_closing_qty'
    )
    new_elif = (
        "    elif (\n"
        "        preserve_prompt_datewise_footer_qty\n"
        "        or preserve_pack_rate_printed_qty\n"
        "        or preserve_main_stock_printed_qty\n"
        "        or preserve_saleable_footer_qty\n"
        "        or preserve_xls_footer_qty\n"
        "    ):\n"
        '        if preserve_xls_footer_qty and totals.get("sales_qty") is not None:\n'
        '            totals["extra"]["sales_qty"] = totals.get("sales_qty")\n'
        '        elif totals["extra"].get("sales_qty") is None:\n'
        '            totals["extra"]["sales_qty"] = sum_sales_qty\n'
        '        if preserve_xls_footer_qty and totals.get("closing_qty") is not None:\n'
        '            totals["extra"]["closing_qty"] = totals.get("closing_qty")\n'
        '        elif totals["extra"].get("closing_qty") is None:\n'
        '            totals["extra"]["closing_qty"] = sum_closing_qty'
    )
    if old_elif not in resolved:
        print("ERROR: preserve elif block not found for wiring fix")
        return 1
    resolved = resolved.replace(old_elif, new_elif, 1)
    print("Fixed preserve_saleable/xls elif wiring")

    # Restore clean Firm/Company/Grand/Amt total-row block from HEAD.
    ours_full = subprocess.check_output(
        ["git", "show", "HEAD:services/sales_statement_extractor.py"],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    start_marker = (
        "                # Prefer last GRAND TOTAL qty; Amt rows update money only."
    )
    end_snip = (
        "                            logger.info(\n"
        '                                "STOCK_XLS_TOTAL_ROW label=%r grand=%s '
        'sales_qty=%s "\n'
        '                                "closing_qty=%s sales_value=%s '
        'closing_value=%s",\n'
        "                                _total_label,\n"
        "                                _is_grand,\n"
        '                                result["totals"].get("sales_qty"),\n'
        '                                result["totals"].get("closing_qty"),\n'
        '                                result["totals"].get("sales_value"),\n'
        '                                result["totals"].get("closing_value"),\n'
        "                            )\n"
        "            continue"
    )
    hi = ours_full.find(start_marker)
    if hi < 0:
        print("ERROR: start marker not in HEAD")
        return 1
    he = ours_full.find(end_snip, hi)
    if he < 0:
        print("ERROR: end snip not in HEAD")
        return 1
    he = he + len(end_snip)
    clean_block = ours_full[hi:he]
    print(f"Clean HEAD block: {len(clean_block.splitlines())} lines")

    company_idx = resolved.find("                _is_company = bool(")
    if company_idx < 0:
        print("ERROR: _is_company not found after ours take")
        return 1
    start_idx = resolved.rfind("                _is_grand = bool(", 0, company_idx)
    if start_idx < 0:
        print("ERROR: _is_grand not found before _is_company")
        return 1
    prefer = resolved.rfind("                # Prefer", 0, start_idx)
    if prefer >= 0 and start_idx - prefer < 200:
        start_idx = prefer

    end_marker = "            continue\n        if header_idx is not None:"
    end_idx = resolved.find(end_marker, start_idx)
    if end_idx < 0:
        print("ERROR: end marker not found in resolved file")
        return 1

    chunk = resolved[start_idx:end_idx]
    print(f"Mangled chunk to replace: {len(chunk.splitlines())} lines")
    if "_is_company" not in chunk:
        print("ERROR: unexpected chunk content")
        return 1

    resolved = (
        resolved[:start_idx]
        + clean_block
        + "\n"
        + resolved[end_idx + len("            continue\n") :]
    )

    if "<<<<<<<" in resolved or ">>>>>>>" in resolved:
        print("ERROR: conflict markers remain at end")
        return 1
    if re.search(r"^<<<<<<< ", resolved, re.M):
        print("ERROR: leftover <<<<<<<")
        return 1

    if "if _is_amt:" not in resolved or "_amt_src" not in resolved:
        print("ERROR: amt block missing after replace")
        return 1
    if "or preserve_saleable_footer_qty" not in resolved:
        print("ERROR: preserve_saleable not wired")
        return 1
    if "STOCK_XLS_COMPANY_TOTAL" not in resolved:
        print("ERROR: company total logging missing")
        return 1

    # Keep LF to match repo style for this large file.
    with open(PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(resolved)
    print(f"Wrote {PATH}, lines={len(resolved.splitlines())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
