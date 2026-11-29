# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Fiddling sheet-reading service.
#
# This service is licensed under the GNU Affero General Public License, version 3 or
# later, because it runs homr (https://github.com/liebharc/homr), which is AGPL-3.0 in
# both its code and its model weights. Anyone who uses the service over a network is
# entitled to its source; GET /source says where to find it. Nothing in this folder may
# be copied into the Fiddling app, which talks to the service only over HTTP.
"""A job-based HTTP API that turns photos of printed sheet music into MusicXML."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import secrets
import shutil
import signal
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.prepare import UploadProblem, check_upload
from app.worker import Worker


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "")
    return int(value) if value.strip() else default


TOKEN = os.environ.get("OMR_TOKEN", "")
MAX_PAGES = _env_int("OMR_MAX_PAGES", 10)
MAX_PAGE_BYTES = _env_int("OMR_MAX_PAGE_MB", 20) * 1024 * 1024
MAX_PIXELS = _env_int("OMR_MAX_PIXELS", 60_000_000)
MAX_SIDE = _env_int("OMR_MAX_SIDE", 4032)
JOB_TTL = _env_int("OMR_JOB_TTL_SECONDS", 600)
MAX_WAITING = _env_int("OMR_MAX_WAITING_JOBS", 20)
MAX_PAGES_PER_DAY = _env_int("OMR_MAX_PAGES_PER_DAY", 0)
PAGE_TIMEOUT = _env_int("OMR_PAGE_TIMEOUT_SECONDS", 300)
IDLE_EXIT = _env_int("OMR_IDLE_EXIT_SECONDS", 0)
JOBS_PER_PROCESS = _env_int("OMR_JOBS_PER_PROCESS", 50)
WORK_DIR = Path(os.environ.get("OMR_WORK_DIR", "/tmp/omr"))
SOURCE_URL = os.environ.get("OMR_SOURCE_URL", "")
# Room for the multipart framing around the pages.
MAX_BODY_BYTES = MAX_PAGES * MAX_PAGE_BYTES + 256 * 1024

log = logging.getLogger("omr")


class ApiError(HTTPException):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(status_code=status, detail={"code": code, "message": message})


@dataclass
class Job:
    id: str
    pages: int
    workdir: Path
    uploads: list[Path]
    created_at: float = field(default_factory=time.time)
    status: str = "queued"
    started_at: float | None = None
    finished_at: float | None = None
    expires_at: float | None = None
    musicxml: str | None = None
    error: dict | None = None
    page_seconds: list[float] | None = None

    @property
    def short_id(self) -> str:
        return self.id[:8]


jobs: dict[str, Job] = {}
queue: asyncio.Queue[str] = asyncio.Queue()
# When each accepted job arrived and how many pages it had, for the last 24 hours. Kept in
# memory like the jobs, so it starts again whenever the service does. That is enough for its
# purpose: heavy use keeps the service running, and it is heavy use the ceiling bounds.
accepted: list[tuple[float, int]] = []
worker = Worker(max_side=MAX_SIDE, max_jobs_per_process=JOBS_PER_PROCESS)
last_request = time.monotonic()
in_flight_uploads = 0


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _job_json(job: Job) -> dict:
    position = None
    if job.status == "queued":
        waiting = sorted((j for j in jobs.values() if j.status == "queued"), key=lambda j: j.created_at)
        position = next(i for i, j in enumerate(waiting, start=1) if j.id == job.id)
    return {
        "id": job.id,
        "status": job.status,
        "pages": job.pages,
        "queue_position": position,
        "created_at": _iso(job.created_at),
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "expires_at": _iso(job.expires_at),
        "page_seconds": [round(s, 2) for s in job.page_seconds] if job.page_seconds else None,
        "error": job.error,
        "musicxml_url": f"/v1/jobs/{job.id}/musicxml" if job.status == "done" else None,
        "engine": {"name": worker.engine_name, "version": worker.engine_version},
    }


def _pages_today(now: float) -> int:
    """Pages accepted in the last 24 hours. Forgets anything older."""
    accepted[:] = [(t, n) for t, n in accepted if now - t < 24 * 3600]
    return sum(n for _, n in accepted)


def _discard_files(job: Job) -> None:
    shutil.rmtree(job.workdir, ignore_errors=True)


async def _run_jobs() -> None:
    try:
        await asyncio.to_thread(worker.start)
        log.info("recognition engine ready: %s %s", worker.engine_name, worker.engine_version)
    except Exception:
        log.exception("the recognition engine failed to start")
    while True:
        job_id = await queue.get()
        job = jobs.get(job_id)
        if job is None:
            continue
        job.status = "running"
        job.started_at = time.time()
        log.info("job %s started", job.short_id)
        try:
            outcome = await asyncio.to_thread(
                worker.run, job.uploads, job.workdir, PAGE_TIMEOUT * job.pages
            )
        except Exception:
            log.exception("job %s: the worker failed", job.short_id)
            outcome = None
        _discard_files(job)
        job.finished_at = time.time()
        job.expires_at = job.finished_at + JOB_TTL
        if jobs.get(job_id) is not job:
            log.info("job %s finished after it was deleted, result discarded", job.short_id)
            continue
        if outcome is not None and outcome.ok:
            job.status, job.musicxml, job.page_seconds = "done", outcome.musicxml, outcome.page_seconds
            log.info(
                "job %s done in %.1f s, worker peak %.0f MB",
                job.short_id,
                job.finished_at - job.started_at,
                outcome.peak_rss_mb or 0,
            )
        else:
            code = outcome.error_code if outcome else "engine_error"
            message = outcome.error_message if outcome else "Recognition failed unexpectedly."
            job.status, job.error = "failed", {"code": code, "message": message}
            where = outcome.where if outcome else None
            log.info("job %s failed: %s%s", job.short_id, code, f" ({where})" if where else "")


def _reap_once() -> bool:
    now = time.time()
    for job in list(jobs.values()):
        if job.expires_at is not None and job.expires_at <= now:
            jobs.pop(job.id, None)
            _discard_files(job)
            log.info("job %s expired", job.short_id)
    if (
        IDLE_EXIT
        and not jobs
        and in_flight_uploads == 0
        and time.monotonic() - last_request > IDLE_EXIT
    ):
        log.info("idle for %d s with no jobs, shutting down", IDLE_EXIT)
        os.kill(os.getpid(), signal.SIGTERM)
        return True
    return False


async def _reap() -> None:
    while True:
        await asyncio.sleep(15)
        if _reap_once():
            return


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not TOKEN:
        log.warning("OMR_TOKEN is unset, so anyone who can reach the service can use it")
    tasks = [asyncio.create_task(_run_jobs()), asyncio.create_task(_reap())]
    yield
    for task in tasks:
        task.cancel()
    await asyncio.to_thread(worker.stop)
    shutil.rmtree(WORK_DIR, ignore_errors=True)


class BodyLimit:
    """Rejects request bodies over the limit, whether or not they declare a length."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            await _too_large()(scope, receive, send)
            return
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > MAX_BODY_BYTES:
                    raise _too_large_error()
            return message

        await self.app(scope, counted, send)


