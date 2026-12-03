# SPDX-License-Identifier: AGPL-3.0-or-later
"""Entry points for the two Lambda functions, which run the same image.

api: the HTTP API behind a function URL (through Mangum), and the scheduled sweep.
worker: one lane of one job, invoked asynchronously by the API, never retried.
"""

from __future__ import annotations

import logging
import os
import secrets
import time

from app.config import Settings
from app.jobs import INIT_ALLOWANCE, lane_budget

log = logging.getLogger("omr")

# What's left at the end of an invocation for settling, logging, and tidying up.
MARGIN = 15.0


def _logging() -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(format="%(levelname)s %(message)s")
    root.setLevel(logging.INFO)
    # Mangum logs each request's path, which holds the whole job id: the logs keep only a
    # shortened one.
    for noisy in ("botocore", "boto3", "urllib3", "s3transfer", "mangum"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _process_age() -> float:
    """Seconds since this process started: on a cold start, roughly Lambda's billed init."""
    try:
        with open("/proc/self/stat") as f:
            started = int(f.read().rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        return max(0.0, uptime - started)
    except (OSError, ValueError, IndexError):
        return INIT_ALLOWANCE


_api = None


def api(event: dict, context) -> dict:
    global _api
    if _api is None:
        _logging()
        from mangum import Mangum

        from app.main import make_app

        app = make_app(Settings.from_env())
        _api = (app, Mangum(app, lifespan="off"))
    app, adapter = _api
    if event.get("source") == "aws.events":
        now = time.time()
        # Listing the bucket for strays costs a request, so do it once an hour unless
        # there are jobs about. A worker tidies up after itself; this is the backstop.
        hourly = time.gmtime(now).tm_min < 3
        return app.state.service.sweep(now, look_for_orphans=hourly)
    return adapter(event, context)


_worker = None


def worker(event: dict, context) -> dict:
    global _worker
    started = time.monotonic()
    cold = _worker is None
    init = _process_age() if cold else 0.0
    if _worker is None:
        _logging()
        from app.aws import aws_backend
        from app.worker import Worker

        s = Settings.from_env()
        reader = Worker(
            max_side=s.max_side, max_pages_per_process=s.pages_per_process,
            max_pixels=s.max_pixels, max_child_mb=s.child_max_mb,
        )
        _worker = (s, aws_backend(s), reader)
    s, backend, reader = _worker

    from app.lanes import run_lane

    job_id, lane = str(event["job"]), int(event["lane"])
    size, month, reserved = int(event["size"]), str(event["month"]), float(event["reserved"])
    remaining = context.get_remaining_time_in_millis() / 1000 - MARGIN
    budget = min(lane_budget(size, s.page_timeout, s.lane_overhead, s.worker_timeout) - 5, remaining)
    result = "error"
    try:
        result = run_lane(
            backend.store, backend.blobs, reader, s, job_id, lane,
            secrets.token_hex(8), budget, s.work_dir / "lanes",
        )
    except Exception as e:
        log.info("job %s lane %d: %s", job_id[:8], lane + 1, type(e).__name__)
    finally:
        used = (time.monotonic() - started + init + 0.5) * s.worker_gb
        # A lane that found nothing to do (a duplicate delivery, say) didn't hold the
        # reservation, so it only adds what it used.
        held = 0.0 if result == "skipped" else reserved
        backend.store.settle(month, used - held)
        log.info(
            "job %s lane %d: %s, %s start, %.0f GB-s used of %.0f reserved, child peak %s MB, %d restarts",
            job_id[:8], lane + 1, result, "cold" if cold else "warm", used, held,
            f"{reader.peak_rss_mb:.0f}" if reader.peak_rss_mb else "n/a", reader.restarts,
        )
    return {"result": result}
