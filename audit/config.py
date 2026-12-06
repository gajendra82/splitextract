"""Settings for the audit tool. Secrets come from .env, never from code."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

ROOT = Path(__file__).resolve().parent.parent

if load_dotenv is not None:
    load_dotenv(ROOT / ".env")

DIVISIONS = {
    "ZL": "ZL", "ZEAL": "ZL",
    "ZA": "ZA", "ZANDRA": "ZA",
    "OTX": "OTX", "OTC": "OTX", "OTC-RX": "OTX",
}
DIVISION_NAMES = {"ZL": "ZEAL", "ZA": "ZANDRA", "OTX": "OTC-Rx"}

MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


@dataclass(frozen=True)
class Settings:
    base_url: str
    username: str
    password: str
    explorer_url: str
    local_api: str
    runs_dir: Path


def settings() -> Settings:
    base = os.getenv("GS_BASE_URL", "https://himalaya.globalspace.in").rstrip("/")
    return Settings(
        base_url=base,
        username=os.getenv("GS_USERNAME", ""),
        password=os.getenv("GS_PASSWORD", ""),
        explorer_url=os.getenv(
            "GS_EXPLORER_URL",
            f"{base}/storage/exports/oct-upload-explorer",
        ).rstrip("/"),
        local_api=os.getenv("AUDIT_LOCAL_API", "http://127.0.0.1:8001").rstrip("/"),
        runs_dir=Path(os.getenv("AUDIT_RUNS_DIR", str(ROOT / "audit_runs"))),
    )


def normalize_division(value: str) -> str:
    key = (value or "").strip().upper()
    if key not in DIVISIONS:
        raise SystemExit(f"Unknown division {value!r}. Use one of: ZEAL/ZL, ZANDRA/ZA, OTX.")
    return DIVISIONS[key]


def normalize_month(value: str) -> str:
    """'oct', 'Oct 2026', '2026-10', '10' -> '2026-10' style key (year may be None)."""
    text = (value or "").strip().upper()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.fullmatch(r"([A-Z]{3})[A-Z]*[\s-]*(\d{4})?", text)
    if m and m.group(1) in MONTHS:
        month = MONTHS[m.group(1)]
        return f"{m.group(2) or '*'}-{month:02d}"
    if text.isdigit() and 1 <= int(text) <= 12:
        return f"*-{int(text):02d}"
    raise SystemExit(f"Cannot read month {value!r}. Use e.g. oct, 2026-10.")


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").upper()[:60]
