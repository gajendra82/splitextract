"""HTTP client for the VodoCLM secondary-sales portal.

Everything here was mapped from the live pages:
  POST /login                         login_name, password, timezone, _token
  GET  /secondary-sales/{id}          statement detail (links to its batch)
  GET  /secondary-sales/{id}/download-json   stored extraction
  GET  /secondary-sales/batches/{b}/files    uploaded files table
  GET  /secondary-sales/files/{uuid}/download
  POST /secondary-sales/reprocess/{id}       async; returns status_url to poll
  POST /secondary-sales/{id}  _method=DELETE deletion_reason_code, deletion_reason
"""

from __future__ import annotations

import html as htmllib
import json
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

import requests

DELETE_REASONS = ("poor_image_quality", "not_complete_data", "other")

_TOKEN_RE = re.compile(r'name="_token"\s+value="([^"]+)"')
_META_TOKEN_RE = re.compile(r'<meta\s+name="csrf-token"\s+content="([^"]+)"')


class SiteError(RuntimeError):
    pass


class SiteClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: int = 120):
        if not username or not password:
            raise SiteError(
                "GS_USERNAME / GS_PASSWORD are not set. Add them to .env (see .env.example)."
            )
        self.base = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "stockist-audit/1.0"
        self._logged_in = False

    # ------------------------------------------------------------------ auth
    def login(self) -> None:
        r = self.s.get(f"{self.base}/login", timeout=self.timeout)
        r.raise_for_status()
        token = self._token(r.text)
        r = self.s.post(
            f"{self.base}/login",
            data={
                "_token": token,
                "timezone": "Asia/Kolkata",
                "login_name": self.username,
                "password": self.password,
            },
            allow_redirects=False,
            timeout=self.timeout,
        )
        loc = r.headers.get("Location", "")
        if r.status_code not in (302, 303) or loc.rstrip("/").endswith("/login"):
            raise SiteError("Login failed: check GS_USERNAME / GS_PASSWORD.")
        self._logged_in = True

    def _get(self, path: str, **kw) -> requests.Response:
        if not self._logged_in:
            self.login()
        url = path if path.startswith("http") else f"{self.base}{path}"
        for attempt in range(2):
            r = self.s.get(url, allow_redirects=False, timeout=self.timeout, **kw)
            if r.status_code in (301, 302) and "/login" in r.headers.get("Location", ""):
                if attempt == 0:
                    self.login()
                    continue
                raise SiteError(f"Session rejected for {url}")
            if r.status_code in (301, 302):
                raise SiteError(f"{url} redirected to {r.headers.get('Location')}")
            r.raise_for_status()
            return r
        raise SiteError(f"GET failed: {url}")

    @staticmethod
    def _token(page: str) -> str:
        m = _TOKEN_RE.search(page) or _META_TOKEN_RE.search(page)
        if not m:
            raise SiteError("CSRF token not found on page")
        return m.group(1)

    # ------------------------------------------------------------- explorer
    @staticmethod
    def fetch_cube(explorer_url: str, timeout: int = 120) -> dict:
        """Public coverage cube behind explorer.html (no login needed)."""
        r = requests.get(f"{explorer_url}/cube.js", timeout=timeout,
                         params={"v": str(int(time.time()))})
        r.raise_for_status()
        text = r.text
        return json.loads(text[text.index("{"): text.rindex("}") + 1])

    # ------------------------------------------------------------ statements
    def statement_page(self, sid: int) -> str:
        return self._get(f"/secondary-sales/{sid}").text

    def statement_json(self, sid: int) -> dict:
        r = self._get(f"/secondary-sales/{sid}/download-json")
        try:
            return r.json()
        except ValueError as exc:
            raise SiteError(f"Statement {sid}: download-json did not return JSON") from exc

    def statement_meta(self, sid: int, page: Optional[str] = None) -> dict:
        page = page if page is not None else self.statement_page(sid)
        batch = re.search(r"/secondary-sales/batches/(\d+)/files", page)
        validation = re.search(
            r"Stock Statement Validation.*?badge bg-\w+\">([A-Z ]+)<", page, re.S
        )
        counts = {}
        for label in ("Total", "Valid", "Invalid", "Warning", "Unmapped"):
            m = re.search(rf"<strong>{label}:</strong>\s*([\d,]+)", page)
            if m:
                counts[label.lower()] = int(m.group(1).replace(",", ""))
        return {
            "batch_id": int(batch.group(1)) if batch else None,
            "validation": validation.group(1).strip() if validation else None,
            "validation_counts": counts,
        }

    def batch_files(self, batch_id: int) -> List[dict]:
        page = self._get(f"/secondary-sales/batches/{batch_id}/files").text
        files = []
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.S):
            dl = re.search(r'href="([^"]*/secondary-sales/files/([0-9a-f-]+)/download)"', row)
            if not dl:
                continue
            cells = [
                htmllib.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
            ]
            files.append({
                "name": cells[0] if cells else dl.group(2),
                "type": cells[1] if len(cells) > 1 else "",
                "size": cells[2] if len(cells) > 2 else "",
                "uploaded": cells[3] if len(cells) > 3 else "",
                "status": cells[4] if len(cells) > 4 else "",
                "uuid": dl.group(2),
                "download_url": htmllib.unescape(dl.group(1)),
            })
        return files

    def download(self, url: str, dest: Path) -> Path:
        try:
            r = self._get(url, stream=True)
        except SiteError as exc:
            # The portal now serves files from Azure blob storage through a
            # signed (SAS) redirect; follow it without the portal session.
            loc = str(exc).split(" redirected to ", 1)
            if len(loc) != 2 or not loc[1].startswith("https://"):
                raise
            r = requests.get(loc[1], stream=True, timeout=self.timeout)
            r.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
        return dest

    # ------------------------------------------------------- write actions
    def reprocess(self, sid: int, wait: bool = True, max_wait: int = 900) -> dict:
        page = self.statement_page(sid)
        token = self._token(page)
        r = self.s.post(
            f"{self.base}/secondary-sales/reprocess/{sid}",
            data={"_token": token},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
                     "X-CSRF-TOKEN": token},
            timeout=self.timeout,
        )
        try:
            body = r.json()
        except ValueError:
            body = {"raw": r.text[:500]}
        body["http_status"] = r.status_code
        if not wait or not body.get("async") or not body.get("status_url"):
            return body
        started = time.time()
        status_url = body["status_url"]
        while time.time() - started < max_wait:
            time.sleep(8)
            pr = self.s.get(status_url, headers={"Accept": "application/json",
                                                 "X-Requested-With": "XMLHttpRequest"},
                            timeout=self.timeout)
            try:
                st = pr.json()
            except ValueError:
                continue
            if st.get("status") in ("completed", "failed") or (
                st.get("success") and st.get("redirect") and st.get("async") is False
            ):
                st["http_status"] = pr.status_code
                st["elapsed_sec"] = round(time.time() - started)
                return st
        return {"status": "timeout", "status_url": status_url, "elapsed_sec": max_wait}

    def delete(self, sid: int, reason_code: str, reason: str = "") -> dict:
        if reason_code not in DELETE_REASONS:
            raise SiteError(f"reason_code must be one of {DELETE_REASONS}")
        if reason_code == "other" and not reason.strip():
            raise SiteError("reason text is required when reason_code is 'other'")
        page = self.statement_page(sid)
        token = self._token(page)
        r = self.s.post(
            f"{self.base}/secondary-sales/{sid}",
            data={"_token": token, "_method": "DELETE",
                  "deletion_reason_code": reason_code, "deletion_reason": reason},
            allow_redirects=False,
            timeout=self.timeout,
        )
        accepted = r.status_code in (200, 302, 303)
        # Confirm: the statement page should be gone (404) or redirect away.
        gone = False
        try:
            chk = self.s.get(f"{self.base}/secondary-sales/{sid}", allow_redirects=False,
                             timeout=self.timeout)
            gone = chk.status_code in (404, 410) or (
                chk.status_code in (301, 302)
                and f"/secondary-sales/{sid}" not in chk.headers.get("Location", "")
            )
        except requests.RequestException:
            pass
        # Laravel answers refusals with a 302 back to the page too, so only a
        # statement that is really gone counts as deleted.
        return {"http_status": r.status_code, "ok": accepted and gone, "accepted": accepted,
                "confirmed_gone": gone,
                "location": r.headers.get("Location")}
