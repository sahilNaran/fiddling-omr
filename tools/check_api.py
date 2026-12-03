# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checks the API's guard rails against a fresh container: token, limits, uploads, and job life.

    python3 tools/check_api.py [--image fiddling-omr]

Starts the image with a token, small limits, and a short expiry, then prints one line
per check. Uses testdata/ from make_test_images.py.
"""

from __future__ import annotations

import argparse
import email.utils
import json
import struct
import subprocess
import sys
import time
import urllib.request
import zlib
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


def wait(api: Api, job_id: str) -> dict:
    while (j := api.job(job_id))["status"] in ("uploading", "queued", "running"):
        time.sleep(0.5)
    return j


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="fiddling-omr")
    args = parser.parse_args()
    docker("rm", "-f", NAME, check=False)
    docker(
        "run", "-d", "--name", NAME, "-p", f"{PORT}:8080",
        "-e", f"OMR_TOKEN={TOKEN}", "-e", "OMR_MAX_PAGES=2", "-e", "OMR_MAX_PAGE_MB=1",
        "-e", "OMR_JOB_TTL_SECONDS=20", args.image,
    )
    api = Api(f"http://localhost:{PORT}", TOKEN)
    anon = Api(f"http://localhost:{PORT}", "")
    wrong = Api(f"http://localhost:{PORT}", "nope")
    while not (h := anon.health()) or h["status"] != "ok":
        time.sleep(0.3)
    small = DATA / "waltz-scan.jpg"  # under 1 MB
    results = []

    def check(name: str, got, want, body=None) -> None:
        ok = got == want
        results.append(ok)
        code = (body.get("error") or {}).get("code") if isinstance(body, dict) else ""
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}{' ' + code if code else ''}")

    with urllib.request.urlopen(f"http://localhost:{PORT}/health") as r:
        check("health carries a Date header", email.utils.parsedate_to_datetime(r.headers["Date"]) is not None, True)
    s, b = anon.submit([small]); check("no token", s, 401, b)
    s, b = wrong.submit([small]); check("wrong token", s, 401, b)
    s, b = api.create([(10, "image/jpeg")] * 3); check("three pages over a limit of two", s, 413, b)
    s, b = api.create([(2 * 1024 * 1024, "image/jpeg")]); check("page over 1 MB", s, 413, b)
    s, b = api.create([(10, "image/heic")]); check("not a JPEG or PNG", s, 415, b)
    s, raw = api._request("POST", "/v1/jobs", b"pages", {"Content-Type": "application/json"})
    check("not the JSON it wants", s, 400, json.loads(raw))
    s, raw = api._request("GET", "/v1/jobs/doesnotexist0000000000"); check("unknown job", s, 404, json.loads(raw))

    data = small.read_bytes()
    s, job = api.create([(len(data), "image/jpeg")])
    s, _ = Api.upload(job["uploads"][0], data[:-1]); check("upload of the wrong size", s, 400)
    s, b = api.start(job["id"]); check("start with a page missing", s, 409, b)
    api.delete(job["id"])

    s, job = api.submit([DATA / "manifest.json"])
    check("a text file sent as an image is accepted", s, 202, job)
    check("then fails in the worker", (wait(api, job["id"])["error"] or {}).get("code"), "unsupported_image")
    tiny = DATA / "tiny-check.png"
    tiny.write_bytes(_tiny_png())
    s, job = api.submit([tiny])
    tiny.unlink()
    check("image too small fails in the worker", (wait(api, job["id"])["error"] or {}).get("code"), "image_too_small")

    s, job = api.submit([small, small]); check("two pages accepted", s, 202, job)
    s, again = api.start(job["id"]); check("start again returns the job", (s, again["id"]), (202, job["id"]))
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}/musicxml"); check("score before it's ready", s, 409, json.loads(raw))
    s, raw = anon._request("GET", f"/v1/jobs/{job['id']}"); check("poll without token", s, 401, json.loads(raw))
    j = wait(api, job["id"])
    check("two-page job done", j["status"], "done")
    check("a time for each page", len(j["page_seconds"] or []), 2)
    left = docker("exec", NAME, "sh", "-c", f"ls -A /tmp/omr/jobs/{job['id']} /tmp/omr/lanes 2>/dev/null | grep -v : | sort")
    check("only the score is kept after reading", left.split(), ["score.musicxml"])
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}/musicxml"); check("score fetched", s, 200)
    s, _ = api._request("DELETE", f"/v1/jobs/{job['id']}"); check("delete", s, 204)
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}"); check("gone after delete", s, 404, json.loads(raw))

    s, job = api.submit([small])
    wait(api, job["id"])
    time.sleep(40)  # expiry is 20 s, and the sweep runs every 15 s
    s, raw = api._request("GET", f"/v1/jobs/{job['id']}"); check("expired after the time limit", s, 404, json.loads(raw))
    gone = docker("exec", NAME, "sh", "-c", f"test -e /tmp/omr/jobs/{job['id']} && echo there || echo gone")
    check("its files went with it", gone, "gone")

    s, raw = anon._request("GET", "/source"); check("source link open to all", s, 200)
    logs = subprocess.run(["docker", "logs", NAME], capture_output=True, text=True)
    text = logs.stdout + logs.stderr
    leaked = [w for w in ("Waltz", "waltz", "imgpos", "Found title") if w in text]
    check("logs carry nothing read off the page", leaked, [])
    docker("rm", "-f", NAME, check=False)
    print(f"\n{sum(results)} of {len(results)} checks passed")


if __name__ == "__main__":
    main()
