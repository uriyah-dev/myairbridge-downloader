#!/usr/bin/env python3
"""
MyAirBridge Direct-to-External-Drive Downloader (Zero Internal SSD Writes)
Streams files directly via `curl` to the target directory on your external drive,
bypassing browser caches/temp folders on the internal SSD.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

CLIENT_VERSION = "master-4f2599ad-1997"
PROTOCOL_VERSION = "5.1"


def crc32_hex(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def crc32_unpadded_hex(data: bytes) -> str:
    # Matches JS: (crc >>> 0).toString(16)
    return format(zlib.crc32(data) & 0xFFFFFFFF, "x")


def file_crc32_hex(path: Path) -> str:
    crc = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return f"{crc & 0xFFFFFFFF:08x}"


def mab_api_post(url: str, action: str, data: dict, session_id: str = "") -> dict:
    r = json.dumps(
        {"action": action, "lang": "en", "data": data, "tz": "UTC"},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    p = "json"
    v = PROTOCOL_VERSION
    u = session_id
    c = CLIENT_VERSION
    t = str(int(time.time() * 1000))
    sig_input = f"{r}|{p}|{v}|{u}|{c}|{t}".encode("utf-8")
    s = crc32_unpadded_hex(sig_input)

    form = urllib.parse.urlencode(
        {"r": r, "p": p, "v": v, "u": u, "c": c, "t": t, "s": s}
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": "Mozilla/5.0",
            "Origin": "https://www.myairbridge.com",
            "Referer": "https://www.myairbridge.com/",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    return parsed


def parse_mab_url(url: str) -> tuple[str, str]:
    # Supports:
    #   https://mab.to/t/<id>/<loc>
    #   https://www.myairbridge.com/en/#!/transfer/<id>/<loc>
    m = re.search(r"/(?:t|transfer)/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)", url)
    if not m:
        raise ValueError(f"Could not extract transfer ID and location from URL: {url}")
    return m.group(1), m.group(2)


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def curl_download(url: str, dest_path: Path) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "curl",
        "-L",               # follow redirects
        "-C", "-",          # resume if interrupted
        "--fail",           # fail on HTTP 4xx/5xx
        "--retry", "3",
        "--retry-delay", "2",
        "-#",               # progress bar
        "-o", str(dest_path),
        url,
    ]
    subprocess.run(cmd, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download MyAirBridge transfer directly to an external drive via curl (zero internal SSD writes)."
    )
    parser.add_argument("url", help="MyAirBridge URL (e.g. https://mab.to/t/AbCdEf12345/eu2)")
    parser.add_argument(
        "-o", "--output",
        default=".",
        help="Destination directory (default: current directory)",
    )
    parser.add_argument(
        "-p", "--password",
        default="",
        help="Transfer password, if password-protected",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="Download as a single ZIP archive instead of individual files",
    )
    parser.add_argument(
        "--no-subdir",
        action="store_true",
        help="Save files directly into --output without creating a <transfer_id> subfolder",
    )
    args = parser.parse_args()

    transfer_id, location = parse_mab_url(args.url)
    base_dir = Path(args.output).resolve()
    target_dir = base_dir if args.no_subdir else (base_dir / transfer_id)

    print(f"Transfer ID : {transfer_id}")
    print(f"Location    : {location}")
    print(f"Destination : {target_dir}")

    # 0. Initialize anonymous session
    api_host = f"https://api-{location}.myairbridge.com"
    dl_host = f"https://download-{location}.myairbridge.com"

    sess_resp = mab_api_post(f"{api_host}/common/GetSession/", "GetSession", {})
    session_id = sess_resp.get("data", {}).get("id") or ""

    # 1. Fetch transfer metadata (paginated, 1000 files per page)
    files = []
    offset = 0
    page_size = 1000
    data = {}
    while True:
        transfer_resp = mab_api_post(
            f"{api_host}/common/GetTransfer/",
            "GetTransfer",
            {
                "count": page_size,
                "id": transfer_id,
                "id_email": None,
                "id_link": None,
                "offset": offset,
                "password": args.password or None,
            },
            session_id=session_id,
        )
        data = transfer_resp.get("data", {})
        if offset == 0:
            if not data.get("exists", False) or data.get("deleted", False):
                print("Error: Transfer does not exist or has been deleted.", file=sys.stderr)
                print(json.dumps(transfer_resp, indent=2), file=sys.stderr)
                return 1
            if data.get("password_protected") and not args.password:
                print("Error: Transfer is password-protected. Pass --password <pw>.", file=sys.stderr)
                return 1

        batch = data.get("files") or []
        files.extend(batch)
        total_count = int(data.get("files_count") or len(files))
        if len(files) >= total_count or not batch:
            break
        offset += len(batch)

    if not files:
        print("Error: No files found in transfer metadata.", file=sys.stderr)
        print(json.dumps(transfer_resp, indent=2), file=sys.stderr)
        return 1

    total_size = sum(int(f.get("size", 0)) for f in files)
    target_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(target_dir).free

    print(f"Files       : {len(files)} ({human_size(total_size)})")
    print(f"Free space  : {human_size(free_bytes)} on target volume")
    if total_size > free_bytes:
        print("Error: Not enough free space on target drive!", file=sys.stderr)
        return 1

    # 2. Create download ticket
    files_map = [
        {"id": f["id"], "name": f["name"], "path": f.get("path")}
        for f in files
    ]
    ticket_resp = mab_api_post(
        f"{dl_host}/api/CreateTicket2/",
        "CreateTicket2",
        {
            "files_map": files_map,
            "password": args.password,
            "src": 6,
            "srcId": transfer_id,
        },
        session_id=session_id,
    )
    ticket_data = ticket_resp.get("data", {})
    ticket = ticket_data.get("ticket")
    if not ticket:
        print("Error: Failed to create download ticket.", file=sys.stderr)
        print(json.dumps(ticket_resp, indent=2), file=sys.stderr)
        return 1

    # 3. Download via curl
    if args.zip:
        zip_name = f"myairbridge-{transfer_id}.zip"
        dl_resp = mab_api_post(
            f"{dl_host}/api/CreateDownloadStorage/",
            "CreateDownloadStorage",
            {"filename": zip_name, "ticket": ticket},
            session_id=session_id,
        )
        link = dl_resp.get("data", {}).get("link")
        if not link:
            print("Error: Failed to create ZIP download link.", file=sys.stderr)
            print(json.dumps(dl_resp, indent=2), file=sys.stderr)
            return 1
        dest = target_dir / zip_name
        print(f"\nDownloading ZIP -> {dest}")
        curl_download(link, dest)
        print(f"Done: {dest} ({human_size(dest.stat().st_size)})")
        return 0

    for idx, f in enumerate(files, 1):
        fid = f["id"]
        fname = f["name"]
        fpath = f.get("path")
        expected_crc = (f.get("crc32") or "").lower()
        expected_size = int(f.get("size", 0))

        if isinstance(fpath, list):
            parts = [str(p).strip("/") for p in fpath if p and str(p).strip("/")]
            rel = Path(*parts) / fname if parts else Path(fname)
        elif isinstance(fpath, str) and fpath.strip("/"):
            rel = Path(fpath.lstrip("/")) / fname
        else:
            rel = Path(fname)
        dest = target_dir / rel

        print(f"\n[{idx}/{len(files)}] {rel} ({human_size(expected_size)})", flush=True)
        if dest.exists() and dest.stat().st_size == expected_size:
            actual_crc = file_crc32_hex(dest)
            if (not expected_crc) or (actual_crc == expected_crc):
                print(f"  Already complete: size={expected_size}, crc32={actual_crc} [SKIP]", flush=True)
                continue

        dl_resp = mab_api_post(
            f"{dl_host}/api/createDownload/",
            "createDownload",
            {
                "channel": "",
                "content_id": fid,
                "download_type": "file",
                "source": "html5_beta",
                "ticket": ticket,
            },
            session_id=session_id,
        )
        link = dl_resp.get("data", {}).get("link")
        if not link:
            # Refresh session & ticket once in case long transfers expired the ticket
            sess_resp = mab_api_post(f"{api_host}/common/GetSession/", "GetSession", {})
            session_id = sess_resp.get("data", {}).get("id") or session_id
            ticket_resp = mab_api_post(
                f"{dl_host}/api/CreateTicket2/",
                "CreateTicket2",
                {
                    "files_map": files_map,
                    "password": args.password,
                    "src": 6,
                    "srcId": transfer_id,
                },
                session_id=session_id,
            )
            ticket = ticket_resp.get("data", {}).get("ticket") or ticket
            dl_resp = mab_api_post(
                f"{dl_host}/api/createDownload/",
                "createDownload",
                {
                    "channel": "",
                    "content_id": fid,
                    "download_type": "file",
                    "source": "html5_beta",
                    "ticket": ticket,
                },
                session_id=session_id,
            )
            link = dl_resp.get("data", {}).get("link")
        if not link:
            print(f"Error: Failed to get download link for {fname}", file=sys.stderr)
            print(json.dumps(dl_resp, indent=2), file=sys.stderr)
            return 1

        curl_download(link, dest)

        actual_size = dest.stat().st_size
        actual_crc = file_crc32_hex(dest)
        crc_ok = (not expected_crc) or (actual_crc == expected_crc)
        status = "OK" if (actual_size == expected_size and crc_ok) else "MISMATCH"
        print(f"  Verified: size={actual_size}/{expected_size}, crc32={actual_crc} [{status}]", flush=True)
        if status != "OK":
            print(f"  Warning: expected crc32={expected_crc}", file=sys.stderr)
            return 1

    print(f"\nAll {len(files)} files downloaded directly to: {target_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