def _too_large_error() -> ApiError:
    return ApiError(
        413,
        "request_too_large",
        f"The upload is larger than {MAX_BODY_BYTES // (1024 * 1024)} MB in total.",
    )


def _too_large() -> JSONResponse:
    e = _too_large_error()
    return JSONResponse({"error": e.detail}, status_code=413)


app = FastAPI(
    title="Fiddling sheet reader",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(BodyLimit)


@app.exception_handler(HTTPException)
async def _http_error(_: Request, e: HTTPException) -> JSONResponse:
    if isinstance(e.detail, dict):
        body = e.detail
    elif e.status_code == 404:
        body = {"code": "not_found", "message": "There's nothing here."}
    elif e.status_code == 405:
        body = {"code": "method_not_allowed", "message": "That method isn't allowed here."}
    else:
        body = {"code": "http_error", "message": str(e.detail)}
    return JSONResponse({"error": body}, status_code=e.status_code, headers=e.headers)


def _authorise(request: Request) -> None:
    global last_request
    if TOKEN:
        header = request.headers.get("authorization", "")
        scheme, _, given = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip(), TOKEN):
            raise ApiError(401, "unauthorised", "A valid bearer token is required.")
    last_request = time.monotonic()


def _find(job_id: str) -> Job:
    job = jobs.get(job_id)
    if job is None:
        raise ApiError(404, "job_not_found", "There's no such job. It may have expired.")
    return job


@app.get("/health")
async def health() -> dict:
    waiting = sum(1 for j in jobs.values() if j.status == "queued")
    running = any(j.status == "running" for j in jobs.values())
    return {
        "status": "ok" if worker.ready else "starting",
        "engine": {"name": worker.engine_name, "version": worker.engine_version},
        "waiting_jobs": waiting,
        "running": running,
        "limits": {
            "max_pages": MAX_PAGES,
            "max_page_bytes": MAX_PAGE_BYTES,
            "max_pixels": MAX_PIXELS,
        },
    }


@app.get("/source")
async def source() -> dict:
    return {
        "licence": "AGPL-3.0-or-later",
        "reason": "The service runs homr, which is licensed under the AGPL.",
        "source": SOURCE_URL or None,
    }


def _check_queue_limit() -> None:
    if sum(1 for j in jobs.values() if j.status == "queued") >= MAX_WAITING:
        raise ApiError(503, "queue_full", "Too many scans are waiting. Try again in a minute.")


