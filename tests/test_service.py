# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit and ASGI tests for homr_fixes, Worker lifecycle, and main API concurrency/reaping."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import signal
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

SERVICE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_ROOT))

from app import homr_fixes
from app.worker import Worker

try:
    import httpx
    from app import main
    from PIL import Image
    from starlette.datastructures import UploadFile

    HAS_WEB_DEPS = True
except ModuleNotFoundError:
    HAS_WEB_DEPS = False


def _score(measures_xml: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<score-partwise version="4.0">'
        '<part id="P1">'
        f"{measures_xml}"
        "</part>"
        "</score-partwise>"
    )


def _valid_png_bytes(width: int = 320, height: int = 320) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


class HomrFixesTests(unittest.TestCase):
    def test_single_empty_measure_moves_barlines_and_carried_elements(self) -> None:
        raw = _score(
            '<measure number="1"><note><pitch><step>C</step><octave>4</octave></pitch></note></measure>'
            '<measure number="2">'
            "<attributes><divisions>4</divisions></attributes>"
            '<print new-system="yes"/>'
            "<direction><direction-type><words>p</words></direction-type></direction>"
            '<barline location="right"><ending type="stop" number="1"/><repeat direction="backward"/></barline>'
            '<barline location="left"><ending type="start" number="2"/></barline>'
            "</measure>"
            '<measure number="3"><note><pitch><step>D</step><octave>4</octave></pitch></note></measure>'
        )
        repaired = ET.fromstring(homr_fixes.repair(raw))
        measures = repaired.findall(".//measure")
        self.assertEqual([m.get("number") for m in measures], ["1", "2"])

        m1_right = measures[0].find("barline[@location='right']")
        self.assertIsNotNone(m1_right)
        assert m1_right is not None
        self.assertEqual([c.tag for c in m1_right], ["ending", "repeat"])
        self.assertEqual(m1_right.find("ending").get("type"), "stop")  # type: ignore[union-attr]

        m2 = measures[1]
        self.assertEqual(
            [c.tag for c in m2],
            ["attributes", "print", "barline", "direction", "note"],
        )
        m2_left = m2.find("barline[@location='left']")
        self.assertIsNotNone(m2_left)
        assert m2_left is not None
        self.assertEqual(m2_left.find("ending").get("number"), "2")  # type: ignore[union-attr]

    def test_consecutive_empty_measures_preserve_order_and_target_next_non_empty(self) -> None:
        raw = _score(
            '<measure number="1"><note/></measure>'
            '<measure number="2">'
            '<attributes><divisions>1</divisions></attributes>'
            '<direction><direction-type><words>first</words></direction-type></direction>'
            '<barline location="left"><ending type="start" number="2"/></barline>'
            "</measure>"
            '<measure number="3">'
            '<print new-page="yes"/>'
            '<direction><direction-type><words>second</words></direction-type></direction>'
            '<barline location="right"><repeat direction="forward"/></barline>'
            "</measure>"
            '<measure number="4">'
            '<attributes><divisions>2</divisions></attributes>'
            "<note/>"
            "</measure>"
        )
        repaired = ET.fromstring(homr_fixes.repair(raw))
        measures = repaired.findall(".//measure")
        self.assertEqual([m.get("number") for m in measures], ["1", "2"])

        m2 = measures[1]
        # Carried elements from measure 2 then measure 3, ahead of measure 4's own attributes/note.
        words = [w.text for w in m2.findall(".//words")]
        self.assertEqual(words, ["first", "second"])
        divs = [d.text for d in m2.findall("./attributes/divisions")]
        self.assertEqual(divs, ["1", "2"])
        tags = [c.tag for c in m2]
        self.assertLess(tags.index("direction"), tags.index("print"))
        self.assertLess(tags.index("print"), tags.index("note"))

        # Both left ending and forward repeat (moved from right) land on m2's left barline,
        # with ending placed before repeat.
        m2_left = m2.find("barline[@location='left']")
        self.assertIsNotNone(m2_left)
        assert m2_left is not None
        self.assertEqual([c.tag for c in m2_left], ["ending", "repeat"])
        self.assertEqual(m2_left.find("repeat").get("direction"), "forward")  # type: ignore[union-attr]
        self.assertIsNone(measures[0].find("barline[@location='right']"))

    def test_trailing_empty_measures_keep_right_barlines_and_drop_left_forward_repeat(self) -> None:
        raw = _score(
            '<measure number="1"><note/></measure>'
            '<measure number="2">'
            '<barline location="right"><ending type="stop" number="2"/><bar-style>light-heavy</bar-style></barline>'
            '<barline location="left"><repeat direction="forward"/></barline>'
            "</measure>"
            '<measure number="3">'
            '<barline location="right"><repeat direction="forward"/></barline>'
            '<barline location="left"><ending type="start" number="3"/></barline>'
            "</measure>"
        )
        repaired = ET.fromstring(homr_fixes.repair(raw))
        measures = repaired.findall(".//measure")
        self.assertEqual([m.get("number") for m in measures], ["1"])

        m1_right = measures[0].find("barline[@location='right']")
        self.assertIsNotNone(m1_right)
        assert m1_right is not None
        self.assertIsNotNone(m1_right.find("ending[@type='stop']"))
        self.assertIsNotNone(m1_right.find("bar-style"))
        self.assertIsNone(m1_right.find("repeat"))
        self.assertIsNone(m1_right.find("ending[@type='start']"))

    def test_all_empty_measures_keep_one_measure_and_no_misplaced_forward_repeat(self) -> None:
        raw = _score(
            '<measure number="0"><attributes><divisions>1</divisions></attributes></measure>'
            '<measure number="1">'
            '<barline location="left"><repeat direction="forward"/></barline>'
            '<barline location="right"><bar-style>light-heavy</bar-style></barline>'
            "</measure>"
        )
        repaired = ET.fromstring(homr_fixes.repair(raw))
        measures = repaired.findall(".//measure")
        self.assertEqual([m.get("number") for m in measures], ["0"])
        right = measures[0].find("barline[@location='right']")
        self.assertIsNotNone(right)
        assert right is not None
        self.assertIsNotNone(right.find("bar-style"))
        self.assertIsNone(right.find("repeat"))

    def test_leading_consecutive_empty_measures(self) -> None:
        raw = _score(
            '<measure number="1">'
            "<attributes><divisions>4</divisions></attributes>"
            '<barline location="right"><repeat direction="backward"/></barline>'
            "</measure>"
            '<measure number="2">'
            "<direction><direction-type><words>Allegro</words></direction-type></direction>"
            '<barline location="left"><repeat direction="forward"/></barline>'
            "</measure>"
            '<measure number="3"><note/></measure>'
        )
        repaired = ET.fromstring(homr_fixes.repair(raw))
        measures = repaired.findall(".//measure")
        self.assertEqual([m.get("number") for m in measures], ["1"])
        left = measures[0].find("barline[@location='left']")
        self.assertIsNotNone(left)
        assert left is not None
        repeats = left.findall("repeat")
        self.assertEqual(len(repeats), 1)
        self.assertEqual(repeats[0].get("direction"), "forward")
        self.assertEqual([w.text for w in measures[0].findall(".//words")], ["Allegro"])


