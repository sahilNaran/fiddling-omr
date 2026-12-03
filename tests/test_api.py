# SPDX-License-Identifier: AGPL-3.0-or-later
"""The API and the lanes, on the local backends with a stand-in for the recognition process.

No models, no Docker, and no network: the app runs in process through httpx.ASGITransport.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SERVICE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_ROOT))

import httpx

from app.config import Settings
from app.jobs import Charge, Job, lane_budget, lane_count, lane_pages, lane_reservation, plan
from app.lanes import run_lane
from app.local import DiskBlobs, LocalLauncher, MemoryJobs
from app.main import Backend, build_app
from app.worker import Outcome

TOKEN = "secret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeReader:
    """Stands in for worker.Worker. "Reads" a page to a tiny score naming the page."""

    def __init__(self) -> None:
        self.prepared: list[int] = []
        self.read_pages: list[int] = []
        self.fail_prepare: dict[int, tuple[str, str]] = {}
        self.fail_read: dict[int, tuple[str, str]] = {}
        self.during_read = None  # called with the page number, mid-read
        self.peak_rss_mb = 1000.0
        self.restarts = 0
        self._lock = threading.Lock()

    def prepare(self, upload: Path, target: Path, number: int, timeout: float) -> Outcome:
        with self._lock:
            self.prepared.append(number)
        if number in self.fail_prepare:
            code, message = self.fail_prepare[number]
            return Outcome(False, error_code=code, error_message=message)
        target.write_bytes(upload.read_bytes())
        return Outcome(True)

    def read(self, page: Path, number: int, timeout: float) -> Outcome:
        with self._lock:
            self.read_pages.append(number)
        if self.during_read:
            self.during_read(number)
        if number in self.fail_read:
            code, message = self.fail_read[number]
            return Outcome(False, error_code=code, error_message=message)
        return Outcome(True, musicxml=f"<page n='{number}'/>", seconds=float(number))

    def join(self, pages: list[str], workdir: Path, timeout: float) -> Outcome:
        return Outcome(True, musicxml="<score>" + "".join(pages) + "</score>")


class FakeAwsLauncher:
    """Records launches, as the Lambda launcher would make them, and sets deadlines."""

    name = "aws"
    engine_name = "homr"
    engine_version = "test"
    ready = True

    def __init__(self) -> None:
        self.launched: list[tuple] = []

    def launch(self, job_id: str, lane: int, lane_size: int, month: str, reserved: float) -> None:
        self.launched.append((job_id, lane, lane_size, month, reserved))


def _settings(work: Path, **changes) -> Settings:
    s = Settings(token=TOKEN, work_dir=work, max_pages=10, max_page_bytes=1024 * 1024)
    for k, v in changes.items():
        setattr(s, k, v)
    return s


class Harness:
    def __init__(self, test: unittest.TestCase, launcher: str = "local", **changes) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="omr-test-"))
        test.addCleanup(shutil.rmtree, self.work, True)
        self.s = _settings(self.work, **changes)
        self.store = MemoryJobs()
        self.blobs = DiskBlobs(self.work / "jobs")
        self.reader = FakeReader()
        if launcher == "local":
            self.launcher = LocalLauncher(self.store, self.blobs, self.reader, self.s)
            self.launcher._loaded = True
        else:
            self.launcher = FakeAwsLauncher()
        self.app = build_app(Backend(self.store, self.blobs, self.launcher), self.s)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        test.addAsyncCleanup(self.client.aclose)

    async def create(self, sizes: list[int], kind: str = "image/jpeg", headers=AUTH) -> httpx.Response:
        return await self.client.post(
            "/v1/jobs", headers=headers, json={"pages": [{"bytes": n, "type": kind} for n in sizes]}
        )

    async def upload_all(self, job: dict, body=lambda n, size: bytes([n]) * size) -> None:
        for target in job["uploads"]:
            size = job["_sizes"][target["page"] - 1]
            r = await self.client.request(
                target["method"], target["url"], headers=target["headers"], content=body(target["page"], size)
            )
            assert r.status_code == 200, r.text

    async def submit(self, sizes: list[int]) -> dict:
        r = await self.create(sizes)
        assert r.status_code == 201, r.text
        job = r.json() | {"_sizes": sizes}
        await self.upload_all(job)
        r = await self.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        assert r.status_code == 202, r.text
        return r.json()

    async def get(self, job_id: str) -> httpx.Response:
        return await self.client.get(f"/v1/jobs/{job_id}", headers=AUTH)


class LaneMathTests(unittest.TestCase):
    def test_pages_are_dealt_round_the_lanes(self) -> None:
        self.assertEqual(lane_count(10, 4), 4)
        self.assertEqual(lane_count(2, 4), 2)
        self.assertEqual([lane_pages(10, 4, n) for n in range(4)], [[1, 5, 9], [2, 6, 10], [3, 7], [4, 8]])
        self.assertEqual(lane_pages(1, 1, 0), [1])

    def test_budget_and_reservation(self) -> None:
        self.assertEqual(lane_budget(3, 180, 60, 900), 600)
        self.assertEqual(lane_budget(5, 180, 60, 900), 900)  # capped by the Lambda timeout
        s = Settings(page_timeout=180, lane_overhead=60, worker_timeout=900, worker_memory_mb=3008, workers_per_job=4)
        self.assertAlmostEqual(lane_reservation(1, s), (240 + 10) * 3008 / 1024, places=2)
        lanes, reservations, longest = plan(10, s)
        self.assertEqual(lanes, 4)
        self.assertEqual(longest, 600)
        self.assertEqual(len(reservations), 4)
        self.assertGreater(reservations[0], reservations[3])


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_three_page_scan_end_to_end(self) -> None:
        h = Harness(self)
        r = await h.create([100, 200, 300])
        self.assertEqual(r.status_code, 201)
        job = r.json()
        self.assertEqual(job["status"], "uploading")
        self.assertEqual(r.headers["Retry-After"], "2")
        self.assertEqual(r.headers["Location"], f"/v1/jobs/{job['id']}")
        self.assertEqual([u["page"] for u in job["uploads"]], [1, 2, 3])
        self.assertTrue(all(u["method"] == "PUT" for u in job["uploads"]))
        self.assertEqual(job["uploads"][0]["headers"], {"Content-Type": "image/jpeg"})
        self.assertIn("key=", job["uploads"][0]["url"])
        self.assertIsNotNone(job["upload_expires_at"])

        await h.upload_all(job | {"_sizes": [100, 200, 300]})
        r = await h.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json()["status"], "queued")
        self.assertEqual(r.json()["queue_position"], 1)

        self.assertEqual(sorted(h.launcher.drain()), ["done", "lane_done", "lane_done"])
        done = (await h.get(job["id"])).json()
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["page_seconds"], [1.0, 2.0, 3.0])
        self.assertNotIn("Retry-After", (await h.get(job["id"])).headers)
        r = await h.client.get(f"/v1/jobs/{job['id']}/musicxml", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text, "<score><page n='1'/><page n='2'/><page n='3'/></score>")
        # Only the score is left: uploads and pages read are gone.
        self.assertEqual([p.name for p in (h.work / "jobs" / job["id"]).iterdir()], ["score.musicxml"])
        self.assertEqual(list((h.work / "lanes").iterdir()), [])

        self.assertEqual((await h.client.delete(f"/v1/jobs/{job['id']}", headers=AUTH)).status_code, 204)
        self.assertEqual((await h.get(job["id"])).status_code, 404)
        self.assertFalse((h.work / "jobs" / job["id"]).exists())

    async def test_create_refuses_what_it_should(self) -> None:
        h = Harness(self, max_pages=2)
        cases = [
            (await h.create([10], headers={}), 401, "unauthorised"),
            (await h.create([10], headers={"Authorization": "Bearer wrong"}), 401, "unauthorised"),
            (await h.create([]), 400, "no_pages"),
            (await h.create([10, 10, 10]), 413, "too_many_pages"),
            (await h.create([2 * 1024 * 1024]), 413, "page_too_large"),
            (await h.create([10], kind="image/heic"), 415, "unsupported_image"),
            (await h.client.post("/v1/jobs", headers=AUTH, content=b"not json"), 400, "bad_upload"),
            (await h.client.post("/v1/jobs", headers=AUTH, json={"pages": [{"bytes": "1"}]}), 400, "bad_upload"),
            (await h.client.post("/v1/jobs", headers=AUTH, json={"pages": [{"bytes": 0, "type": "image/png"}]}), 400, "bad_upload"),
            (await h.client.post("/v1/jobs", headers=AUTH, json=[1]), 400, "bad_upload"),
        ]
        for r, status, code in cases:
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (status, code), r.text)
        self.assertEqual(h.store.all(), [])

    async def test_uploads_must_match_what_was_declared(self) -> None:
        h = Harness(self)
        job = (await h.create([100])).json()
        url = job["uploads"][0]["url"]
        r = await h.client.put(url, headers={"Content-Type": "image/jpeg"}, content=b"x" * 99)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "bad_upload"))
        r = await h.client.put(url, headers={"Content-Type": "image/png"}, content=b"x" * 100)
        self.assertEqual(r.status_code, 400)
        r = await h.client.put(url.replace("key=", "key=x"), headers={"Content-Type": "image/jpeg"}, content=b"x" * 100)
        self.assertEqual(r.status_code, 403)
        # Nothing arrived, so the start names the page.
        r = await h.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "bad_upload"))
        self.assertIn("Page 1", r.json()["error"]["message"])
        # A wrong-sized object (as a storage service might hold) is refused too.
        h.blobs.write(job["id"], "upload-01", b"x" * 50)
        r = await h.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        self.assertEqual(r.status_code, 409)
        self.assertIn("Page 1 is 50 bytes", r.json()["error"]["message"])
        r = await h.client.put(url, headers={"Content-Type": "image/jpeg"}, content=b"x" * 100)
        self.assertEqual(r.status_code, 200)
        r = await h.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        self.assertEqual(r.status_code, 202)
        # Once started, the upload address is closed.
        r = await h.client.put(url, headers={"Content-Type": "image/jpeg"}, content=b"x" * 100)
        self.assertEqual(r.status_code, 403)

    async def test_start_is_idempotent(self) -> None:
        h = Harness(self, max_pages_per_day=10)
        job = await h.submit([10, 10])
        again = await h.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        self.assertEqual(again.status_code, 202)
        self.assertEqual(again.json()["status"], "queued")
        self.assertEqual(again.headers["Retry-After"], "2")
        self.assertEqual(h.launcher.queue.qsize(), 2, "two lanes, launched once")
        self.assertEqual(h.store.usage(*_today())[0], 2, "charged once")
        h.launcher.drain()
        third = await h.client.post(f"/v1/jobs/{job['id']}/start", headers=AUTH)
        self.assertEqual(third.json()["status"], "done")
        self.assertEqual(h.launcher.queue.qsize(), 0)

    async def test_daily_ceiling_at_its_edge(self) -> None:
        h = Harness(self, max_pages_per_day=3)
        a = (await h.create([10, 10])).json()
        b = (await h.create([10])).json()
        c = (await h.create([10])).json()
        for job in (a, b, c):
            await h.upload_all(job | {"_sizes": [10] * job["pages"]})
        self.assertEqual((await h.client.post(f"/v1/jobs/{a['id']}/start", headers=AUTH)).status_code, 202)
        self.assertEqual((await h.client.post(f"/v1/jobs/{b['id']}/start", headers=AUTH)).status_code, 202)
        r = await h.client.post(f"/v1/jobs/{c['id']}/start", headers=AUTH)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "daily_limit"))
        self.assertEqual(r.json()["error"]["message"], "The sheet reader has read all it can for today. Try again tomorrow.")
        self.assertEqual((await h.get(c["id"])).json()["status"], "uploading")
        # A new job is told at once, before it sends anything.
        r = await h.create([10])
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "daily_limit"))
        self.assertEqual(h.store.usage(*_today())[0], 3)

    async def test_monthly_ceiling_at_its_edge_and_the_settle(self) -> None:
        h = Harness(self, workers_per_job=1)
        one = lane_reservation(1, h.s)
        h.s.max_gb_seconds_per_month = one * 2
        a = await h.submit([10])
        b = await h.submit([10])
        self.assertEqual(b["status"], "queued")
        self.assertAlmostEqual(h.store.usage(*_today())[1], 2 * one, places=2)
        r = await h.create([10])
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "monthly_limit"))
        self.assertEqual(
            r.json()["error"]["message"], "The sheet reader has read all it can for this month. Try again next month."
        )
        # Each lane gives back what it didn't use.
        h.launcher.drain()
        used = h.store.usage(*_today())[1]
        self.assertGreaterEqual(used, 0)
        self.assertLess(used, 1)
        self.assertEqual((await h.get(a["id"])).json()["status"], "done")
        self.assertEqual((await h.create([10])).status_code, 201)

    async def test_a_failing_page_fails_the_job_and_stops_the_rest(self) -> None:
        h = Harness(self, workers_per_job=2)
        h.reader.fail_read[1] = ("unreadable", "Page 1 doesn't show any staves that could be read.")
        job = await h.submit([10, 10, 10, 10])
        self.assertEqual(h.launcher.drain(), ["failed", "skipped"])
        self.assertEqual(h.reader.read_pages, [1], "nothing after the failure")
        failed = (await h.get(job["id"])).json()
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "unreadable")
        self.assertIsNone(failed["page_seconds"])
        self.assertFalse((h.work / "jobs" / job["id"]).exists(), "a failed job keeps nothing")
        r = await h.client.get(f"/v1/jobs/{job['id']}/musicxml", headers=AUTH)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "job_failed"))

    async def test_a_late_failure_stops_the_other_lane_at_its_next_page(self) -> None:
        h = Harness(self, workers_per_job=2)
        job = await h.submit([10, 10, 10, 10])
        # Lane 1 (pages 1, 3) and lane 2 (pages 2, 4) run side by side: page 2 fails while
        # lane 1 is reading page 1.
        def during(number: int) -> None:
            if number == 1:
                h.store.fail(job["id"], {"code": "unreadable", "message": "Page 2 couldn't be read."}, time.time(), 60)
        h.reader.during_read = during
        self.assertEqual(h.launcher.drain(), ["stopped", "skipped"])
        self.assertEqual(h.reader.read_pages, [1])

    async def test_image_checks_happen_in_the_worker(self) -> None:
        h = Harness(self)
        h.reader.fail_prepare[2] = ("image_too_small", "Page 2 is 10x10 pixels, too small to read.")
        job = await h.submit([10, 10])
        h.launcher.drain()
        failed = (await h.get(job["id"])).json()
        self.assertEqual(failed["error"], {"code": "image_too_small", "message": "Page 2 is 10x10 pixels, too small to read."})

    async def test_deleting_a_job_mid_read_keeps_nothing(self) -> None:
        h = Harness(self, workers_per_job=1)
        job = await h.submit([10, 10, 10])

        def during(number: int) -> None:
            if number == 2:
                h.store.delete(job["id"])
                h.blobs.delete_job(job["id"])
        h.reader.during_read = during
        self.assertEqual(h.launcher.drain(), ["stopped"])
        self.assertEqual(h.reader.read_pages, [1, 2], "page 3 never starts")
        self.assertFalse((h.work / "jobs" / job["id"]).exists())
        self.assertEqual(list((h.work / "lanes").iterdir()), [])

    async def test_delete_works_in_every_state(self) -> None:
        h = Harness(self)
        uploading = (await h.create([10])).json()
        queued = await h.submit([10])
        for job in (uploading, queued):
            self.assertEqual((await h.client.delete(f"/v1/jobs/{job['id']}", headers=AUTH)).status_code, 204)
            self.assertEqual((await h.get(job["id"])).status_code, 404)
        self.assertEqual(h.launcher.drain(), ["skipped"])
        self.assertEqual(h.reader.read_pages, [])

    async def test_the_deadline_fails_a_job_that_never_finishes(self) -> None:
        h = Harness(self, launcher="aws", workers_per_job=4, page_timeout=180, lane_overhead=60, queue_room=300)
        job = await h.submit([10] * 10)
        self.assertEqual([l[1:3] for l in h.launcher.launched], [(0, 3), (1, 3), (2, 2), (3, 2)])
        self.assertEqual(h.launcher.launched[0][4], lane_reservation(3, h.s))
        self.assertEqual((await h.get(job["id"])).headers["Retry-After"], "2")
        self.assertIsNone(job["queue_position"])
        deadline = h.store.get(job["id"]).deadline
        self.assertAlmostEqual(deadline - time.time(), 300 + 600 + 30, delta=5)
        with mock.patch("app.main.time.time", return_value=deadline + 1):
            late = (await h.get(job["id"])).json()
        self.assertEqual(late["status"], "failed")
        self.assertEqual(late["error"]["code"], "timeout")
        self.assertFalse((h.work / "jobs" / job["id"]).exists())

    async def test_the_sweep(self) -> None:
        h = Harness(self, launcher="aws", job_ttl=420)
        service = h.app.state.service
        done = await h.submit([10])
        h.store.claim_lane(done["id"], 0, "t", time.time())
        h.store.finish_lane(done["id"], 0)
        h.store.claim_finish(done["id"], "t")
        h.store.complete(done["id"], "t", time.time(), 420)
        h.blobs.put_text(done["id"], "score.musicxml", "<x/>")
        stale = (await h.create([10])).json()
        running = await h.submit([10])
        orphan = h.work / "jobs" / "orphanorphanorphanorph"
        orphan.mkdir(parents=True)
        (orphan / "page-01.musicxml").write_text("<x/>")
        old = time.time() - 3600
        import os
        os.utime(orphan, (old, old))

        later = time.time() + 421
        self.assertEqual(service.sweep(time.time())["orphans"], 1)
        self.assertFalse(orphan.exists())
        result = service.sweep(later)
        self.assertEqual(result["removed"], 1, "the finished job, at its expiry")
        self.assertIsNone(h.store.get(done["id"]))
        self.assertFalse((h.work / "jobs" / done["id"]).exists())
        self.assertIsNotNone(h.store.get(stale["id"]), "an upload gets 15 minutes")
        result = service.sweep(time.time() + 901)
        self.assertIsNone(h.store.get(stale["id"]))
        self.assertEqual(result["timed_out"], 1)
        self.assertEqual(h.store.get(running["id"]).error["code"], "timeout")

    async def test_health_and_source(self) -> None:
        h = Harness(self)
        r = await h.client.get("/health")
        self.assertEqual(r.json()["status"], "ok")
        self.assertEqual(r.json()["limits"], {"max_pages": 10, "max_page_bytes": 1024 * 1024, "max_pixels": 60_000_000})
        self.assertEqual((await h.client.get("/source")).json()["licence"], "AGPL-3.0-or-later")
        self.assertEqual((await h.client.get("/wp-login.php")).status_code, 404)
        r = await h.client.put(
            "/v1/uploads/x/1", headers={"Content-Length": str(3 * 1024 * 1024)}, content=b""
        )
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (413, "request_too_large"))


class LaneRaceTests(unittest.TestCase):
    def test_exactly_one_lane_finishes_however_they_interleave(self) -> None:
        for attempt in range(20):
            work = Path(tempfile.mkdtemp(prefix="omr-race-"))
            self.addCleanup(shutil.rmtree, work, True)
            s = _settings(work, workers_per_job=4)
            store, blobs, reader = MemoryJobs(), DiskBlobs(work / "jobs"), FakeReader()
            job = Job(id=f"race{attempt:018d}", page_bytes=[5] * 10, page_types=["image/png"] * 10,
                      created_at=time.time(), upload_expires_at=time.time() + 600)
            store.create(job)
            for n in range(1, 11):
                blobs.write(job.id, f"upload-{n:02d}", b"x" * 5)
            charge = Charge("d", 10, 0, "m", 1.0, 0)
            self.assertEqual(store.start(job.id, 4, None, charge), "started")
            results: list[str] = []
            barrier = threading.Barrier(5)

            def lane(n: int, token: str) -> None:
                barrier.wait()
                results.append(run_lane(store, blobs, reader, s, job.id, n, token, 60, work / "lanes"))

            # Four lanes, and a second delivery of lane 1.
            threads = [threading.Thread(target=lane, args=(n, f"t{n}")) for n in range(4)]
            threads.append(threading.Thread(target=lane, args=(0, "duplicate")))
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(results), ["done", "lane_done", "lane_done", "lane_done", "skipped"])
            final = store.get(job.id)
            self.assertEqual(final.status, "done")
            self.assertEqual(sorted(final.page_seconds), list(range(1, 11)))
            self.assertEqual(sorted(reader.read_pages), list(range(1, 11)), "no page read twice")
            self.assertEqual(blobs.get_text(job.id, "score.musicxml"),
                             "<score>" + "".join(f"<page n='{n}'/>" for n in range(1, 11)) + "</score>")


def _today() -> tuple[str, str]:
    from app.jobs import day_key, month_key

    now = time.time()
    return day_key(now), month_key(now)


if __name__ == "__main__":
    unittest.main()
