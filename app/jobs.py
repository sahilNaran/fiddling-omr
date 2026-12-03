# SPDX-License-Identifier: AGPL-3.0-or-later
"""The job record, the three interfaces the service works through, and the lane sums.

A job's state lives in a JobStore, its page images and scores in a BlobStore, and a
Launcher starts the work. Each has two implementations: local.py (memory, disk, and a
queue in this process) and aws.py (DynamoDB, S3, and Lambda). Everything else is shared.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

ACTIVE = ("queued", "running")
UNFINISHED = ("uploading", "queued", "running")
TYPES = {"image/jpeg", "image/png"}


@dataclass
class Job:
    id: str
    page_bytes: list[int]
    page_types: list[str]
    created_at: float
    upload_expires_at: float
    status: str = "uploading"
    # Locally, the key that lets a client upload pages without the bearer token.
    upload_key: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    expires_at: float | None = None
    deadline: float | None = None
    lanes: int = 0
    lane_owner: dict[int, str] = field(default_factory=dict)
    lanes_done: set[int] = field(default_factory=set)
    finisher: str | None = None
    page_seconds: dict[int, float] = field(default_factory=dict)
    error: dict | None = None

    @property
    def pages(self) -> int:
        return len(self.page_bytes)

    @property
    def short_id(self) -> str:
        return self.id[:8]


@dataclass
class Charge:
    """What a start counts against the ceilings."""

    day: str
    pages: int
    day_limit: int  # 0 means no ceiling
    month: str
    gb_seconds: float
    month_limit: float  # 0 means no ceiling


class JobStore(Protocol):
    """Job state and the two spending counters. Every change is atomic."""

    def create(self, job: Job) -> None: ...

    def get(self, job_id: str) -> Job | None: ...

    def all(self) -> list[Job]: ...

    def delete(self, job_id: str) -> None: ...

    def start(self, job_id: str, lanes: int, deadline: float | None, charge: Charge) -> str:
        """uploading to queued, charging both counters, all or nothing.

        Returns "started", "not_uploading" (it's started already, or gone), "daily_limit",
        or "monthly_limit".
        """

    def claim_lane(self, job_id: str, lane: int, token: str, now: float) -> Job | None:
        """Marks the lane taken by this invocation and the job running. None if the job
        is gone, finished, or another invocation took the lane."""

    def record_page(self, job_id: str, page: int, seconds: float) -> bool:
        """False if the job has stopped running."""

    def finish_lane(self, job_id: str, lane: int) -> int | None:
        """Marks the lane done. Returns how many lanes are done, or None if the job has
        stopped running."""

    def claim_finish(self, job_id: str, token: str) -> bool:
        """True for exactly one caller: the one that joins the pages."""

    def complete(self, job_id: str, token: str, now: float, ttl: float) -> bool: ...

    def fail(self, job_id: str, error: dict, now: float, ttl: float) -> bool:
        """Fails an unfinished job. False if it had finished already or is gone."""

    def usage(self, day: str, month: str) -> tuple[int, float]:
        """Pages charged today and GB-seconds charged this month."""

    def settle(self, month: str, delta: float) -> None:
        """Adds delta (usually negative) to the month's GB-seconds."""


class BlobStore(Protocol):
    """Each job's uploads, pages read, and score, named within the job."""

    def upload_target(self, job: Job, page: int, base_url: str) -> dict: ...

    def size(self, job_id: str, name: str) -> int | None: ...

    def fetch(self, job_id: str, name: str, path) -> bool: ...

    def put_text(self, job_id: str, name: str, text: str) -> None: ...

    def get_text(self, job_id: str, name: str) -> str | None: ...

    def delete(self, job_id: str, names: list[str]) -> None: ...

    def delete_job(self, job_id: str) -> None: ...

    def job_ids(self, older_than: float) -> set[str]:
        """Jobs holding anything last written before older_than."""


class Launcher(Protocol):
    name: str
    engine_name: str
    engine_version: str

    @property
    def ready(self) -> bool: ...

    def launch(self, job_id: str, lane: int, lane_size: int, month: str, reserved: float) -> None:
        """Starts one lane. reserved is the GB-seconds charged for it, to settle at its end."""


def upload_name(page: int) -> str:
    return f"upload-{page:02d}"


def page_name(page: int) -> str:
    return f"page-{page:02d}.musicxml"


SCORE = "score.musicxml"


def day_key(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


def month_key(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m")


def lane_count(pages: int, workers_per_job: int) -> int:
    return max(1, min(pages, workers_per_job))


def lane_pages(pages: int, lanes: int, lane: int) -> list[int]:
    """The pages a lane reads, in order. Pages are dealt round the lanes like cards."""
    return list(range(lane + 1, pages + 1, lanes))


def lane_budget(pages: int, page_timeout: float, overhead: float, worker_timeout: float) -> float:
    """The longest a lane can run, in seconds. The lane stops itself at this point."""
    return min(worker_timeout, pages * page_timeout + overhead)


# Lambda bills a cold start's init phase too, which it caps at 10 seconds.
INIT_ALLOWANCE = 10.0


def lane_reservation(pages: int, s) -> float:
    """The most GB-seconds a lane can be billed: its budget plus a cold start, at its memory."""
    seconds = lane_budget(pages, s.page_timeout, s.lane_overhead, s.worker_timeout) + INIT_ALLOWANCE
    return math.ceil(seconds * s.worker_gb * 1000) / 1000


def plan(pages: int, s) -> tuple[int, list[float], float]:
    """Lanes, each lane's reservation, and the longest lane's budget."""
    lanes = lane_count(pages, s.workers_per_job)
    sizes = [len(lane_pages(pages, lanes, n)) for n in range(lanes)]
    reservations = [lane_reservation(n, s) for n in sizes]
    longest = max(lane_budget(n, s.page_timeout, s.lane_overhead, s.worker_timeout) for n in sizes)
    return lanes, reservations, longest
