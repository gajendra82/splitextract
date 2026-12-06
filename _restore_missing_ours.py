"""Restore ours-only functions dropped outside conflict hunks during merge."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

PATH = Path("services/sales_statement_extractor.py")

MISSING = [
    "_apply_oric_footer_to_universal_totals",
    "_promote_rejected_footer_qty_as_values",
    "_saleable_nt_pur_sale_pairs_enabled",
    "_saleable_nt_pur_sale_column_map",
    "_saleable_fix_truncated_pack",
    "_saleable_blank_bal_derive_enabled",
    "_saleable_apply_blank_bal_derive",
    "_saleable_cell_is_blank_dash",
    "_is_opg_inw_out_clg_values_statement",
    "_parse_opg_inw_out_clg_values_statement",
]


def extract_def(src: str, name: str) -> str:
    m = re.search(rf"^def {re.escape(name)}\(.*?(?=^def |\Z)", src, re.M | re.S)
    if not m:
        raise SystemExit(f"missing def {name} in HEAD")
    block = m.group(0)
    # Keep trailing blank line separation tidy
    return block.rstrip() + "\n\n\n"


def main() -> int:
    ours = subprocess.check_output(
        ["git", "show", "HEAD:services/sales_statement_extractor.py"],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    work = PATH.read_text(encoding="utf-8", errors="replace")
    if "<<<<<<<" in work or ">>>>>>>" in work:
        raise SystemExit("conflict markers still present")

    already = [n for n in MISSING if f"def {n}(" in work]
    if already:
        print("already present:", already)

    need = [n for n in MISSING if f"def {n}(" not in work]
    print("need restore:", need)

    # Cluster 1: ORIC footer helpers before _apply_total_row_to_result
    c1 = [
        "_apply_oric_footer_to_universal_totals",
        "_promote_rejected_footer_qty_as_values",
    ]
    if any(n in need for n in c1):
        anchor = "\ndef _apply_total_row_to_result("
        if anchor not in work:
            raise SystemExit("anchor _apply_total_row_to_result not found")
        block = "".join(extract_def(ours, n) for n in c1 if n in need)
        work = work.replace(anchor, "\n" + block + "def _apply_total_row_to_result(", 1)
        print("inserted ORIC footer helpers")

    # Cluster 2: saleable helpers before _saleable_combo_pack_peel_enabled
    # (or before _saleable_pair_cells if combo missing)
    c2 = [
        "_saleable_nt_pur_sale_pairs_enabled",
        "_saleable_nt_pur_sale_column_map",
        "_saleable_fix_truncated_pack",
        "_saleable_blank_bal_derive_enabled",
        "_saleable_apply_blank_bal_derive",
    ]
    if any(n in need for n in c2):
        for cand in (
            "\ndef _saleable_combo_pack_peel_enabled(",
            "\ndef _saleable_pair_cells(",
        ):
            if cand in work:
                block = "".join(extract_def(ours, n) for n in c2 if n in need)
                work = work.replace(cand, "\n" + block + cand.lstrip("\n"), 1)
                print(f"inserted saleable helpers before {cand.strip()}")
                break
        else:
            raise SystemExit("no saleable insertion anchor")

    # Cluster 2b: blank-dash helper before _saleable_pair_cells
    if "_saleable_cell_is_blank_dash" in need:
        anchor = "\ndef _saleable_pair_cells("
        if anchor not in work:
            raise SystemExit("anchor _saleable_pair_cells not found")
        block = extract_def(ours, "_saleable_cell_is_blank_dash")
        # Avoid double-insert if already placed with c2 somehow
        if "def _saleable_cell_is_blank_dash(" not in work:
            work = work.replace(anchor, "\n" + block + "def _saleable_pair_cells(", 1)
            print("inserted _saleable_cell_is_blank_dash")

    # Cluster 3: OPG/INW/OUT/CLG parser before zandra vertical format
    c3 = [
        "_is_opg_inw_out_clg_values_statement",
        "_parse_opg_inw_out_clg_values_statement",
    ]
    if any(n in need for n in c3):
        anchor = "\ndef _is_zandra_opening_receipt_vertical_format("
        if anchor not in work:
            raise SystemExit("anchor _is_zandra_opening_receipt_vertical_format not found")
        block = "".join(extract_def(ours, n) for n in c3 if n in need)
        work = work.replace(
            anchor,
            "\n" + block + "def _is_zandra_opening_receipt_vertical_format(",
            1,
        )
        print("inserted OPG/INW/OUT/CLG helpers")

    still = [n for n in MISSING if f"def {n}(" not in work]
    if still:
        raise SystemExit(f"still missing after restore: {still}")

    # Also restore call-sites / wiring if HEAD references these and work lost them.
    # Check a few greppable call patterns from HEAD that should exist.
    for needle in (
        "_apply_oric_footer_to_universal_totals(",
        "_promote_rejected_footer_qty_as_values(",
        "_saleable_apply_blank_bal_derive(",
        "_parse_opg_inw_out_clg_values_statement(",
        "_is_opg_inw_out_clg_values_statement(",
        "_saleable_nt_pur_sale_column_map(",
        "_saleable_fix_truncated_pack(",
        "_saleable_cell_is_blank_dash(",
    ):
        in_ours = needle in ours
        in_work = needle in work
        # definition counts as one; call-sites are extra
        ours_count = ours.count(needle)
        work_count = work.count(needle)
        print(f"refs {needle}: ours={ours_count} work={work_count}")

    PATH.write_text(work, encoding="utf-8", newline="\n")
    print(f"wrote {PATH} lines={len(work.splitlines())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
