# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checks a live sheet reader end to end. Standard library only.

    OMR_URL=https://... OMR_TOKEN=... python3 aws/smoke.py aws/smoke-page.jpg

Health, the Date header, /source, a refused call without the token, and one real scan of
the page given: declare, upload, start, poll, fetch the score, delete. deploy.sh runs it.
The page is Twinkle, Twinkle, rendered from the repository's own score, so it's ours.
"""

from __future__ import annotations

import email.utils
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path


def call(method: str, url: str, body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def main() -> int:
    url = os.environ["OMR_URL"].rstrip("/")
    token = os.environ.get("OMR_TOKEN", "")
    if not token:
        print("Set OMR_TOKEN to the reader's bearer token.", file=sys.stderr)
        return 2
    page = Path(sys.argv[1]).read_bytes()
    auth = {"Authorization": f"Bearer {token}"}
    failures = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'ok  ' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
        if not ok:
            failures.append(name)

    status, headers, body = call("GET", f"{url}/health")
    if status == 429:
        print("FAIL the service is throttled: the breaker has most likely tripped (see deploy.sh rearm)")
        return 1
    health = json.loads(body) if status == 200 else {}
    check("health", status == 200 and health.get("status") == "ok", f"HTTP {status}")
    date = headers.get("Date") or headers.get("date")
    skew = None
    if date:
        skew = abs((email.utils.parsedate_to_datetime(date) - datetime.now(UTC)).total_seconds())
    check("Date header", skew is not None and skew < 300, date or "missing")

    status, _, body = call("GET", f"{url}/source")
    check("source", status == 200 and bool(json.loads(body).get("source")), f"HTTP {status}")

    status, _, body = call("POST", f"{url}/v1/jobs", b"{}", {"Content-Type": "application/json"})
    check("refused without the token", status == 401, f"HTTP {status}")

    started = time.monotonic()
    declared = json.dumps({"pages": [{"bytes": len(page), "type": "image/jpeg"}]}).encode()
    status, _, body = call("POST", f"{url}/v1/jobs", declared, auth | {"Content-Type": "application/json"})
    check("job created", status == 201, f"HTTP {status}")
    if status != 201:
        return 1
    job = json.loads(body)
    target = job["uploads"][0]
    status, _, body = call(target["method"], target["url"], page, dict(target["headers"]))
    check("page uploaded", status == 200, f"HTTP {status}")
    status, _, body = call("POST", f"{url}/v1/jobs/{job['id']}/start", b"", auth)
    check("job started", status == 202, f"HTTP {status} {body[:120]!r}" if status != 202 else "")
    while status in (200, 202) and json.loads(body)["status"] in ("uploading", "queued", "running"):
        time.sleep(3)
        if time.monotonic() - started > 600:
            break
        status, _, body = call("GET", f"{url}/v1/jobs/{job['id']}", headers=auth)
    final = json.loads(body) if body else {}
    check("job done", final.get("status") == "done",
          f"{final.get('status')} {final.get('error') or ''} in {time.monotonic() - started:.0f} s".strip())
    status, _, body = call("GET", f"{url}/v1/jobs/{job['id']}/musicxml", headers=auth)
    check("score fetched", status == 200 and b"<score-partwise" in body, f"HTTP {status}, {len(body)} bytes")
    status, _, _ = call("DELETE", f"{url}/v1/jobs/{job['id']}", headers=auth)
    check("job deleted", status == 204, f"HTTP {status}")
    status, _, _ = call("GET", f"{url}/v1/jobs/{job['id']}", headers=auth)
    check("gone after delete", status == 404, f"HTTP {status}")

    print(f"\n{'All checks passed.' if not failures else 'Failed: ' + ', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
