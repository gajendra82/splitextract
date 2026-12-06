"""Run state (state.json is the source of truth) and the Excel tracker.

Statuses
  PENDING          not checked yet
  PASS             portal extraction matches the uploaded document
  FAIL             mismatch found, not fixed yet
  FIXED_LOCAL      extractor fixed; local API / Postman now matches (needs deploy + reprocess)
  REPROCESSED_PASS reprocessed on the portal after deploy, now matches
  REPROCESS_FAIL   reprocessed on the portal, still wrong
  REVIEW           unsure - needs a human look
  DELETE_PROPOSED  bad/half/unreadable upload; waiting for delete --apply
  DELETED          deleted on the portal (reason kept in Deleted sheet)
  SKIPPED          intentionally not audited (note says why)
"""

from __future__ import annotations

import json
import os
import threading
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

STATUSES = ("PENDING", "PASS", "FAIL", "FIXED_LOCAL", "REPROCESSED_PASS", "REPROCESS_FAIL",
            "REVIEW", "DELETE_PROPOSED", "DELETED", "SKIPPED")
OPEN_STATUSES = ("PENDING",)
REPROCESS_STATUSES = ("FAIL", "FIXED_LOCAL", "REPROCESS_FAIL")      # "Reprocess Later" sheet
REPROCESS_READY = ("FIXED_LOCAL", "REPROCESS_FAIL")                  # allowed on the live portal
CHECKABLE = ("PENDING", "PASS", "FAIL", "REVIEW")                     # check may change these

