# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runs recognition in a separate process, one job at a time.

A separate process keeps the web server responsive while the CPU is busy, frees all
of homr's memory if the process is restarted, and lets a stuck or crashed job be
killed without taking the service down with it.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import resource
import sys
import traceback
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path

_ctx = mp.get_context("spawn")


@dataclass
class Outcome:
    ok: bool
    musicxml: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    page_seconds: list[float] | None = None
    peak_rss_mb: float | None = None
    # Where it failed, for the log. Exception messages are left out, since they can
    # carry text read off the page.
    where: str | None = None


def _where(e: BaseException) -> str:
    root = e.__cause__ or e
    frames = traceback.extract_tb(root.__traceback__)[-3:]
    places = ", ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames)
    return f"{type(root).__name__} at {places}"


def _child(conn: Connection, max_side: int) -> None:
    # homr prints progress, including any title it reads off the page, to stdout and
    # stderr. Silence both so nothing about the image reaches the logs.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115
    # onnxruntime 1.32 ships Microsoft usage telemetry. Keep it off, image or not.
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"

    from app.engine import RecognitionError, make_engine
    from app.prepare import prepare_page

    engine = make_engine()
    engine.warm_up()
    conn.send(("ready", engine.name, engine.version))

    while True:
        try:
            message = conn.recv()
        except EOFError:
            return
        if message is None:
            return
        uploads, workdir = message
        workdir = Path(workdir)
        try:
            prepared = []
            for i, upload in enumerate(uploads, start=1):
                target = workdir / f"page-{i:02d}.png"
                prepare_page(Path(upload), target, max_side)
                Path(upload).unlink(missing_ok=True)
                prepared.append(target)
            result = engine.recognise(prepared, workdir)
            outcome = Outcome(True, musicxml=result.musicxml, page_seconds=result.page_seconds)
        except RecognitionError as e:
            outcome = Outcome(False, error_code="unreadable", error_message=str(e), where=_where(e))
        except Exception as e:
            outcome = Outcome(
                False,
                error_code="engine_error",
                error_message="Recognition failed unexpectedly.",
                where=_where(e),
            )
        outcome.peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        conn.send(outcome)


class Worker:
    """Owns the child process. Call run() from one thread at a time."""

    def __init__(
        self, max_side: int, max_jobs_per_process: int, startup_timeout: float = 300
    ) -> None:
        self.max_side = max_side
        self.max_jobs = max_jobs_per_process
        self.startup_timeout = startup_timeout
        self.engine_name = "unknown"
        self.engine_version = "unknown"
        self._proc: mp.process.BaseProcess | None = None
        self._conn: Connection | None = None
        self._jobs_done = 0
        self.ready = False

    @staticmethod
    def _close_conn(conn: Connection | None) -> None:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def _cleanup_failed(self, *, kill: bool) -> None:
        self.ready = False
        conn, proc = self._conn, self._proc
        self._conn = self._proc = None
        self._close_conn(conn)
        if proc is not None:
            if kill and proc.is_alive():
                proc.kill()
            proc.join(5)
            if proc.is_alive():
                proc.kill()
                proc.join(5)

    def start(self) -> None:
        self.ready = False
        if self._proc is not None or self._conn is not None:
            self.stop()
        parent, child = _ctx.Pipe()
        proc = _ctx.Process(target=_child, args=(child, self.max_side), daemon=True)
        proc.start()
        child.close()
        # The first message says the engine has loaded.
        try:
            if not parent.poll(self.startup_timeout):
                raise RuntimeError(
                    f"The recognition process didn't start within {int(self.startup_timeout)} seconds."
                )
            _, self.engine_name, self.engine_version = parent.recv()
        except BaseException:
            if proc.is_alive():
                proc.kill()
            proc.join(5)
            self._close_conn(parent)
            self.ready = False
            raise
        self._proc, self._conn, self._jobs_done = proc, parent, 0
        self.ready = True

    def stop(self) -> None:
        self.ready = False
        conn, proc = self._conn, self._proc
        self._proc = self._conn = None
        if conn is not None:
            try:
                conn.send(None)
            except (BrokenPipeError, OSError):
                pass
            self._close_conn(conn)
        if proc is not None:
            proc.join(5)
            if proc.is_alive():
                proc.kill()
                proc.join(5)

    def run(self, uploads: list[Path], workdir: Path, timeout: float) -> Outcome:
        if self._proc is None or not self._proc.is_alive():
            self.start()
        assert self._conn is not None and self._proc is not None
        try:
            self._conn.send(([str(u) for u in uploads], str(workdir)))
        except (BrokenPipeError, OSError):
            self._cleanup_failed(kill=True)
            return Outcome(
                False, error_code="engine_crashed", error_message="Recognition stopped unexpectedly."
            )
        if not self._conn.poll(timeout):
            self._cleanup_failed(kill=True)
            return Outcome(False, error_code="timeout", error_message="Recognition took too long.")
        try:
            outcome: Outcome = self._conn.recv()
        except (EOFError, OSError):
            # The process died, most likely killed for running out of memory.
            self._cleanup_failed(kill=False)
            return Outcome(
                False, error_code="engine_crashed", error_message="Recognition stopped unexpectedly."
            )
        self._jobs_done += 1
        if self._jobs_done >= self.max_jobs:
            self.stop()
        return outcome
