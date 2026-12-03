"""Phase 0: can we download WPS share file bytes without the WPS app?"""
from __future__ import annotations

import re
from pathlib import Path

import requests

OUT = Path(__file__).resolve().parent
SID = "cbCaeb3ns1k9Jlww"
FILE_ID = "110091336314694"
GROUP_ID = "110088801099462"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def show(label: str, r: requests.Response) -> None:
    ct = r.headers.get("content-type", "")
    cd = r.headers.get("content-disposition", "")
    head = "".join(chr(b) if 32 <= b < 127 else "." for b in r.content[:100])
    print(
        f"{label} status={r.status_code} ct={ct} cd={cd} "
        f"len={len(r.content)} head={head!r}"
    )
    if (
        r.status_code == 200
        and "html" not in ct.lower()
        and len(r.content) > 50
        and not r.content.lstrip().startswith(b"<!DOCTYPE")
        and not r.content.lstrip().startswith(b"<html")
    ):
        path = OUT / f"fetched_{re.sub(r'[^A-Za-z0-9]+', '_', label)[:60]}.bin"
        path.write_bytes(r.content)
        print("  SAVED", path.name, "magic", r.content[:12])


def main() -> None:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "*/*"})

    for u in [
        f"https://ap.wps.com/cms/docs/d/{SID}?sa=601.1074&refer=bluetooth",
        f"https://go.wps.com/s948TTnqZ8Ml",
        f"https://ap.wps.com/l/{SID}",
    ]:
        r = s.get(u, timeout=60)
        print(
            "warm",
            r.status_code,
            r.url,
            r.headers.get("content-type"),
            len(r.content),
        )

    html = (OUT / "l_page.html").read_text(encoding="utf-8", errors="ignore")
    acl = re.search(r'"user_acl":\{[^}]+\}', html)
    login = re.search(r'"loginStatus":\w+', html)
    print("acl", acl.group(0) if acl else None)
    print("login", login.group(0) if login else None)
    print("has_fake_user", "fake_" in html)
    print("file_size_meta", re.search(r'"size":\d+', html))
    print("office_type", re.search(r'"office_type":"[^"]+"', html))
    print("file_type_et", '"et"' in html or "office_type\":\"s\"" in html)

    # Pull Download plugin URLs if present
    plugin_srcs = sorted(
        set(
            re.findall(
                r'https://global-static\.wpscdn\.com/docs/weboffice-static/[^"]+'
                r'(?:DownLoad|Download|DownloadSingle)[^"]+\.js',
                html,
            )
        )
    )
    print("plugin_srcs", len(plugin_srcs))
    for u in plugin_srcs[:8]:
        print(" ", u)
        try:
            jr = s.get(u, timeout=30)
            print("   js", jr.status_code, len(jr.content))
            if jr.ok:
                apis = sorted(
                    set(
                        re.findall(
                            r"/api/[A-Za-z0-9_./{}\-:]+",
                            jr.text,
                        )
                    )
                )
                for a in apis[:30]:
                    if re.search(r"download|export|file|content|group", a, re.I):
                        print("   api", a)
        except Exception as e:
            print("   js err", e)

    get_urls = [
        f"https://ap.wps.com/api/v3/groups/{GROUP_ID}/files/{FILE_ID}/download",
        f"https://ap.wps.com/api/v5/groups/{GROUP_ID}/files/{FILE_ID}/download",
        f"https://drive.wps.com/api/v3/groups/{GROUP_ID}/files/{FILE_ID}/download",
        f"https://ap.wps.com/api/v3/links/{SID}",
        f"https://ap.wps.com/api/v3/links/{SID}/download",
        f"https://ap.wps.com/api/v5/links/{SID}",
        f"https://ap.wps.com/api/kdocs/office/file/{FILE_ID}/download",
        f"https://ap.wps.com/office/api/v1/file/{FILE_ID}/download",
        f"https://ap.wps.com/weboffice/api/v1/file/{FILE_ID}/download",
        f"https://ap.wps.com/api/v3/office/file/{FILE_ID}/export",
        f"https://ap.wps.com/api/v3/mines/files/{FILE_ID}/download",
    ]
    hdr = {
        "Referer": f"https://ap.wps.com/l/{SID}",
        "Origin": "https://ap.wps.com",
    }
    for u in get_urls:
        try:
            r = s.get(u, timeout=25, headers=hdr, allow_redirects=True)
            show("GET " + u.replace("https://", ""), r)
        except Exception as e:
            print("GET ERR", u, e)

    post_urls = [
        f"https://ap.wps.com/api/v3/groups/{GROUP_ID}/files/{FILE_ID}/download",
        f"https://ap.wps.com/api/v3/office/file/{FILE_ID}/download",
        f"https://drive.wps.com/api/v3/groups/{GROUP_ID}/files/{FILE_ID}/download",
    ]
    for u in post_urls:
        try:
            r = s.post(u, json={}, timeout=25, headers={**hdr, "Content-Type": "application/json"})
            show("POST " + u.replace("https://", ""), r)
        except Exception as e:
            print("POST ERR", u, e)

    print("cookies", list(s.cookies.keys()))
    # Summary gate
    saved = list(OUT.glob("fetched_*.bin"))
    print("SAVED_COUNT", len(saved))
    for p in saved:
        print(" ", p.name, p.stat().st_size)


if __name__ == "__main__":
    main()
