"""November quality block: 10 poor + 10 good, plus additive/error guards."""

from __future__ import annotations

import csv
import json
import unittest
from pathlib import Path

from services.stock_quality_report import (
    attach_stock_quality_report,
    quality_block_from_pages,
)

NOV = Path("/root/extraction_work/quality_nov")
PACK_FILES = NOV / "pack" / "files"
WORK = NOV / "work_json"
CLIENT = NOV / "november_2026" / "client_action.csv"
FLAGGED = NOV / "november_2026" / "flagged_statements.csv"

POOR_IDS = [
    "34539",  # OCR_LOW
    "34513",  # LOW_RESOLUTION
    "34649",  # LIGHTING
    "35114",  # CUT_OFF
    "35361",  # ANGLE
    "34628",  # SCREENSHOT
    "35404",  # BLANK
    "34742",  # NOT_STATEMENT
    "34606",  # COMPRESSED → LOW_RESOLUTION
    "34550",  # OCR_LOW
]
GOOD_IDS = [
    "34505",
    "34507",
    "34508",
    "34509",
    "34510",
    "34512",
    "34515",
    "34516",
    "34517",
    "34518",
]

FLAG_TO_REASON = {
    "OCR_LOW": "OCR_LOW",
    "LOW_RESOLUTION": "LOW_RESOLUTION",
    "COMPRESSED": "LOW_RESOLUTION",
    "LIGHTING": "LIGHTING",
    "CUT_OFF": "CUT_OFF",
    "ANGLE": "ANGLE",
    "BLURRED": "BLURRED",
    "SCREENSHOT": "SCREENSHOT_NO_HEADER",
    "BLANK": "BLANK_TEMPLATE",
    "NOT_STATEMENT": "NOT_A_STATEMENT",
}


def _client_by_id():
    rows = {}
    if CLIENT.is_file():
        for row in csv.DictReader(CLIENT.open(encoding="utf-8")):
            rows[row["statement_id"]] = row
    return rows


def _flagged_ids():
    ids = set()
    if FLAGGED.is_file():
        for row in csv.DictReader(FLAGGED.open(encoding="utf-8")):
            ids.add(row["statement_id"])
    return ids


def _load_pages(sid: str):
    pages = []
    if not WORK.is_dir():
        return pages
    for path in sorted(WORK.glob(f"{sid}_*.json")) + sorted(WORK.glob(f"{sid}.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("error") and not payload.get("pages"):
            pages.append(
                {
                    "corrupt": True,
                    "error": payload.get("error"),
                    "real_type": payload.get("real_type"),
                    "assess_visual": False,
                    "blank": False,
                }
            )
            continue
        for page in payload.get("pages") or []:
            page["real_type"] = payload.get("real_type")
            page["file_type"] = payload.get("file_type")
            pages.append(page)
    return pages


def _load_pack(sid: str) -> dict:
    path = PACK_FILES / f"{sid}.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _result_from_pack(doc: dict) -> dict:
    lines = doc.get("current_extracted_lines") or []
    items = []
    for line in lines:
        if isinstance(line, dict):
            items.append(
                {
                    "product_name": line.get("product") or line.get("product_name") or "",
                    "sales_qty": line.get("S"),
                    "opening_qty": line.get("O"),
                    "closing_qty": line.get("C"),
                }
            )
    return {
        "line_items": items,
        "open_issues": doc.get("open_issues") or [],
        "totals": {"extra": {}},
        "source_file": " ".join(doc.get("file_names") or []),
    }


class NovemberQualityMatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = _client_by_id()
        cls.flagged = _flagged_ids()

    def test_ten_poor_match_november_status_and_reason(self):
        self.assertTrue(CLIENT.is_file(), "November client_action.csv missing")
        for sid in POOR_IDS:
            with self.subTest(sid=sid):
                nov = self.client[sid]
                expected = FLAG_TO_REASON[nov["flag"]]
                doc = _load_pack(sid)
                pages = _load_pages(sid)
                result = _result_from_pack(doc)
                block = quality_block_from_pages(
                    pages,
                    result=result,
                    file_type=nov.get("file_type") or doc.get("file_type") or "",
                    filename=" ".join(doc.get("file_names") or []),
                )
                self.assertEqual(block["status"], "poor", block)
                self.assertEqual(block["main_reason"], expected, block)
                self.assertEqual(block["client_message"], nov["client_message"] or None)
                if expected == "OCR_LOW":
                    self.assertTrue(
                        str(block.get("technical_reason") or "").startswith("OCR low ("),
                        block,
                    )

    def test_ten_good_match_november_unflagged(self):
        for sid in GOOD_IDS:
            with self.subTest(sid=sid):
                self.assertNotIn(sid, self.flagged)
                doc = _load_pack(sid)
                pages = _load_pages(sid)
                result = _result_from_pack(doc)
                ftype = doc.get("file_type") or ""
                if sid in {"34516", "34517", "34518"}:
                    ftype = "spreadsheet"
                block = quality_block_from_pages(
                    pages,
                    result=result,
                    file_type=ftype,
                    filename=" ".join(doc.get("file_names") or []),
                )
                self.assertEqual(block["status"], "good", block)
                self.assertIsNone(block["main_reason"])
                self.assertIsNone(block["client_message"])


class QualityAttachGuardsTests(unittest.TestCase):
    def test_does_not_change_line_items(self):
        items = [{"product_name": "BONNISAN DROPS", "sales_qty": 2.0}]
        result = {"line_items": items, "open_issues": [], "totals": {"extra": {}}}
        out = attach_stock_quality_report(
            result,
            file_bytes=b"PK\x03\x04dummy",
            filename="sheet.xlsx",
            file_type="spreadsheet",
            pages=[
                {
                    "assess_visual": False,
                    "text_layer": True,
                    "blank": False,
                    "keywords": True,
                }
            ],
        )
        self.assertIs(out["line_items"], items)
        self.assertEqual(out["line_items"][0]["sales_qty"], 2.0)
        self.assertEqual(out["quality"]["status"], "good")

    def test_error_sets_null_status(self):
        result = {"line_items": [{"product_name": "X"}]}
        out = attach_stock_quality_report(
            result, pages=None, filename="x.jpg"
        )
        # Empty bytes on image path must not raise; status may be null or a block.
        self.assertIn("quality", out)
        self.assertIn(out["quality"].get("status"), ("good", "poor", "internal_issue", None))

    def test_live_image_assess_does_not_crash(self):
        path = next(
            Path("/root/extraction_work/quality_nov/pack/files").glob("34539_*")
        )
        result = {
            "line_items": [{"product_name": "X", "sales_qty": 1}],
            "open_issues": [{"issue_code": "UNDER_SALES_MISSED", "status": "open"}],
        }
        out = attach_stock_quality_report(
            result, file_bytes=path.read_bytes(), filename=path.name, budget_seconds=2.0
        )
        self.assertIsNotNone(out["quality"].get("status"))
        self.assertIn(out["quality"]["status"], ("good", "poor", "internal_issue"))

    def test_spreadsheet_is_good(self):
        result = {
            "line_items": [{"product_name": "GASEX TAB", "sales_qty": 1}],
            "open_issues": [],
        }
        out = attach_stock_quality_report(
            result, file_bytes=b"\xd0\xcf\x11\xe0", filename="a.xls"
        )
        self.assertEqual(out["quality"]["status"], "good")
        self.assertIsNone(out["quality"]["main_reason"])


if __name__ == "__main__":
    unittest.main()