_FILL = {
    "PASS": "C6EFCE", "REPROCESSED_PASS": "A9D08E", "FAIL": "FFC7CE", "REPROCESS_FAIL": "FF9999",
    "FIXED_LOCAL": "FFEB9C", "REVIEW": "FCE4D6", "DELETE_PROPOSED": "F4B084", "DELETED": "BFBFBF",
    "SKIPPED": "D9D9D9", "PENDING": "FFFFFF",
}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Run:
    def __init__(self, run_dir: Path):
        self.dir = Path(run_dir)
        self.state_path = self.dir / "state.json"
        self.data = json.loads(self.state_path.read_text(encoding="utf-8"))

    # --------------------------------------------------------------- create
    @classmethod
    def create_or_merge(cls, run_dir: Path, queue: dict) -> "Run":
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / "state.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
        else:
            data = {"created_at": now(), "statements": {}, "deleted": [], "log": []}
        data.update({k: queue[k] for k in ("month", "month_key", "cube_refreshed_at", "division", "agm")})
        data["not_uploaded"] = queue["not_uploaded"]
        data["order"] = [e["id"] for e in queue["statements"]]
        known = data["statements"]
        added = 0
        for e in queue["statements"]:
            key = str(e["id"])
            if key in known:
                known[key].update({k: v for k, v in e.items()})  # refresh portal facts
            else:
                known[key] = {**e, "status": "PENDING", "note": "", "history": []}
                added += 1
        data["log"].append({"at": now(), "event": "queue", "added": added, "total": len(known)})
        _atomic_write(path, data)
        run = cls(run_dir)
        run.added = added
        return run

    # ---------------------------------------------------------------- query
    def get(self, sid: int) -> dict:
        key = str(sid)
        if key not in self.data["statements"]:
            raise SystemExit(f"Statement {sid} is not in this run's queue ({self.dir.name}).")
        return self.data["statements"][key]

    def ordered(self) -> List[dict]:
        st = self.data["statements"]
        seen = [st[str(i)] for i in self.data.get("order", []) if str(i) in st]
        extra = [v for k, v in st.items() if int(k) not in set(self.data.get("order", []))]
        return seen + extra

    def next_pending(self, skip_duplicates: bool = False) -> Optional[dict]:
        for e in self.ordered():
            if e["status"] in OPEN_STATUSES and not (skip_duplicates and e.get("duplicate")):
                return e
        return None

    def counts(self) -> Dict[str, int]:
        out = {s: 0 for s in STATUSES}
        for e in self.data["statements"].values():
            out[e["status"]] = out.get(e["status"], 0) + 1
        return out

    def statement_dir(self, sid: int) -> Path:
        return self.dir / "statements" / str(sid)

    # ---------------------------------------------------------------- write
    _lock = threading.RLock()

    def reload(self) -> None:
        """Re-read state.json so a long command never overwrites newer changes."""
        self.data = json.loads(self.state_path.read_text(encoding="utf-8"))

    def update(self, sid: int, **fields) -> dict:
        with self._lock:
            return self._update(sid, **fields)

    def _update(self, sid: int, **fields) -> dict:
        self.reload()
        e = self.get(sid)
        status = fields.get("status")
        if status and status not in STATUSES:
            raise SystemExit(f"Unknown status {status}. Use: {', '.join(STATUSES)}")
        if status and status != e.get("status"):
            e.setdefault("history", []).append({"at": now(), "from": e.get("status"), "to": status,
                                                "note": fields.get("note", "")})
        e.update(fields)
        e["updated_at"] = now()
        self.save()
        return e

    def add_deleted(self, record: dict) -> None:
        self.reload()
        self.data.setdefault("deleted", []).append(record)
        self.save()

    def save(self) -> None:
        with self._lock:
            _atomic_write(self.state_path, self.data)
            if not getattr(self, "defer_excel", False):
                self.export_excel()

    # ---------------------------------------------------------------- excel
    def export_excel(self) -> Path:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        bold = Font(bold=True)

        def sheet(ws, headers, rows, widths=None, status_col=None):
            ws.append(headers)
            for c in ws[1]:
                c.font = bold
            for r in rows:
                ws.append(r)
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for i, h in enumerate(headers, 1):
                w = (widths or {}).get(h, min(max(len(h) + 2, 10), 40))
                ws.column_dimensions[get_column_letter(i)].width = w
            if status_col is not None:
                for row in ws.iter_rows(min_row=2, min_col=status_col, max_col=status_col):
                    c = row[0]
                    color = _FILL.get(str(c.value))
                    if color:
                        c.fill = PatternFill("solid", start_color=color, end_color=color)
            for row in ws.iter_rows(min_row=2):
                for c in row:
                    c.alignment = Alignment(vertical="top", wrap_text=False)

        # Summary
        ws = wb.active
        ws.title = "Summary"
        d = self.data
        ws.append(["Month", d.get("month")])
        ws.append(["Division", d.get("division")])
        ws.append(["AGM", d.get("agm")])
        ws.append(["Explorer refreshed", d.get("cube_refreshed_at")])
        ws.append(["Tracker updated", now()])
        ws.append([])
        ws.append(["Status", "Count"])
        for s, n in self.counts().items():
            ws.append([s, n])
            c = ws.cell(row=ws.max_row, column=1)
            c.fill = PatternFill("solid", start_color=_FILL.get(s, "FFFFFF"), end_color=_FILL.get(s, "FFFFFF"))
        ws.append([])
        ws.append(["ZM", "RM", "Total", "PASS", "FAIL", "FIXED_LOCAL", "DELETED/PROPOSED", "PENDING"])
        agg: Dict[tuple, Dict[str, int]] = {}
        for e in self.ordered():
            a = agg.setdefault((e["zm"], e["rm"]), {"t": 0, "p": 0, "f": 0, "x": 0, "d": 0, "o": 0})
            a["t"] += 1
            s = e["status"]
            a["p"] += s in ("PASS", "REPROCESSED_PASS")
            a["f"] += s in ("FAIL", "REPROCESS_FAIL", "REVIEW")
            a["x"] += s == "FIXED_LOCAL"
            a["d"] += s in ("DELETED", "DELETE_PROPOSED")
            a["o"] += s == "PENDING"
        for (zm, rm), a in agg.items():
            ws.append([zm, rm, a["t"], a["p"], a["f"], a["x"], a["d"], a["o"]])
        for col, w in zip("ABCDEFGH", (42, 42, 8, 8, 8, 12, 18, 10)):
            ws.column_dimensions[col].width = w
        for r in (1, 2, 3, 4, 5, 7):
            ws.cell(row=r, column=1).font = bold

        # Statements
        headers = ["Statement ID", "Status", "ZM", "RM", "Team", "Stockist Code", "Stockist",
                   "File", "Kind", "Uploader", "Uploaded At", "Portal Status", "Duplicate",
                   "Portal Sales Value", "Primary Value", "Secondary Value", "Gap", "Truth Result", "Site Sanity Issues", "Local Result",
                   "Postman Result", "Fix / Note", "Updated At", "Portal Link"]
        base = None
        try:
            from audit.config import settings
            base = settings().base_url
        except Exception:
            pass
        rows = []
        for e in self.ordered():
            rows.append([
                e["id"], e["status"], e.get("zm"), e.get("rm"), e.get("team"), e.get("stockist_code"),
                e.get("stockist"), e.get("file"), e.get("kind"), e.get("uploader"), e.get("uploaded_at"),
                e.get("portal_status"), "yes" if e.get("duplicate") else "",
                e.get("portal_sales_value"), e.get("primary_value"), e.get("secondary_value"),
                e.get("gap"), e.get("truth_result", ""), e.get("site_sanity", ""),
                e.get("local_result", ""), e.get("postman_result", ""), e.get("note", ""),
                e.get("updated_at", ""), f"{base}/secondary-sales/{e['id']}" if base else "",
            ])
        ws = wb.create_sheet("Statements")
        sheet(ws, headers, rows, {"ZM": 34, "RM": 34, "Team": 24, "Stockist": 34, "File": 30,
                                  "Truth Result": 50, "Local Result": 50, "Fix / Note": 50,
                                  "Site Sanity Issues": 30, "Portal Link": 45}, status_col=2)

        # Reprocess list
        ws = wb.create_sheet("Reprocess Later")
        rp = [r for r in rows if r[1] in REPROCESS_STATUSES]
        sheet(ws, headers, rp, {"ZM": 34, "RM": 34, "Stockist": 34, "Truth Result": 50,
                                "Fix / Note": 50, "Portal Link": 45}, status_col=2)

        # Deleted
        ws = wb.create_sheet("Deleted")
        dh = ["Statement ID", "State", "Reason Code", "Reason", "ZM", "RM", "Team", "Stockist",
              "File", "Uploader", "Proposed At", "Deleted At", "Portal Response"]
        drows = []
        for e in self.ordered():
            if e["status"] == "DELETE_PROPOSED":
                drows.append([e["id"], "PROPOSED", e.get("delete_reason_code"), e.get("delete_reason"),
                              e.get("zm"), e.get("rm"), e.get("team"), e.get("stockist"), e.get("file"),
                              e.get("uploader"), e.get("delete_proposed_at"), "", ""])
        for rec in d.get("deleted", []):
            drows.append([rec.get("id"), "DELETED", rec.get("reason_code"), rec.get("reason"),
                          rec.get("zm"), rec.get("rm"), rec.get("team"), rec.get("stockist"),
                          rec.get("file"), rec.get("uploader"), rec.get("proposed_at"),
                          rec.get("deleted_at"), json.dumps(rec.get("response"))])
        sheet(ws, dh, drows, {"Reason": 50, "ZM": 30, "RM": 30, "Stockist": 34, "File": 30,
                              "Portal Response": 40})

        # Not uploaded
        ws = wb.create_sheet("Not Uploaded")
        nu = d.get("not_uploaded") or []
        sheet(ws, ["ZM", "RM", "Team", "Stockist Code", "Stockist", "Active"],
              [[n["zm"], n["rm"], n["team"], n["stockist_code"], n["stockist"], "yes" if n["active"] else "no"]
               for n in nu], {"ZM": 34, "RM": 34, "Team": 24, "Stockist": 40})

        out = self.dir / "tracker.xlsx"
        try:
            wb.save(out)
        except PermissionError:
            out = self.dir / "tracker_copy.xlsx"
            try:
                wb.save(out)
                print("[tracker] tracker.xlsx is open in Excel - wrote tracker_copy.xlsx; "
                      "close Excel and the next save updates tracker.xlsx.")
            except PermissionError:
                print("[tracker] tracker.xlsx and tracker_copy.xlsx are both open - state.json saved, Excel not.")
        return out


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, path)
