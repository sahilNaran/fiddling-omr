# SPDX-License-Identifier: AGPL-3.0-or-later
"""The local backend: jobs in memory, files on disk, and one queue in this process.

For development and tools/check_e2e.py. Jobs live in this one process, so there must be
only one, and a restart loses them.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import secrets
import shutil
import threading
import time
from pathlib import Path

from app.config import Settings
from app.jobs import UNFINISHED, Charge, Job, lane_budget
from app.lanes import Reader, run_lane

log = logging.getLogger("omr")


class MemoryJobs:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._days: dict[str, int] = {}
        self._months: dict[str, float] = {}
        self._lock = threading.Lock()

    def create(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.id] = copy.deepcopy(job)

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def all(self) -> list[Job]:
        with self._lock:
            return [copy.deepcopy(j) for j in self._jobs.values()]

    def delete(self, job_id: str) -> None:
        with self._lock:
            self._jobs.pop(job_id, None)

    def start(self, job_id: str, lanes: int, deadline: float | None, charge: Charge) -> str:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "uploading":
                return "not_uploading"
            pages = self._days.get(charge.day, 0)
            if charge.day_limit and pages + charge.pages > charge.day_limit:
                return "daily_limit"
            used = self._months.get(charge.month, 0.0)
            if charge.month_limit and used + charge.gb_seconds > charge.month_limit:
                return "monthly_limit"
            self._days[charge.day] = pages + charge.pages
            self._months[charge.month] = used + charge.gb_seconds
            job.status, job.lanes, job.deadline = "queued", lanes, deadline
            return "started"

    def claim_lane(self, job_id: str, lane: int, token: str, now: float) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in ("queued", "running"):
                return None
            if job.lane_owner.get(lane, token) != token:
                return None
            job.lane_owner[lane] = token
            job.status = "running"
            if job.started_at is None:
                job.started_at = now
            return copy.deepcopy(job)

    def record_page(self, job_id: str, page: int, seconds: float) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return False
            job.page_seconds[page] = seconds
            return True

    def finish_lane(self, job_id: str, lane: int) -> int | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return None
            job.lanes_done.add(lane)
            return len(job.lanes_done)

    def claim_finish(self, job_id: str, token: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running" or job.finisher not in (None, token):
                return False
            job.finisher = token
            return True

    def complete(self, job_id: str, token: str, now: float, ttl: float) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running" or job.finisher != token:
                return False
            job.status, job.finished_at, job.expires_at = "done", now, now + ttl
            return True

    def fail(self, job_id: str, error: dict, now: float, ttl: float) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in UNFINISHED:
                return False
            job.status, job.error = "failed", error
            job.finished_at, job.expires_at = now, now + ttl
            return True

    def usage(self, day: str, month: str) -> tuple[int, float]:
        with self._lock:
            return self._days.get(day, 0), self._months.get(month, 0.0)

    def settle(self, month: str, delta: float) -> None:
        with self._lock:
            self._months[month] = self._months.get(month, 0.0) + delta


class DiskBlobs:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _dir(self, job_id: str) -> Path:
        return self.root / job_id

    def upload_target(self, job: Job, page: int, base_url: str) -> dict:
        return {
            "page": page,
            "method": "PUT",
            "url": f"{base_url.rstrip('/')}/v1/uploads/{job.id}/{page}?key={job.upload_key}",
            "headers": {"Content-Type": job.page_types[page - 1]},
        }

    def write(self, job_id: str, name: str, data: bytes) -> None:
        folder = self._dir(job_id)
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        path = folder / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)

    def size(self, job_id: str, name: str) -> int | None:
        path = self._dir(job_id) / name
        return path.stat().st_size if path.is_file() else None

    def fetch(self, job_id: str, name: str, path: Path) -> bool:
        try:
            shutil.copyfile(self._dir(job_id) / name, path)
        except FileNotFoundError:
            return False
        return True

    def put_text(self, job_id: str, name: str, text: str) -> None:
        self.write(job_id, name, text.encode("utf-8"))

    def get_text(self, job_id: str, name: str) -> str | None:
        path = self._dir(job_id) / name
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def delete(self, job_id: str, names: list[str]) -> None:
        for name in names:
            (self._dir(job_id) / name).unlink(missing_ok=True)

    def delete_job(self, job_id: str) -> None:
        shutil.rmtree(self._dir(job_id), ignore_errors=True)

    def job_ids(self, older_than: float) -> set[str]:
        if not self.root.is_dir():
            return set()
        return {d.name for d in self.root.iterdir() if d.is_dir() and d.stat().st_mtime < older_than}


class LocalLauncher:
    """Runs lanes one at a time, in the order they were launched, in one child process."""

    name = "local"

    def __init__(self, store: MemoryJobs, blobs: DiskBlobs, reader: Reader, s: Settings) -> None:
        self.store, self.blobs, self.reader, self.s = store, blobs, reader, s
        self.queue: asyncio.Queue[tuple[str, int, int, str, float]] = asyncio.Queue()
        self.engine_name = "homr"
        from app.engine import engine_version

        self.engine_version = engine_version()
        self._loaded = False

    @property
    def ready(self) -> bool:
        return self._loaded

    def launch(self, job_id: str, lane: int, lane_size: int, month: str, reserved: float) -> None:
        self.queue.put_nowait((job_id, lane, lane_size, month, reserved))

    def load(self) -> None:
        start = getattr(self.reader, "start", None)
        if start is not None:
            start()
            self.engine_name = getattr(self.reader, "engine_name", self.engine_name)
            self.engine_version = getattr(self.reader, "engine_version", self.engine_version)
        self._loaded = True

    def run_one(self, item: tuple[str, int, int, str, float]) -> str:
        job_id, lane, lane_size, month, reserved = item
        started = time.monotonic()
        s = self.s
        budget = lane_budget(lane_size, s.page_timeout, s.lane_overhead, s.worker_timeout)
        result = "error"
        try:
            result = run_lane(
                self.store, self.blobs, self.reader, s, job_id, lane,
                secrets.token_hex(8), budget, s.work_dir / "lanes",
            )
            return result
        finally:
            used = (time.monotonic() - started) * s.worker_gb
            self.store.settle(month, used - (0.0 if result == "skipped" else reserved))

    def drain(self) -> list[str]:
        """Runs every lane waiting, here and now. For tests."""
        results = []
        while not self.queue.empty():
            results.append(self.run_one(self.queue.get_nowait()))
        return results

    async def run_forever(self) -> None:
        try:
            await asyncio.to_thread(self.load)
            log.info("recognition engine ready: %s %s", self.engine_name, self.engine_version)
        except Exception:
            log.exception("the recognition engine failed to start")
        while True:
            item = await self.queue.get()
            try:
                await asyncio.to_thread(self.run_one, item)
            except Exception:
                log.exception("job %s: the lane failed", item[0][:8])