def _check_daily_limit(now: float, page_count: int) -> None:
    if MAX_PAGES_PER_DAY and _pages_today(now) + page_count > MAX_PAGES_PER_DAY:
        raise ApiError(
            503, "daily_limit", "The sheet reader has read all it can for today. Try again tomorrow."
        )


@app.post("/v1/jobs", status_code=202)
async def create_job(request: Request, response: Response) -> dict:
    global in_flight_uploads, last_request
    _authorise(request)
    in_flight_uploads += 1
    job_id = secrets.token_urlsafe(16)
    workdir = WORK_DIR / job_id
    queued = False
    try:
        _check_queue_limit()
        content_type = request.headers.get("content-type", "")
        if not content_type.startswith("multipart/form-data"):
            raise ApiError(
                415, "expected_multipart", "Send the pages as multipart/form-data in fields named pages."
            )

        try:
            async with request.form(max_files=MAX_PAGES + 1, max_fields=MAX_PAGES + 5) as form:
                files = [f for f in form.getlist("pages") if isinstance(f, UploadFile)]
                if not files:
                    raise ApiError(400, "no_pages", "Attach at least one page in a field named pages.")
                if len(files) > MAX_PAGES:
                    raise ApiError(
                        413, "too_many_pages", f"A job takes at most {MAX_PAGES} pages, not {len(files)}."
                    )
                _check_daily_limit(time.time(), len(files))
                workdir.mkdir(mode=0o700)
                uploads = []
                for number, upload in enumerate(files, start=1):
                    data = await upload.read(MAX_PAGE_BYTES + 1)
                    if len(data) > MAX_PAGE_BYTES:
                        raise ApiError(
                            413,
                            "page_too_large",
                            f"Page {number} is larger than {MAX_PAGE_BYTES // (1024 * 1024)} MB.",
                        )
                    try:
                        extension = check_upload(data, number, MAX_PIXELS)
                    except UploadProblem as p:
                        status = {"unsupported_image": 415, "image_too_large": 413}.get(p.code, 422)
                        raise ApiError(status, p.code, p.message) from None
                    path = workdir / f"upload-{number:02d}.{extension}"
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        out.write(data)
                    uploads.append(path)
        except ApiError as e:
            shutil.rmtree(workdir, ignore_errors=True)
            log.info("rejected an upload: %s", e.detail["code"])
            raise
        except Exception as e:
            shutil.rmtree(workdir, ignore_errors=True)
            if "Too many files" in str(e):
                raise ApiError(413, "too_many_pages", f"A job takes at most {MAX_PAGES} pages.") from None
            log.info("rejected an upload that couldn't be parsed")
            raise ApiError(400, "bad_upload", "The upload couldn't be read as multipart/form-data.") from None

        # Re-check synchronously after all awaits so concurrent uploads cannot bypass limits.
        now = time.time()
        try:
            _check_queue_limit()
            _check_daily_limit(now, len(uploads))
        except ApiError as e:
            shutil.rmtree(workdir, ignore_errors=True)
            log.info("rejected an upload: %s", e.detail["code"])
            raise

        job = Job(id=job_id, pages=len(uploads), workdir=workdir, uploads=uploads, created_at=now)
        jobs[job_id] = job
        accepted.append((job.created_at, job.pages))
        queue.put_nowait(job_id)
        queued = True
        log.info("job %s queued with %d page(s)", job.short_id, job.pages)
        response.headers["Location"] = f"/v1/jobs/{job_id}"
        return _job_json(job)
    finally:
        if not queued:
            shutil.rmtree(workdir, ignore_errors=True)
        in_flight_uploads -= 1
        last_request = time.monotonic()


@app.get("/v1/jobs/{job_id}")
async def get_job(job_id: str, request: Request, response: Response) -> dict:
    _authorise(request)
    job = _find(job_id)
    if job.status in ("queued", "running"):
        response.headers["Retry-After"] = "2"
    return _job_json(job)


@app.get("/v1/jobs/{job_id}/musicxml")
async def get_musicxml(job_id: str, request: Request) -> Response:
    _authorise(request)
    job = _find(job_id)
    if job.status == "failed":
        raise ApiError(409, "job_failed", "This job failed, so there's no score.")
    if job.status != "done" or job.musicxml is None:
        raise ApiError(409, "not_ready", "The score isn't ready yet.")
    return Response(job.musicxml, media_type="application/vnd.recordare.musicxml+xml")


@app.delete("/v1/jobs/{job_id}", status_code=204)
async def delete_job(job_id: str, request: Request) -> Response:
    _authorise(request)
    job = _find(job_id)
    jobs.pop(job_id, None)
    # A running job's files go when the worker lets go of them.
    if job.status != "running":
        _discard_files(job)
    job.musicxml = None
    log.info("job %s deleted", job.short_id)
    return Response(status_code=204)
