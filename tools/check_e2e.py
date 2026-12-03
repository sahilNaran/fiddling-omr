# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end check: page images in, MusicXML out, through the running container.

    python3 tools/check_e2e.py                       # starts the image, runs every case
    python3 tools/check_e2e.py --url http://host:8080 --token SECRET
    python3 tools/check_e2e.py --env OMR_MAX_SIDE=3000 --only twinkle

For each case in testdata/manifest.json (see make_test_images.py) it declares the pages
as one job, uploads each to the address the job gives, starts it, polls until the job ends, fetches the MusicXML, imports it with
the app's own importer (build/omr/core/fiddle_score), and compares the notes with the
source score as imported by the same tool. It prints the numbers and writes every
MusicXML file and a summary.json to results/.

Needs only the Python standard library and a built fiddle_score:
    cmake -S . -B build/omr -G Ninja && cmake --build build/omr --target fiddle_score
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVICE = HERE.parent
REPO = SERVICE.parent
CONTAINER = "fiddling-omr-check"

# ---------------------------------------------------------------- HTTP


class Api:
    def __init__(self, url: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.token = token

    def _request(self, method: str, path: str, body: bytes | None = None, headers=None):
        h = dict(headers or {})
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return self._send(method, self.url + path, body, h)

    @staticmethod
    def _send(method: str, url: str, body: bytes | None, headers: dict):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def health(self) -> dict | None:
        try:
            status, body = self._request("GET", "/health")
        except (urllib.error.URLError, ConnectionError, OSError):
            return None
        return json.loads(body) if status == 200 else None

    def create(self, pages: list[tuple[int, str]]) -> tuple[int, dict]:
        """Declares the pages: (bytes, type) each, in page order."""
        body = json.dumps({"pages": [{"bytes": n, "type": t} for n, t in pages]}).encode()
        status, raw = self._request("POST", "/v1/jobs", body, {"Content-Type": "application/json"})
        return status, json.loads(raw)

    @classmethod
    def upload(cls, target: dict, data: bytes) -> tuple[int, bytes]:
        """Sends one page exactly as the job said: that method, those headers, no token."""
        return cls._send(target["method"], target["url"], data, dict(target["headers"]))

    def start(self, job_id: str) -> tuple[int, dict]:
        status, raw = self._request("POST", f"/v1/jobs/{job_id}/start", b"", {"Content-Type": "application/json"})
        return status, json.loads(raw)

    def submit(self, files: list[Path]) -> tuple[int, dict]:
        """Declares, uploads, and starts a job. The status is the first step that refused."""
        datas = [f.read_bytes() for f in files]
        kinds = ["image/png" if f.suffix == ".png" else "image/jpeg" for f in files]
        status, job = self.create([(len(d), k) for d, k in zip(datas, kinds)])
        if status != 201:
            return status, job
        for target, data in zip(job["uploads"], datas):
            status, raw = self.upload(target, data)
            if status != 200:
                return status, {"error": {"code": "upload_refused", "message": raw[:200].decode(errors="replace")}}
        return self.start(job["id"])

    def job(self, job_id: str) -> dict:
        _, raw = self._request("GET", f"/v1/jobs/{job_id}")
        return json.loads(raw)

    def musicxml(self, job_id: str) -> bytes:
        status, raw = self._request("GET", f"/v1/jobs/{job_id}/musicxml")
        if status != 200:
            raise RuntimeError(f"fetching the score gave HTTP {status}: {raw[:200]!r}")
        return raw

    def delete(self, job_id: str) -> int:
        status, _ = self._request("DELETE", f"/v1/jobs/{job_id}")
        return status


def run_job(api: Api, files: list[Path]) -> tuple[dict, bytes | None, float]:
    started = time.monotonic()
    status, job = api.submit(files)
    if status != 202:
        raise RuntimeError(f"submitting gave HTTP {status}: {job}")
    while job["status"] in ("uploading", "queued", "running"):
        time.sleep(0.25 if "localhost" in api.url else 2)
        job = api.job(job["id"])
    wall = time.monotonic() - started
    xml = api.musicxml(job["id"]) if job["status"] == "done" else None
    api.delete(job["id"])
    return job, xml, wall


# ---------------------------------------------------------------- reading fiddle_score

NOTE_LINE = re.compile(
    r"^\s*(\d+)\s+(-?\d+)\s+([\d.]+)\s+([\d.]+)\s+(.+?)\s+(rest|[A-G](?:bb|b|#|x)?-?\d+)(?:\s+(.*))?$"
)
BAR_LINE = re.compile(r"^---- bar (-?\d+) \(played (\d+)\) at beat [\d.]+, ([\d.]+) beats, (\d+)/(\d+), key ([+-]\d+)")
FLAG_WORDS = {"tie<", "tie>", "slur<", "slur>", "stacc", "ten", "acc", "ferm", "down", "up", "printed", "ignored"}
STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
ALTERS = {"": 0, "#": 1, "x": 2, "b": -1, "bb": -2}


def parse_pitch(name: str) -> tuple[str, int, int, int] | None:
    m = re.fullmatch(r"([A-G])(bb|b|#|x)?(-?\d+)", name)
    if not m:
        return None
    letter, acc, octave = m.group(1), m.group(2) or "", int(m.group(3))
    return letter, ALTERS[acc], octave, 12 * (octave + 1) + STEPS[letter] + ALTERS[acc]


def _played_bars(path: Path, tool: Path) -> int | None:
    run = subprocess.run([str(tool), str(path)], capture_output=True, text=True)
    m = re.search(r"(\d+) bars played", run.stdout)
    return int(m.group(1)) if m else None


def read_score(path: Path, tool: Path) -> dict:
    """The notes on the page, in page order, as the app's importer reads them.

    Repeats and endings are taken out first, so a misread repeat sign doesn't hide or
    double the notes; how many bars the repeats play is counted apart (played_full).
    """
    flat = re.sub(r"<repeat\b[^>]*/>|<ending\b[^>]*/>|<ending\b[^>]*>.*?</ending>", "", path.read_text(encoding="utf-8"), flags=re.S)
    with tempfile.NamedTemporaryFile("w", suffix=".musicxml", delete=False, encoding="utf-8") as tmp:
        tmp.write(flat)
    try:
        run = subprocess.run([str(tool), tmp.name], capture_output=True, text=True)
    finally:
        os.unlink(tmp.name)
    if run.returncode != 0:
        return {"error": (run.stderr or run.stdout).strip()}
    text = run.stdout
    lines = text.splitlines()
    info = {"title": lines[0] if lines else "", "notes": [], "bars_page": [], "repairs": [], "notices": []}
    m = re.search(r"(\d+) bars played, (\d+) notes and rests, ([\d.]+) beats, opens in (\d+)/(\d+), key ([+-]\d+)", text)
    info["bars_played"] = int(m.group(1))
    info["time"] = f"{m.group(4)}/{m.group(5)}"
    info["key"] = int(m.group(6))
    m = re.search(r"repair report: (\d+) of (\d+) bars on the page repaired", text)
    info["repaired"] = int(m.group(1)) if m else 0
    info["repairs"] = [l.split("repaired: ", 1)[1] for l in lines if l.startswith("  repaired: ")]
    info["notices"] = [l.split("notice: ", 1)[1] for l in lines if l.startswith("  notice: ")]
    info["checks_ok"] = "checks: every bar filled exactly" in text
    seen: set[int] = set()
    keep = False
    bar = None
    times: list[str] = []
    for line in lines:
        b = BAR_LINE.match(line)
        if b:
            bar = int(b.group(1))
            keep = bar not in seen  # page content only: skip later passes through repeats
            if keep:
                seen.add(bar)
                info["bars_page"].append(bar)
                sig = f"{b.group(4)}/{b.group(5)}"
                if not times or times[-1] != sig:
                    times.append(sig)
            continue
        n = NOTE_LINE.match(line)
        if n and keep and bar is not None:
            rest_words = (n.group(7) or "").split()
            flags = {w for w in rest_words if w in FLAG_WORDS or w.startswith("dyn:")}
            pitch = n.group(6)
            info["notes"].append(
                {
                    "bar": bar,
                    "dur": float(n.group(4)),
                    "value": n.group(5).strip(),
                    "pitch": pitch,
                    "rest": pitch == "rest",
                    "p": parse_pitch(pitch) if pitch != "rest" else None,
                    "flags": flags,
                }
            )
    info["times"] = times
    info["played_full"] = _played_bars(path, tool)
    return info


# ---------------------------------------------------------------- comparing


def _sub_cost(a: dict, b: dict) -> float:
    if a["rest"] != b["rest"]:
        return 1.0
    dur = 0.0 if abs(a["dur"] - b["dur"]) < 1e-6 else 1.0
    if a["rest"]:
        return 0.4 * dur
    pa, pb = a["p"], b["p"]
    pitch = 0.0 if a["pitch"] == b["pitch"] else 0.5 if abs(pa[3] - pb[3]) <= 2 or pa[0] == pb[0] else 1.0
    return 0.6 * pitch + 0.4 * dur


def align(src: list[dict], out: list[dict]) -> list[tuple[int | None, int | None]]:
    """Edit-distance alignment. Pairs of indices, None for a missed or an extra note."""
    n, m = len(src), len(out)
    cost = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        cost[i][0] = i
    for j in range(1, m + 1):
        cost[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            cost[i][j] = min(
                cost[i - 1][j - 1] + _sub_cost(src[i - 1], out[j - 1]),
                cost[i - 1][j] + 1,
                cost[i][j - 1] + 1,
            )
    pairs = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and abs(cost[i][j] - (cost[i - 1][j - 1] + _sub_cost(src[i - 1], out[j - 1]))) < 1e-9:
            pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif i > 0 and abs(cost[i][j] - (cost[i - 1][j] + 1)) < 1e-9:
            pairs.append((i - 1, None))
            i -= 1
        else:
            pairs.append((None, j - 1))
            j -= 1
    return pairs[::-1]


def pitch_mistake(s: dict, o: dict) -> str:
    ls, as_, os_, ms = s["p"]
    lo, ao, oo, mo = o["p"]
    if ms == mo:
        return "enharmonic spelling"
    if ls == lo and os_ == oo:
        return "wrong accidental"
    if ls == lo and as_ == ao:
        return "wrong octave"
    steps = "CDEFGAB"
    diff = (oo * 7 + steps.index(lo)) - (os_ * 7 + steps.index(ls))
    return "one line or space off" if abs(diff) == 1 else "wrong pitch"


def duration_mistake(s: dict, o: dict) -> str:
    r = o["dur"] / s["dur"]
    if abs(r - 1.5) < 1e-6:
        return "dot added"
    if abs(r - 2 / 3) < 1e-6:
        return "dot missed"
    if abs(r - 2) < 1e-6 or abs(r - 0.5) < 1e-6:
        return "value doubled or halved"
    if abs(r - 3) < 1e-6 or abs(r - 1 / 3) < 1e-6 or abs(r - 2 / 3 * 2) < 1e-6 or abs(r - 0.75) < 1e-6:
        return "tuplet misread"
    return "other duration"


MARKS = ("stacc", "ten", "acc", "ferm", "down", "up")


def compare(src: dict, out: dict) -> dict:
    s_notes, o_notes = src["notes"], out["notes"]
    pairs = align(s_notes, o_notes)
    r = Counter()
    mistakes: Counter[str] = Counter()
    examples: list[str] = []
    for i, j in pairs:
        s = s_notes[i] if i is not None else None
        o = o_notes[j] if j is not None else None
        if s is not None:
            r["src_rests" if s["rest"] else "src_notes"] += 1
            for f in ("tie>", "slur>"):
                if f in s["flags"]:
                    r[f"src_{f}"] += 1
                    if o is not None and f in o["flags"]:
                        r[f"found_{f}"] += 1
            for f in MARKS:
                if f in s["flags"]:
                    r["src_marks"] += 1
                    if o is not None and f in o["flags"]:
                        r["found_marks"] += 1
            if any(f.startswith("dyn:") for f in s["flags"]):
                r["src_dyn"] += 1
                if o is not None and s["flags"] & o["flags"] & {f for f in s["flags"] if f.startswith("dyn:")}:
                    r["found_dyn"] += 1
        if o is not None:
            for f in ("tie>", "slur>"):
                if f in o["flags"] and (s is None or f not in s["flags"]):
                    r[f"extra_{f}"] += 1
        if s is None:
            r["extra"] += 1
            mistakes["extra note or rest"] += 1
            examples.append(f"extra {o['pitch']} {o['value']} in read bar {o['bar']}")
            continue
        if o is None:
            r["missed_rests" if s["rest"] else "missed_notes"] += 1
            mistakes["missed rest" if s["rest"] else "missed note"] += 1
            examples.append(f"bar {s['bar']}: {s['pitch']} {s['value']} missed")
            continue
        if s["rest"] != o["rest"]:
            r["kind_wrong"] += 1
            mistakes["note read as rest or rest as note"] += 1
            examples.append(f"bar {s['bar']}: {s['pitch']} {s['value']} read as {o['pitch']} {o['value']}")
            continue
        pitch_ok = s["rest"] or s["pitch"] == o["pitch"]
        dur_ok = abs(s["dur"] - o["dur"]) < 1e-6
        if s["rest"]:
            r["rests_right" if dur_ok else "rests_wrong"] += 1
        elif pitch_ok and dur_ok:
            r["right"] += 1
        if not s["rest"]:
            r["pitch_right" if pitch_ok else "pitch_wrong"] += 1
            r["dur_right" if dur_ok else "dur_wrong"] += 1
        if not pitch_ok:
            mistakes[pitch_mistake(s, o)] += 1
        if not dur_ok:
            mistakes[duration_mistake(s, o)] += 1
        if not (pitch_ok and dur_ok):
            examples.append(f"bar {s['bar']}: {s['pitch']} {s['value']} read as {o['pitch']} {o['value']}")
    if src["key"] != out["key"]:
        mistakes["wrong key signature"] += 1
    if src["times"] != out["times"]:
        mistakes["wrong time signature"] += 1
    return {"counts": dict(r), "mistakes": dict(mistakes), "examples": examples}


# ---------------------------------------------------------------- container


def docker(*args: str, check: bool = True) -> str:
    run = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check and run.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed: {run.stderr.strip()}")
    return run.stdout.strip()


def start_container(image: str, port: int, env: list[str]) -> float:
    docker("rm", "-f", CONTAINER, check=False)
    started = time.monotonic()
    args = ["run", "-d", "--name", CONTAINER, "-p", f"{port}:8080"]
    for e in env:
        args += ["-e", e]
    docker(*args, image)
    api = Api(f"http://localhost:{port}", "")
    while time.monotonic() - started < 300:
        h = api.health()
        if h and h["status"] == "ok":
            return time.monotonic() - started
        time.sleep(0.2)
    raise RuntimeError("the container didn't become ready within 300 seconds")


def container_peak_mb() -> float | None:
    raw = docker("exec", CONTAINER, "cat", "/sys/fs/cgroup/memory.peak", check=False)
    return int(raw) / 2**20 if raw.isdigit() else None


# ---------------------------------------------------------------- report


def pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "n/a"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", help="use a service that's already running instead of starting one")
    parser.add_argument("--token", default="")
    parser.add_argument("--image", default="fiddling-omr")
    parser.add_argument("--port", type=int, default=18731)
    parser.add_argument("--env", action="append", default=[], help="KEY=VALUE for the container")
    parser.add_argument("--testdata", type=Path, default=SERVICE / "testdata")
    parser.add_argument("--manifest", type=Path, action="append", help="defaults to TESTDATA/manifest.json")
    parser.add_argument("--results", type=Path, default=SERVICE / "results")
    parser.add_argument("--score-tool", type=Path, default=REPO / "build/omr/core/fiddle_score")
    parser.add_argument("--only", help="run only cases whose name contains this")
    parser.add_argument("--keep", action="store_true", help="leave the container running")
    parser.add_argument(
        "--score-only",
        type=Path,
        help="score CASE.musicxml files another engine wrote to this folder, without the service "
        "(page times come from timings.json there, if present)",
    )
    args = parser.parse_args()

    if not args.score_tool.exists():
        sys.exit(f"{args.score_tool} is missing; build it first (see the top of this file)")
    manifests = args.manifest or [args.testdata / "manifest.json"]
    cases = []
    for mf in manifests:
        for c in json.loads(mf.read_text()):
            c["dir"] = mf.parent
            cases.append(c)
    if args.only:
        cases = [c for c in cases if args.only in c["name"]]
    args.results.mkdir(parents=True, exist_ok=True)

    cold_start = None
    offline = args.score_only is not None
    timings = {}
    if offline:
        api = None
        tf = args.score_only / "timings.json"
        timings = json.loads(tf.read_text()) if tf.exists() else {}
    elif args.url:
        api = Api(args.url, args.token)
    else:
        cold_start = start_container(args.image, args.port, args.env)
        api = Api(f"http://localhost:{args.port}", args.token)
        print(f"container ready {cold_start:.1f} s after docker run")

    sources: dict[str, dict] = {}
    rows = []
    for n, case in enumerate(cases):
        files = [case["dir"] / f for f in case["images"]]
        if offline:
            found = args.score_only / f"{case['name']}.musicxml"
            xml = found.read_bytes() if found.exists() else None
            sec = timings.get(case["name"])
            job = {"status": "done" if xml else "failed", "page_seconds": [sec] if sec else None,
                   "error": None if xml else "no output"}
            wall = sec or 0.0
        else:
            job, xml, wall = run_job(api, files)
        row = {"name": case["name"], "kind": case["kind"], "pages": len(files), "wall": wall,
               "page_seconds": job.get("page_seconds"), "first_job": n == 0, "status": job["status"]}
        if xml is None:
            row["error"] = job.get("error")
            rows.append(row)
            print(f"{case['name']}: job {job['status']}: {job.get('error')}")
            continue
        out_path = args.results / f"{case['name']}.musicxml"
        if not offline:
            out_path.write_bytes(xml)
        else:
            out_path = args.score_only / f"{case['name']}.musicxml"
        src_key = case["source"]
        if src_key not in sources:
            sources[src_key] = read_score(Path(src_key), args.score_tool)
        src = sources[src_key]
        out = read_score(out_path, args.score_tool)
        if "error" in out:
            row["error"] = {"code": "import_failed", "message": out["error"]}
            rows.append(row)
            print(f"{case['name']}: the importer rejected the result: {out['error']}")
            continue
        cmp = compare(src, out)
        row.update(
            {
                "compare": cmp,
                "src": {k: src[k] for k in ("key", "times", "bars_played", "played_full", "title")} | {"bars_page": len(src["bars_page"])},
                "out": {k: out[k] for k in ("key", "times", "bars_played", "played_full", "title", "repaired", "repairs", "notices", "checks_ok")}
                | {"bars_page": len(out["bars_page"])},
            }
        )
        rows.append(row)
        c = cmp["counts"]
        print(
            f"{case['name']:<22} {c.get('right', 0):>3}/{c.get('src_notes', 0):<3} notes right "
            f"({pct(c.get('right', 0), c.get('src_notes', 0))}), {wall:.1f} s"
        )

    # A warm rerun of the first case, so cold and warm compare like with like.
    if cases and not args.url and not offline:
        first = cases[0]
        job, _, wall = run_job(api, [first["dir"] / f for f in first["images"]])
        rows.append({"name": first["name"] + " (rerun)", "kind": "rerun", "pages": len(first["images"]),
                     "wall": wall, "page_seconds": job.get("page_seconds"), "first_job": False, "status": job["status"]})

    peak = None if args.url or offline else container_peak_mb()
    report(rows, cold_start, peak)
    (args.results / "summary.json").write_text(json.dumps({"rows": rows, "cold_start": cold_start, "peak_mb": peak}, indent=2, default=list))
    if not args.url and not offline and not args.keep:
        docker("rm", "-f", CONTAINER, check=False)


def report(rows: list[dict], cold_start: float | None, peak: float | None) -> None:
    print()
    head = (f"{'case':<24}{'right':>7}{'pitch':>7}{'dur':>6}{'miss':>6}{'extra':>6}{'key':>5}{'time':>6}"
            f"{'bars':>8}{'played':>8}{'ties':>7}{'slurs':>7}{'marks':>7}{'dyn':>6}{'fixed':>6}{'s/page':>8}")
    print(head)
    print("-" * len(head))
    by_kind: dict[str, Counter] = {}
    for row in rows:
        if "compare" not in row:
            if row["kind"] != "rerun":
                print(f"{row['name']:<24} {row.get('error') or row['status']}")
            continue
        c = Counter(row["compare"]["counts"])
        src, out = row["src"], row["out"]
        sp = row["page_seconds"] or []
        print(
            f"{row['name']:<24}"
            f"{pct(c['right'], c['src_notes']):>7}"
            f"{c['pitch_right']:>4}/{c['src_notes']:<2}"
            f"{c['dur_right']:>3}/{c['src_notes']:<2}"
            f"{c['missed_notes']:>4}"
            f"{c['extra']:>6}"
            f"{'ok' if src['key'] == out['key'] else out['key']:>5}"
            f"{'ok' if src['times'] == out['times'] else '/'.join(out['times'])[:5]:>6}"
            f"{out['bars_page']:>4}/{src['bars_page']:<3}"
            f"{out['played_full'] or 0:>4}/{src['played_full'] or 0:<3}"
            f"{c['found_tie>']:>3}/{c['src_tie>']:<3}"
            f"{c['found_slur>']:>3}/{c['src_slur>']:<3}"
            f"{c['found_marks']:>3}/{c['src_marks']:<3}"
            f"{c['found_dyn']:>2}/{c['src_dyn']:<3}"
            f"{out['repaired']:>5}"
            f"{(sum(sp) / len(sp)) if sp else 0:>8.1f}"
        )
        k = by_kind.setdefault(row["kind"], Counter())
        k.update(c)
        k["cases"] += 1
        k["repaired"] += out["repaired"]
        k["bars"] += out["bars_page"]
        k["key_ok"] += src["key"] == out["key"]
        k["played_ok"] += src["played_full"] == out["played_full"]
        k["time_ok"] += src["times"] == out["times"]
        for m, v in row["compare"]["mistakes"].items():
            k["m:" + m] += v

    print("\nright = pitch and duration both right, as a share of the source's notes (rests counted apart)")
    print("bars = bars on the page read/source; played = bars played once repeats are unrolled, read/source")
    print("ties, slurs, marks (articulations and bowings), dyn = found/source")
    print("fixed = bars the app's importer had to repair\n")

    for kind, k in by_kind.items():
        mistakes = ", ".join(f"{m[2:]} {v}" for m, v in sorted(k.items(), key=lambda x: -x[1]) if m.startswith("m:"))
        print(
            f"{kind:<11} {k['cases']} cases: {k['right']}/{k['src_notes']} notes right ({pct(k['right'], k['src_notes'])}), "
            f"pitch {pct(k['pitch_right'], k['src_notes'])}, duration {pct(k['dur_right'], k['src_notes'])}, "
            f"rests {k['rests_right']}/{k['src_rests']}, key {k['key_ok']}/{k['cases']}, time {k['time_ok']}/{k['cases']}, "
            f"repeats played right {k['played_ok']}/{k['cases']}, ties {k['found_tie>']}/{k['src_tie>']}, slurs {k['found_slur>']}/{k['src_slur>']}, "
            f"bars repaired {k['repaired']}/{k['bars']}"
        )
        if mistakes:
            print(f"{'':<12}mistakes: {mistakes}")

    print("\nmistakes by case:")
    for row in rows:
        if "compare" in row and row["compare"]["examples"]:
            ex = row["compare"]["examples"]
            print(f"  {row['name']}: " + "; ".join(ex[:12]) + (f"; and {len(ex) - 12} more" if len(ex) > 12 else ""))
        if "out" in row and row["out"]["repairs"]:
            print(f"  {row['name']} repairs: " + "; ".join(row["out"]["repairs"][:6]))

    timed = [r for r in rows if r.get("page_seconds") and r["status"] == "done"]
    if timed:
        print("\ntiming:")
        if cold_start is not None:
            print(f"  container start to ready: {cold_start:.1f} s")
        first = [r for r in timed if r["first_job"]]
        warm = [s for r in timed if not r["first_job"] and r["kind"] not in ("photo-48mp",) for s in r["page_seconds"]]
        for r in first:
            print(f"  first job after start ({r['name']}): {r['page_seconds'][0]:.1f} s recognition, {r['wall']:.1f} s submit to result")
        for r in timed:
            if r["kind"] == "rerun":
                print(f"  same page again, warm: {r['page_seconds'][0]:.1f} s recognition, {r['wall']:.1f} s submit to result")
        if warm:
            warm.sort()
            print(f"  warm pages: median {warm[len(warm) // 2]:.1f} s, range {warm[0]:.1f} to {warm[-1]:.1f} s over {len(warm)} pages")
        for r in timed:
            if r["kind"] == "photo-48mp":
                print(f"  48 MP photo: {r['page_seconds'][0]:.1f} s recognition, {r['wall']:.1f} s submit to result")
    if peak is not None:
        print(f"  container peak memory: {peak:.0f} MB")


if __name__ == "__main__":
    main()
