# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for homr_fixes and the worker's child process. The API is in test_api.py."""

from __future__ import annotations

import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

SERVICE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_ROOT))

from app import homr_fixes
from app.worker import Outcome, Worker


def _score(measures_xml: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<score-partwise version="4.0">'
        '<part id="P1">'
        f"{measures_xml}"
        "</part>"
        "</score-partwise>"
    )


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

        worker = Worker(max_side=4032, max_pages_per_process=50, startup_timeout=1)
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
        worker = Worker(max_side=4032, max_pages_per_process=50)
        worker._conn = conn  # type: ignore[assignment]
        worker._proc = proc  # type: ignore[assignment]
        worker.ready = True

        outcome = worker.read(Path("p1.png"), 1, timeout=0.01)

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
        worker = Worker(max_side=4032, max_pages_per_process=50)
        worker._conn = conn  # type: ignore[assignment]
        worker._proc = proc  # type: ignore[assignment]
        worker.ready = True

        outcome = worker.read(Path("p1.png"), 1, timeout=1.0)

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
        worker = Worker(max_side=4032, max_pages_per_process=50)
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

    def _running(self, worker: Worker, outcome) -> _FakeProc:
        conn = _FakeConn(poll_result=True, recv_value=outcome)
        proc = _FakeProc(alive=True)
        worker._conn = conn  # type: ignore[assignment]
        worker._proc = proc  # type: ignore[assignment]
        worker.ready = True
        return proc

    def test_child_restarts_once_its_memory_passes_the_threshold(self) -> None:
        worker = Worker(max_side=4032, max_pages_per_process=50, max_child_mb=2300)
        self._running(worker, Outcome(True, musicxml="<x/>", seconds=1.0, peak_rss_mb=2100))
        self.assertTrue(worker.read(Path("p1.png"), 1, timeout=5).ok)
        self.assertIsNotNone(worker._proc, "under the threshold the child stays")
        proc = self._running(worker, Outcome(True, musicxml="<x/>", seconds=1.0, peak_rss_mb=2400))
        self.assertTrue(worker.read(Path("p2.png"), 2, timeout=5).ok)
        self.assertIsNone(worker._proc, "over it, the child is stopped so the next page starts afresh")
        self.assertEqual(worker.restarts, 1)
        self.assertTrue(proc.joined_with)

    def test_child_restarts_after_its_page_allowance(self) -> None:
        worker = Worker(max_side=4032, max_pages_per_process=2)
        self._running(worker, Outcome(True, musicxml="<x/>", seconds=1.0, peak_rss_mb=500))
        worker._pages_read = 0
        worker.read(Path("p1.png"), 1, timeout=5)
        self.assertIsNotNone(worker._proc)
        worker.read(Path("p2.png"), 2, timeout=5)
        self.assertIsNone(worker._proc)
        self.assertEqual(worker.restarts, 1)

    def test_prepare_doesnt_count_as_a_page(self) -> None:
        worker = Worker(max_side=4032, max_pages_per_process=1)
        self._running(worker, Outcome(True, seconds=0.1, peak_rss_mb=100))
        worker.prepare(Path("u"), Path("p.png"), 1, timeout=5)
        self.assertIsNotNone(worker._proc)


if __name__ == "__main__":
    unittest.main()
