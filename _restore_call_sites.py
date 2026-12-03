"""Report and restore missing call-sites for reinserted ours-only helpers."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

PATH = Path("services/sales_statement_extractor.py")

CALLS = [
    "_promote_rejected_footer_qty_as_values(",
    "_saleable_apply_blank_bal_derive(",
    "_parse_opg_inw_out_clg_values_statement(",
    "_saleable_nt_pur_sale_column_map(",
    "_saleable_fix_truncated_pack(",
]


def contexts(src: str, needle: str, radius: int = 12) -> list[tuple[int, str]]:
    out = []
    start = 0
    while True:
        i = src.find(needle, start)
        if i < 0:
            break
        # skip the def itself
        line_start = src.rfind("\n", 0, i) + 1
        line = src[line_start : src.find("\n", i)]
        if line.lstrip().startswith("def "):
            start = i + len(needle)
            continue
        lineno = src[:i].count("\n") + 1
        # grab surrounding lines
        ls = src[:i].count("\n")
        lines = src.splitlines()
        a = max(0, ls - radius)
        b = min(len(lines), ls + radius + 1)
        chunk = "\n".join(lines[a:b])
        out.append((lineno, chunk))
        start = i + len(needle)
    return out


def main() -> int:
    ours = subprocess.check_output(
        ["git", "show", "HEAD:services/sales_statement_extractor.py"],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    work = PATH.read_text(encoding="utf-8", errors="replace")

    for needle in CALLS:
        print("=" * 72)
        print("NEEDLE", needle)
        oc = contexts(ours, needle)
        wc = contexts(work, needle)
        print(f"ours call-sites={len(oc)} work call-sites={len(wc)}")
        for ln, chunk in oc:
            # fingerprint a unique nearby line
            print(f"\n--- HEAD @{ln} ---")
            print(chunk)
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