class _FakeConn:
    def __init__(self, *, poll_result: bool = True, recv_value=None, recv_error=None) -> None:
        self.poll_result = poll_result
        self.recv_value = recv_value
        self.recv_error = recv_error
        self.sent: list[object] = []
        self.closed = False

    def poll(self, timeout: float = 0) -> bool:
        return self.poll_result

    def send(self, obj: object) -> None:
        self.sent.append(obj)

    def recv(self) -> object:
        if self.recv_error is not None:
            raise self.recv_error
        return self.recv_value

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    def __init__(self, *, alive: bool = True) -> None:
        self.alive = alive
        self.started = False
        self.killed = False
        self.joined_with: list[float | None] = []

    def start(self) -> None:
        self.started = True

    def is_alive(self) -> bool:
        return self.alive

    def kill(self) -> None:
        self.killed = True
        self.alive = False

    def join(self, timeout: float | None = None) -> None:
        self.joined_with.append(timeout)


class WorkerLifecycleTests(unittest.TestCase):
    def test_start_timeout_kills_joins_closes_pipe_and_clears_ready(self) -> None:
        parent = _FakeConn(poll_result=False)
        child = _FakeConn()
        proc = _FakeProc(alive=True)
        fake_ctx = mock.Mock()
        fake_ctx.Pipe.return_value = (parent, child)
        fake_ctx.Process.return_value = proc

        worker = Worker(max_side=4032, max_jobs_per_process=50, startup_timeout=1)
        worker.ready = True
        with mock.patch("app.worker._ctx", fake_ctx), self.assertRaises(RuntimeError):
            worker.start()

        self.assertTrue(child.closed)
        self.assertTrue(parent.closed)
        self.assertTrue(proc.killed)
        self.assertEqual(proc.joined_with, [5])
        self.assertFalse(worker.ready)
        self.assertIsNone(worker._proc)
        self.assertIsNone(worker._conn)

    def test_run_timeout_cleans_up_conn_proc_and_ready(self) -> None:
        conn = _FakeConn(poll_result=False)
        proc = _FakeProc(alive=True)
        worker = Worker(max_side=4032, max_jobs_per_process=50)
        worker._conn = conn  # type: ignore[assignment]
        worker._proc = proc  # type: ignore[assignment]
        worker.ready = True

        outcome = worker.run([Path("p1.jpg")], Path("work"), timeout=0.01)

        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error_code, "timeout")
        self.assertTrue(proc.killed)
        self.assertEqual(proc.joined_with, [5])
        self.assertTrue(conn.closed)
        self.assertIsNone(worker._conn)
        self.assertIsNone(worker._proc)
        self.assertFalse(worker.ready)

    def test_run_eoferror_cleans_up_conn_proc_and_ready(self) -> None:
        conn = _FakeConn(poll_result=True, recv_error=EOFError())
        proc = _FakeProc(alive=True)
        worker = Worker(max_side=4032, max_jobs_per_process=50)
        worker._conn = conn  # type: ignore[assignment]
        worker._proc = proc  # type: ignore[assignment]
        worker.ready = True

        outcome = worker.run([Path("p1.jpg")], Path("work"), timeout=1.0)

        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error_code, "engine_crashed")
        self.assertTrue(conn.closed)
        self.assertIsNone(worker._conn)
        self.assertIsNone(worker._proc)
        self.assertFalse(worker.ready)
        self.assertGreaterEqual(len(proc.joined_with), 1)

    def test_stop_closes_conn_and_clears_state(self) -> None:
        conn = _FakeConn()
        proc = _FakeProc(alive=False)
        worker = Worker(max_side=4032, max_jobs_per_process=50)
        worker._conn = conn  # type: ignore[assignment]
        worker._proc = proc  # type: ignore[assignment]
        worker.ready = True

        worker.stop()

        self.assertEqual(conn.sent, [None])
        self.assertTrue(conn.closed)
        self.assertEqual(proc.joined_with, [5])
        self.assertIsNone(worker._conn)
        self.assertIsNone(worker._proc)
        self.assertFalse(worker.ready)


