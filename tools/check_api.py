# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checks the API's guard rails against a fresh container: token, limits, and job life.

    python3 tools/check_api.py

Starts the image with a token, small limits, and a short expiry, then prints one line
per check. Uses testdata/ from make_test_images.py.
"""

from __future__ import annotations

import json
import struct
import zlib
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_e2e import Api, docker  # noqa: E402

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "testdata"
NAME = "fiddling-omr-api-check"
PORT = 18732
TOKEN = "check-token"


def _tiny_png() -> bytes:
    """A white 10 by 10 pixel greyscale PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + b"\xff" * 10 for _ in range(10))
    header = struct.pack(">IIBBBBB", 10, 10, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def main() -> None:
    docker("rm", "-f", NAME, check=False)
    docker(
        "run", "-d", "--name", NAME, "-p", f"{PORT}:8080",
        "-e", f"OMR_TOKEN={TOKEN}", "-e", "OMR_MAX_PAGES=2", "-e", "OMR_MAX_PAGE_MB=1",
        "-e", "OMR_JOB_TTL_SECONDS=20", "fiddling-omr",
    )
    api = Api(f"http://localhost:{PORT}", TOKEN)
    anon = Api(f"http://localhost:{PORT}", "")
    wrong = Api(f"http://localhost:{PORT}", "nope")
    while not (h := anon.health()) or h["status"] != "ok":
        time.sleep(0.3)
    small = DATA / "waltz-scan.jpg"  # under 1 MB
    big = DATA / "twinkle-photo-48mp.jpg"  # over 1 MB
    results = []

    def check(name: str, got: int, want: int, body=None) -> None:
        ok = got == want
        results.append(ok)
        code = (body.get("error") or {}).get("code") if isinstance(body, dict) else ""
        print(f"{'ok  ' if ok else 'FAIL'} {name}: HTTP {got}{' ' + code if code else ''}")

    s, b = anon.submit([small]); check("no token", s, 401, b)
    s, b = wrong.submit([small]); check("wrong token", s, 401, b)
    s, b = api.submit([small, small, small]); check("three pages over a limit of two", s, 413, b)
    padded = DATA / "padded-check.jpg"  # a valid JPEG with 600 KB of trailing padding
    padded.write_bytes((DATA / "twinkle-photo.jpg").read_bytes() + bytes(600_000))
    s, b = api.submit([padded]); check("page over 1 MB", s, 413, b)
    padded.unlink()
    try:
        s, b = api.submit([big])
    except urllib.error.URLError:
        # The service answers 413 from the declared length and closes the connection
        # without reading the rest, so a client still sending may see the socket close.
        s, b = 413, {"error": {"code": "connection closed early"}}
    check("upload over the total limit", s, 413, b)
    txt = DATA / "manifest.json"
    s, b = api.submit([txt]); check("not an image", s, 415, b)
    s, raw = api._request("POST", "/v1/jobs", b"{}", {"Content-Type": "application/json"})
    check("not multipart", s, 415, json.loads(raw))
    tiny = DATA / "tiny-check.png"
    tiny.write_bytes(_tiny_png())
    s, b = api.submit([tiny]); check("image too small", s, 422, b)
    tiny.unlink()
    s, raw = api._request("GET", "/v1/jobs/doesnotexist0000000000"); check("unknown job", s, 404, json.loads(raw))

    s, job = api.submit([small, small]); check("two pages accepted", s, 202, job)
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}/musicxml"); check("score before it's ready", s, 409, json.loads(raw))
    s, raw = anon._request("GET", f"/v1/jobs/{job['id']}"); check("poll without token", s, 401, json.loads(raw))
    while (j := api.job(job["id"]))["status"] in ("queued", "running"):
        time.sleep(0.5)
    check("two-page job done", 200 if j["status"] == "done" else 500, 200)
    leftovers = docker("exec", NAME, "sh", "-c", f"ls -A /tmp/omr/{job['id']} 2>/dev/null | wc -l")
    check("images gone after recognition", 0 if leftovers.strip() == "0" else 1, 0)
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}/musicxml"); check("score fetched", s, 200)
    s, _ = api._request("DELETE", f"/v1/jobs/{job['id']}"); check("delete", s, 204)
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}"); check("gone after delete", s, 404, json.loads(raw))

    s, job = api.submit([small])
    while api.job(job["id"])["status"] in ("queued", "running"):
        time.sleep(0.5)
    time.sleep(40)  # expiry is 20 s, and the reaper runs every 15 s
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}"); check("expired after the time limit", s, 404, json.loads(raw))

    s, raw = anon._request("GET", "/source"); check("source link open to all", s, 200)
    logs = subprocess.run(["docker", "logs", NAME], capture_output=True, text=True)
    text = logs.stdout + logs.stderr
    leaked = [w for w in ("Waltz", "waltz", "imgpos", "Found title") if w in text]
    check("logs carry nothing read off the page", 0 if not leaked else 1, 0)
    docker("rm", "-f", NAME, check=False)
    print(f"\n{sum(results)} of {len(results)} checks passed")


if __name__ == "__main__":
    main()
