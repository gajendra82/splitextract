"""Build the ordered audit queue from the explorer cube.

Cube layout (from explorer.html):
  teams[i]      = [div, hq_code, hq_name, rm, zm, agm, gm]
  stockists[i]  = [code, name, active, uploaded, ...]
  statements[i] = [id, file, kind, ext, uploader, uploader_id, on_behalf,
                   stockist_db_id, status, dup, sales, secondary, products,
                   created, multi, pages, linked]
  f.t / f.s / f.u = per-fact-row index into teams / stockists / statements (-1 = none)

Hierarchy on the portal is AGM -> ZM -> RM -> team (HQ) -> stockist -> statement.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from audit.config import DIVISION_NAMES


def _name_tokens(text: str) -> List[str]:
    head = (text or "").upper().split("-AGM")[0].split("-ZM")[0].split("-RM")[0]
    return [t for t in head.replace(".", " ").split() if t]


def match_person(label: str, query: str) -> bool:
    """'RITESH DIXIT' matches 'RITESH KUMAR DIXIT-AGM-MUMBAI'."""
    want = [t for t in query.upper().replace("-", " ").split() if t not in {"AGM", "ZM", "RM"}]
    have = set(_name_tokens(label)) | set((label or "").upper().replace("-", " ").split())
    return bool(want) and all(t in have for t in want)


def list_agms(cube: dict, division: str = "") -> Dict[str, Tuple[str, int]]:
    """{agm_label: (division, team_count)}"""
    out: Dict[str, Tuple[str, int]] = {}
    for t in cube["teams"]:
        if division and t[0] != division:
            continue
        div, n = out.get(t[5], (t[0], 0))
        out[t[5]] = (div, n + 1)
    return out


def build_queue(cube: dict, division: str, agm_query: str) -> dict:
    teams, stockists, statements = cube["teams"], cube["stockists"], cube["statements"]
    f = cube["f"]

    agm_matches = sorted({t[5] for t in teams if t[0] == division and match_person(t[5], agm_query)})
    if not agm_matches:
        elsewhere = sorted({f"{t[5]} ({DIVISION_NAMES.get(t[0], t[0])})"
                            for t in teams if match_person(t[5], agm_query)})
        in_div = sorted(list_agms(cube, division))
        msg = [f"No AGM matching {agm_query!r} in division {DIVISION_NAMES.get(division, division)}."]
        if elsewhere:
            msg.append("Found in other divisions: " + "; ".join(elsewhere))
        msg.append("AGMs in this division: " + "; ".join(in_div))
        raise SystemExit("\n".join(msg))
    if len(agm_matches) > 1:
        raise SystemExit("AGM query is ambiguous: " + "; ".join(agm_matches))
    agm = agm_matches[0]

    team_idx = {i for i, t in enumerate(teams) if t[0] == division and t[5] == agm}

    by_stmt: Dict[int, dict] = {}
    linked_stockists: Dict[Tuple[int, int], bool] = {}
    for row in range(len(f["t"])):
        ti, si, ui = f["t"][row], f["s"][row], f["u"][row]
        if ti not in team_idx:
            continue
        if si >= 0:
            linked_stockists.setdefault((ti, si), False)
        if ui < 0:
            continue
        if si >= 0:
            linked_stockists[(ti, si)] = True
        st = statements[ui]
        sid = int(st[0])
        t = teams[ti]
        stk = stockists[si] if si >= 0 else [None, "(team-level, no stockist)"]
        entry = by_stmt.get(sid)
        team_label = f"{t[2]} ({t[0]}-{t[1]})"
        if entry is None:
            by_stmt[sid] = {
                "id": sid,
                "division": DIVISION_NAMES.get(t[0], t[0]),
                "agm": t[5], "zm": t[4], "rm": t[3], "team": team_label,
                "stockist_code": stk[0], "stockist": stk[1],
                "stockist_db_id": st[7],
                "file": st[1], "kind": st[2], "ext": st[3],
                "uploader": st[4], "on_behalf": st[6],
                "portal_status": st[8], "duplicate": bool(st[9]),
                "portal_sales_value": st[10], "portal_secondary_value": st[11],
                "portal_products": st[12], "uploaded_at": st[13],
                "multi_page": bool(st[14]), "pages": st[15],
                "other_teams": [],
            }
        elif team_label != entry["team"] and team_label not in entry["other_teams"]:
            entry["other_teams"].append(team_label)

    order = sorted(by_stmt.values(), key=lambda e: (
        e["zm"] or "", e["rm"] or "", e["team"], e["stockist"] or "", e["id"]))

    not_uploaded = []
    for (ti, si), has in sorted(linked_stockists.items()):
        if has:
            continue
        t, stk = teams[ti], stockists[si]
        not_uploaded.append({"zm": t[4], "rm": t[3], "team": f"{t[2]} ({t[0]}-{t[1]})",
                             "stockist_code": stk[0], "stockist": stk[1],
                             "active": bool(stk[2])})
    not_uploaded.sort(key=lambda e: (e["zm"] or "", e["rm"] or "", e["team"], e["stockist"] or ""))

    return {
        "month": cube["meta"].get("month"),
        "month_key": cube["meta"].get("month_key"),
        "cube_refreshed_at": cube["meta"].get("refreshed_at"),
        "division": DIVISION_NAMES.get(division, division),
        "agm": agm,
        "statements": order,
        "not_uploaded": not_uploaded,
    }


def tree_summary(queue: dict) -> str:
    lines = [f"{queue['division']} / {queue['agm']}  ({queue['month']})"]
    tree: Dict[str, Dict[str, Dict[str, int]]] = {}
    for e in queue["statements"]:
        tree.setdefault(e["zm"], {}).setdefault(e["rm"], {}).setdefault(e["team"], 0)
        tree[e["zm"]][e["rm"]][e["team"]] += 1
    for zm, rms in tree.items():
        lines.append(f"  ZM {zm}  [{sum(sum(t.values()) for t in rms.values())} statements]")
        for rm, tms in rms.items():
            lines.append(f"    RM {rm}  [{sum(tms.values())}]")
            for team, n in tms.items():
                lines.append(f"      Team {team}: {n}")
    lines.append(f"Total statements: {len(queue['statements'])}; "
                 f"linked stockists with no upload: {len(queue['not_uploaded'])}")
    return "\n".join(lines)