@unittest.skipUnless(HAS_WEB_DEPS, "fastapi/httpx/PIL not installed")
class MainApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._workdir = SERVICE_ROOT / ".test-work-omr"
        shutil.rmtree(self._workdir, ignore_errors=True)
        self._workdir.mkdir(parents=True, exist_ok=True)
        self._png = _valid_png_bytes()

        self._orig = {
            "TOKEN": main.TOKEN,
            "MAX_WAITING": main.MAX_WAITING,
            "MAX_PAGES_PER_DAY": main.MAX_PAGES_PER_DAY,
            "IDLE_EXIT": main.IDLE_EXIT,
            "WORK_DIR": main.WORK_DIR,
            "last_request": main.last_request,
            "in_flight_uploads": main.in_flight_uploads,
        }
        main.jobs.clear()
        main.accepted.clear()
        while not main.queue.empty():
            main.queue.get_nowait()
        main.WORK_DIR = self._workdir
        main.TOKEN = "secret-token"
        main.MAX_WAITING = 20
        main.MAX_PAGES_PER_DAY = 0
        main.IDLE_EXIT = 0
        main.in_flight_uploads = 0
        main.last_request = time.monotonic()

    async def asyncTearDown(self) -> None:
        main.jobs.clear()
        main.accepted.clear()
        while not main.queue.empty():
            main.queue.get_nowait()
        for k, v in self._orig.items():
            setattr(main, k, v)
        shutil.rmtree(self._workdir, ignore_errors=True)

    async def test_toctou_max_waiting_concurrency(self) -> None:
        main.MAX_WAITING = 1
        orig_read = UploadFile.read
        reached = 0
        all_entered = asyncio.Event()

        async def slow_read(upload_self: UploadFile, size: int = -1) -> bytes:
            nonlocal reached
            reached += 1
            if reached == 3:
                all_entered.set()
            await asyncio.wait_for(all_entered.wait(), timeout=2.0)
            return await orig_read(upload_self, size)

        transport = httpx.ASGITransport(app=main.app)
        headers = {"Authorization": "Bearer secret-token"}
        with mock.patch.object(UploadFile, "read", slow_read):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                responses = await asyncio.gather(
                    *(
                        client.post(
                            "/v1/jobs",
                            headers=headers,
                            files=[("pages", ("p1.png", self._png, "image/png"))],
                        )
                        for _ in range(3)
                    )
                )

        statuses = sorted(r.status_code for r in responses)
        self.assertEqual(statuses, [202, 503, 503])
        rejected_codes = [r.json()["error"]["code"] for r in responses if r.status_code == 503]
        self.assertEqual(rejected_codes, ["queue_full", "queue_full"])
        self.assertEqual(len(main.jobs), 1)
        self.assertEqual(main.in_flight_uploads, 0)
        # Only the single accepted job's workdir should remain on disk.
        remaining_dirs = list(self._workdir.iterdir())
        self.assertEqual(len(remaining_dirs), 1)

    async def test_toctou_max_pages_per_day_concurrency(self) -> None:
        main.MAX_WAITING = 10
        main.MAX_PAGES_PER_DAY = 2
        orig_read = UploadFile.read
        reached = 0
        all_entered = asyncio.Event()

        async def slow_read(upload_self: UploadFile, size: int = -1) -> bytes:
            nonlocal reached
            reached += 1
            if reached == 3:
                all_entered.set()
            await asyncio.wait_for(all_entered.wait(), timeout=2.0)
            return await orig_read(upload_self, size)

        transport = httpx.ASGITransport(app=main.app)
        headers = {"Authorization": "Bearer secret-token"}
        with mock.patch.object(UploadFile, "read", slow_read):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                responses = await asyncio.gather(
                    *(
                        client.post(
                            "/v1/jobs",
                            headers=headers,
                            files=[
                                ("pages", ("p1.png", self._png, "image/png")),
                                ("pages", ("p2.png", self._png, "image/png")),
                            ],
                        )
                        for _ in range(3)
                    )
                )

        statuses = sorted(r.status_code for r in responses)
        self.assertEqual(statuses, [202, 503, 503])
        rejected_codes = [r.json()["error"]["code"] for r in responses if r.status_code == 503]
        self.assertEqual(rejected_codes, ["daily_limit", "daily_limit"])
        self.assertEqual(len(main.jobs), 1)
        self.assertEqual(main._pages_today(time.time()), 2)
        self.assertEqual(len(list(self._workdir.iterdir())), 1)

    async def test_unauthenticated_requests_do_not_refresh_last_request(self) -> None:
        # A moment well before now on the monotonic clock, which a fresh machine starts near
        # zero, so an authenticated request's stamp is always later.
        sentinel = time.monotonic() - 1000.0
        main.last_request = sentinel
        transport = httpx.ASGITransport(app=main.app)

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get("/health")
            self.assertEqual(r1.status_code, 200)
            r2 = await client.get("/source")
            self.assertEqual(r2.status_code, 200)
            r3 = await client.get("/wp-login.php")
            self.assertEqual(r3.status_code, 404)
            r4 = await client.post("/v1/jobs")
            self.assertEqual(r4.status_code, 401)
            r5 = await client.post("/v1/jobs", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(r5.status_code, 401)
            r6 = await client.get("/v1/jobs/nonexistent")
            self.assertEqual(r6.status_code, 401)
            r7 = await client.post(
                "/v1/jobs", headers={"Content-Length": str(main.MAX_BODY_BYTES + 1)}
            )
            self.assertEqual(r7.status_code, 413)

            self.assertEqual(main.last_request, sentinel)
            self.assertEqual(main.in_flight_uploads, 0)

            r8 = await client.get(
                "/v1/jobs/nonexistent", headers={"Authorization": "Bearer secret-token"}
            )
            self.assertEqual(r8.status_code, 404)
            self.assertGreater(main.last_request, sentinel)

    async def test_in_flight_upload_blocks_reap_idle_exit_and_refreshes_last_request(self) -> None:
        main.IDLE_EXIT = 1
        main.last_request = time.monotonic() - 100
        orig_read = UploadFile.read
        in_upload = asyncio.Event()
        release_upload = asyncio.Event()

        async def paused_read(upload_self: UploadFile, size: int = -1) -> bytes:
            in_upload.set()
            await asyncio.wait_for(release_upload.wait(), timeout=2.0)
            return await orig_read(upload_self, size)

        transport = httpx.ASGITransport(app=main.app)
        headers = {"Authorization": "Bearer secret-token"}
        with (
            mock.patch.object(UploadFile, "read", paused_read),
            mock.patch("app.main.os.kill") as kill_mock,
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # Send an invalid (non-image) upload so jobs remains empty after it finishes,
                # allowing us to verify both in-flight blocking and last_request refresh in finally.
                task = asyncio.create_task(
                    client.post(
                        "/v1/jobs",
                        headers=headers,
                        files=[("pages", ("bad.txt", b"not-an-image", "text/plain"))],
                    )
                )
                await asyncio.wait_for(in_upload.wait(), timeout=2.0)
                self.assertEqual(main.in_flight_uploads, 1)

                # Even if last_request is well past IDLE_EXIT, reap must NOT exit mid-upload.
                main.last_request = time.monotonic() - 100
                self.assertFalse(main._reap_once())
                kill_mock.assert_not_called()

                release_upload.set()
                resp = await task
                self.assertEqual(resp.status_code, 415)
                self.assertEqual(main.in_flight_uploads, 0)

                # Right after the upload finishes, last_request was refreshed in finally so reap
                # still does not immediately exit.
                self.assertFalse(main._reap_once())
                kill_mock.assert_not_called()

                # Once genuinely idle with no jobs and no in-flight uploads, reap triggers SIGTERM.
                main.last_request = time.monotonic() - 100
                self.assertTrue(main._reap_once())
                kill_mock.assert_called_once_with(os.getpid(), signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
