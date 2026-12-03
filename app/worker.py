# SPDX-License-Identifier: AGPL-3.0-or-later
"""Runs recognition in a separate process.

A separate process keeps the web server responsive while the CPU is busy, frees all of
homr's memory when it's restarted, and lets a stuck or crashed page be killed without
taking the service or the Lambda invocation down with it. It also silences homr, which
prints what it reads (titles among them) to stdout and stderr.

The child does three things on request: prepare a page (check it's a JPEG or PNG of a
size that can be read, then orient, strip, and downscale it), read a prepared page to
MusicXML, and join pages read that way into one document.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import resource
import sys
import time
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
    seconds: float | None = None
    peak_rss_mb: float | None = None
    # Where it failed, for the log. Exception messages are left out, since they can
    # carry text read off the page.
    where: str | None = None

    @property
    def error(self) -> dict:
        return {"code": self.error_code, "message": self.error_message}


def _where(e: BaseException) -> str:
    root = e.__cause__ or e
    frames = traceback.extract_tb(root.__traceback__)[-3:]
    places = ", ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames)
    return f"{type(root).__name__} at {places}"


def _child(conn: Connection, max_side: int, max_pixels: int) -> None:
    # homr prints progress, including any title it reads off the page, to stdout and
    # stderr. Silence both so nothing about the image reaches the logs.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115
    # onnxruntime 1.32 ships Microsoft usage telemetry. Keep it off, image or not.
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"

    from app.engine import RecognitionError, make_engine
    from app.prepare import UploadProblem, check_upload, prepare_page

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
        kind, args = message
        started = time.monotonic()
        try:
            if kind == "prepare":
                upload, target, number = args
                check_upload(Path(upload).read_bytes(), number, max_pixels)
                prepare_page(Path(upload), Path(target), max_side)
                outcome = Outcome(True)
            elif kind == "read":
                page, number = args
                reading = engine.read_page(Path(page), number)
                outcome = Outcome(True, musicxml=reading.musicxml, seconds=reading.seconds)
            elif kind == "join":
                pages, workdir = args
                outcome = Outcome(True, musicxml=engine.join(pages, Path(workdir)))
            else:
                raise ValueError(kind)
        except UploadProblem as p:
            outcome = Outcome(False, error_code=p.code, error_message=p.message)
        except RecognitionError as e:
            outcome = Outcome(False, error_code="unreadable", error_message=str(e), where=_where(e))
        except Exception as e:
            outcome = Outcome(
                False,
                error_code="engine_error",
                error_message="Recognition failed unexpectedly.",
                where=_where(e),
            )
        if outcome.seconds is None:
            outcome.seconds = time.monotonic() - started
        outcome.peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        conn.send(outcome)


def _crashed() -> Outcome:
    return Outcome(False, error_code="engine_crashed", error_message="Recognition stopped unexpectedly.")


def _too_long() -> Outcome:
    return Outcome(False, error_code="timeout", error_message="Recognition took too long.")


class Worker:
    """Owns the child process. Call it from one thread at a time.

    The child is restarted after max_pages pages, or once its peak memory passes
    max_child_mb, so a process reused many times (a warm Lambda sandbox, say) can't
    creep up to its memory limit and be killed.
    """

    def __init__(
        self,
        max_side: int,
        max_pages_per_process: int,
        startup_timeout: float = 300,
        max_pixels: int = 60_000_000,
        max_child_mb: float = 0,
    ) -> None:
        self.max_side = max_side
        self.max_pixels = max_pixels
        self.max_pages = max_pages_per_process
        self.max_child_mb = max_child_mb
        self.startup_timeout = startup_timeout
        self.engine_name = "unknown"
        self.engine_version = "unknown"
        self._proc: mp.process.BaseProcess | None = None
        self._conn: Connection | None = None
        self._pages_read = 0
        self.restarts = 0
        self.peak_rss_mb: float | None = None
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

    def start(self, timeout: float | None = None) -> None:
        self.ready = False
        if self._proc is not None or self._conn is not None:
            self.stop()
        limit = self.startup_timeout if timeout is None else min(timeout, self.startup_timeout)
        parent, child = _ctx.Pipe()
        proc = _ctx.Process(target=_child, args=(child, self.max_side, self.max_pixels), daemon=True)
        proc.start()
        child.close()
        # The first message says the engine has loaded.
        try:
            if not parent.poll(limit):
                raise RuntimeError(f"The recognition process didn't start within {int(limit)} seconds.")
            _, self.engine_name, self.engine_version = parent.recv()
        except BaseException:
            if proc.is_alive():
                proc.kill()
            proc.join(5)
            self._close_conn(parent)
            self.ready = False
            raise
        self._proc, self._conn, self._pages_read = proc, parent, 0
        self.peak_rss_mb = None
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

    def _call(self, kind: str, args: tuple, timeout: float) -> Outcome:
        deadline = time.monotonic() + timeout
        if self._proc is None or not self._proc.is_alive():
            if timeout <= 0:
                return _too_long()
            try:
                self.start(timeout)
            except RuntimeError:
                return _too_long() if time.monotonic() >= deadline - 1 else _crashed()
        assert self._conn is not None and self._proc is not None
        try:
            self._conn.send((kind, args))
        except (BrokenPipeError, OSError):
            self._cleanup_failed(kill=True)
            return _crashed()
        if not self._conn.poll(max(0.0, deadline - time.monotonic())):
            self._cleanup_failed(kill=True)
            return _too_long()
        try:
            outcome: Outcome = self._conn.recv()
        except (EOFError, OSError):
            # The process died, most likely killed for running out of memory.
            self._cleanup_failed(kill=False)
            return _crashed()
        self.peak_rss_mb = outcome.peak_rss_mb
        return outcome

    def prepare(self, upload: Path, target: Path, number: int, timeout: float) -> Outcome:
        return self._call("prepare", (str(upload), str(target), number), timeout)

    def read(self, page: Path, number: int, timeout: float) -> Outcome:
        outcome = self._call("read", (str(page), number), timeout)
        self._pages_read += 1
        self._maybe_restart()
        return outcome

    def join(self, pages: list[str], workdir: Path, timeout: float) -> Outcome:
        return self._call("join", (pages, str(workdir)), timeout)

    def _maybe_restart(self) -> None:
        if self._proc is None:
            return
        too_many = self.max_pages and self._pages_read >= self.max_pages
        too_big = self.max_child_mb and (self.peak_rss_mb or 0) >= self.max_child_mb
        if too_many or too_big:
            self.restarts += 1
            self.stop()
