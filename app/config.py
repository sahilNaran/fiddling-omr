# SPDX-License-Identifier: AGPL-3.0-or-later
"""Settings, read once from the environment. README.md lists them all."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "")
    return int(value) if value.strip() else default


def _float(name: str, default: float) -> float:
    value = os.environ.get(name, "")
    return float(value) if value.strip() else default


@dataclass
class Settings:
    backend: str = "local"
    token: str = ""
    max_pages: int = 10
    max_page_bytes: int = 20 * 1024 * 1024
    max_pixels: int = 60_000_000
    max_side: int = 4032
    job_ttl: int = 600
    max_waiting: int = 20
    max_pages_per_day: int = 0
    max_gb_seconds_per_month: float = 0
    page_timeout: int = 300
    pages_per_process: int = 50
    child_max_mb: float = 0
    workers_per_job: int = 4
    # The worker's memory and time limits. On AWS they're the worker function's own; locally
    # they only feed the compute count, so the two count alike.
    worker_memory_mb: int = 3008
    worker_timeout: int = 900
    # Time a lane may need beyond its pages: loading the models, fetching, and joining.
    lane_overhead: int = 60
    # Room for a lane's invocation to wait in Lambda's queue before it starts.
    queue_room: int = 300
    upload_seconds: int = 600
    uploading_ttl: int = 900
    retry_after: int = 2
    sweep_seconds: int = 15
    work_dir: Path = field(default_factory=lambda: Path("/tmp/omr"))
    source_url: str = ""
    # AWS only.
    table: str = ""
    bucket: str = ""
    worker_function: str = ""
    region: str = ""

    @property
    def worker_gb(self) -> float:
        return self.worker_memory_mb / 1024

    @classmethod
    def from_env(cls) -> Settings:
        backend = os.environ.get("OMR_BACKEND", "local")
        aws = backend == "aws"
        return cls(
            backend=backend,
            token=os.environ.get("OMR_TOKEN", ""),
            max_pages=_int("OMR_MAX_PAGES", 10),
            max_page_bytes=_int("OMR_MAX_PAGE_MB", 20) * 1024 * 1024,
            max_pixels=_int("OMR_MAX_PIXELS", 60_000_000),
            max_side=_int("OMR_MAX_SIDE", 4032),
            job_ttl=_int("OMR_JOB_TTL_SECONDS", 600),
            max_waiting=_int("OMR_MAX_WAITING_JOBS", 0 if aws else 20),
            max_pages_per_day=_int("OMR_MAX_PAGES_PER_DAY", 0),
            max_gb_seconds_per_month=_float("OMR_MAX_GB_SECONDS_PER_MONTH", 0),
            page_timeout=_int("OMR_PAGE_TIMEOUT_SECONDS", 300),
            pages_per_process=_int("OMR_JOBS_PER_PROCESS", 6 if aws else 50),
            child_max_mb=_float("OMR_CHILD_MAX_MB", 2000 if aws else 0),
            workers_per_job=max(1, _int("OMR_WORKERS_PER_JOB", 4)),
            worker_memory_mb=_int("OMR_WORKER_MEMORY_MB", 3008),
            worker_timeout=_int("OMR_WORKER_TIMEOUT_SECONDS", 900),
            lane_overhead=_int("OMR_LANE_OVERHEAD_SECONDS", 60),
            queue_room=_int("OMR_QUEUE_ROOM_SECONDS", 300),
            retry_after=_int("OMR_RETRY_AFTER", 3 if aws else 2),
            sweep_seconds=_int("OMR_SWEEP_SECONDS", 15),
            work_dir=Path(os.environ.get("OMR_WORK_DIR", "/tmp/omr")),
            source_url=os.environ.get("OMR_SOURCE_URL", ""),
            table=os.environ.get("OMR_TABLE", ""),
            bucket=os.environ.get("OMR_BUCKET", ""),
            worker_function=os.environ.get("OMR_WORKER_FUNCTION", ""),
            region=os.environ.get("AWS_REGION", ""),
        )
