# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reads one lane of a job: its share of the pages, in order. Shared by both backends.

A job's pages are dealt across a few lanes, each run by its own worker (an invocation
on AWS, a turn of the queue locally). Whichever lane finishes last joins the pages,
stores the score, and marks the job done. A job fails as soon as any page fails, and
the other lanes stop at their next page boundary.

Privacy: each upload is deleted as soon as its page is prepared, the prepared page as
soon as it's read, and the pages read as soon as they're joined.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path
from typing import Protocol

from app.config import Settings
from app.jobs import SCORE, BlobStore, JobStore, lane_pages, page_name, upload_name
from app.worker import Outcome, _where

log = logging.getLogger("omr")


class Reader(Protocol):
    """What a lane needs from the recognition process. worker.Worker is the real one."""

    def prepare(self, upload: Path, target: Path, number: int, timeout: float) -> Outcome: ...

    def read(self, page: Path, number: int, timeout: float) -> Outcome: ...

    def join(self, pages: list[str], workdir: Path, timeout: float) -> Outcome: ...


def _timeout() -> dict:
    return {"code": "timeout", "message": "Recognition took too long."}


def run_lane(
    store: JobStore,
    blobs: BlobStore,
    reader: Reader,
    s: Settings,
    job_id: str,
    lane: int,
    token: str,
    budget: float,
    scratch: Path,
) -> str:
    """Runs the lane within budget seconds. Returns what happened, for the log and tests:
    skipped, stopped, failed, lane_done, or done."""
    started = time.monotonic()
    ends = started + budget
    short = job_id[:8]
    job = store.claim_lane(job_id, lane, token, time.time())
    if job is None:
        log.info("job %s lane %d: nothing to do", short, lane + 1)
        return "skipped"
    pages = lane_pages(job.pages, job.lanes, lane)
    work = scratch / f"{job_id}-{lane}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, mode=0o700)

    def fail(error: dict, page: int | None = None, where: str | None = None) -> str:
        store.fail(job_id, error, time.time(), s.job_ttl)
        # A failed job keeps nothing but its error.
        blobs.delete_job(job_id)
        at = f" on page {page}" if page else ""
        log.info("job %s failed%s: %s%s", short, at, error["code"], f" ({where})" if where else "")
        return "failed"

    def still_running() -> bool:
        current = store.get(job_id)
        return current is not None and current.status == "running"

    try:
        for number in pages:
            if not still_running():
                log.info("job %s lane %d: stopped, the job ended elsewhere", short, lane + 1)
                return "stopped"
            if ends - time.monotonic() <= 0:
                return fail(_timeout(), number)
            upload = work / upload_name(number)
            if not blobs.fetch(job_id, upload_name(number), upload):
                if not still_running():
                    return "stopped"
                return fail({"code": "bad_upload", "message": f"Page {number} hasn't arrived."}, number)
            if upload.stat().st_size != job.page_bytes[number - 1]:
                upload.unlink(missing_ok=True)
                return fail(
                    {"code": "bad_upload", "message": f"Page {number} isn't the size it was said to be."},
                    number,
                )
            prepared = work / f"page-{number:02d}.png"
            outcome = reader.prepare(upload, prepared, number, min(s.page_timeout, ends - time.monotonic()))
            upload.unlink(missing_ok=True)
            blobs.delete(job_id, [upload_name(number)])
            if not outcome.ok:
                prepared.unlink(missing_ok=True)
                return fail(outcome.error, number, outcome.where)
            outcome = reader.read(prepared, number, min(s.page_timeout, ends - time.monotonic()))
            prepared.unlink(missing_ok=True)
            peak = getattr(reader, "peak_rss_mb", None)
            log.info(
                "job %s page %d: %.1f s%s", short, number, outcome.seconds or 0.0,
                f", reading process peak {peak:.0f} MB" if peak else "",
            )
            if not outcome.ok:
                return fail(outcome.error, number, outcome.where)
            blobs.put_text(job_id, page_name(number), outcome.musicxml or "")
            if not store.record_page(job_id, number, outcome.seconds or 0.0):
                # Deleted or failed while this page was read: keep nothing.
                blobs.delete_job(job_id)
                return "stopped"

        done = store.finish_lane(job_id, lane)
        log.info(
            "job %s lane %d of %d: %d page(s) in %.1f s",
            short, lane + 1, job.lanes, len(pages), time.monotonic() - started,
        )
        if done is None:
            return "stopped"
        if done < job.lanes or not store.claim_finish(job_id, token):
            return "lane_done"

        texts = [blobs.get_text(job_id, page_name(n)) for n in range(1, job.pages + 1)]
        if any(t is None for t in texts):
            if not still_running():
                return "stopped"
            return fail({"code": "engine_error", "message": "Recognition failed unexpectedly."})
        remaining = ends - time.monotonic()
        if remaining <= 0:
            return fail(_timeout())
        outcome = reader.join([t or "" for t in texts], work, remaining)
        if not outcome.ok:
            return fail(outcome.error, None, outcome.where)
        blobs.put_text(job_id, SCORE, outcome.musicxml or "")
        blobs.delete(job_id, [page_name(n) for n in range(1, job.pages + 1)])
        if not store.complete(job_id, token, time.time(), s.job_ttl):
            blobs.delete_job(job_id)
            log.info("job %s finished after it was deleted, result discarded", short)
            return "stopped"
        log.info("job %s done: %d page(s)", short, job.pages)
        return "done"
    except Exception as e:
        log.info("job %s lane %d: the lane failed: %s", short, lane + 1, _where(e))
        return fail({"code": "engine_error", "message": "Recognition failed unexpectedly."})
    finally:
        shutil.rmtree(work, ignore_errors=True)
