# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Fiddling sheet-reading service.
#
# This service is licensed under the GNU Affero General Public License, version 3 or
# later, because it runs homr (https://github.com/liebharc/homr), which is AGPL-3.0 in
# both its code and its model weights. Anyone who uses the service over a network is
# entitled to its source; GET /source says where to find it. Nothing in this folder may
# be copied into the Fiddling app, which talks to the service only over HTTP.
"""A job-based HTTP API that turns photos of printed sheet music into MusicXML.

The same app runs locally under uvicorn (python -m app) and on AWS Lambda behind a
function URL (app/handlers.py). Only the backend differs: see jobs.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.jobs import (
    ACTIVE,
    SCORE,
    TYPES,
    BlobStore,
    Charge,
    Job,
    JobStore,
    Launcher,
    day_key,
    lane_pages,
    month_key,
    plan,
    upload_name,
)

log = logging.getLogger("omr")

# Old enough that no upload for a job still being created can be this recent.
ORPHAN_AGE = 120


class ApiError(HTTPException):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(status_code=status, detail={"code": code, "message": message})


@dataclass
class Backend:
    store: JobStore
    blobs: BlobStore
    launcher: Launcher


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _daily_limit() -> ApiError:
    return ApiError(503, "daily_limit", "The sheet reader has read all it can for today. Try again tomorrow.")


def _monthly_limit() -> ApiError:
    return ApiError(
        503, "monthly_limit", "The sheet reader has read all it can for this month. Try again next month."
    )


def _not_found() -> ApiError:
    return ApiError(404, "job_not_found", "There's no such job. It may have expired.")


class Service:
    """The rules, apart from HTTP: what a job may do and when it's swept away."""

    def __init__(self, backend: Backend, s: Settings) -> None:
        self.store, self.blobs, self.launcher, self.s = backend.store, backend.blobs, backend.launcher, s

    def remove(self, job: Job, why: str) -> None:
        self.store.delete(job.id)
        self.blobs.delete_job(job.id)
        log.info("job %s %s", job.short_id, why)

    def review(self, job: Job, now: float) -> Job | None:
        """Applies the clock to a job: expiry, abandoned uploads, and the deadline."""
        if job.expires_at is not None and job.expires_at <= now:
            self.remove(job, "expired")
            return None
        if job.status == "uploading" and job.created_at + self.s.uploading_ttl <= now:
            self.remove(job, "removed, its pages never all arrived")
            return None
        if job.status in ACTIVE and job.deadline is not None and job.deadline <= now:
            error = {"code": "timeout", "message": "Recognition took too long."}
            if self.store.fail(job.id, error, now, self.s.job_ttl):
                self.blobs.delete_job(job.id)
                log.info("job %s failed: timeout (passed its deadline)", job.short_id)
            return self.store.get(job.id)
        return job

    def find(self, job_id: str) -> Job:
        job = self.store.get(job_id)
        if job is not None:
            job = self.review(job, time.time())
        if job is None:
            raise _not_found()
        return job

    def sweep(self, now: float, look_for_orphans: bool = True) -> dict:
        """Removes what has expired and fails what has passed its deadline."""
        seen, removed, timed_out = set(), 0, 0
        for job in self.store.all():
            was = job.status
            kept = self.review(job, now)
            if kept is None:
                removed += 1
                continue
            seen.add(job.id)
            if was in ACTIVE and kept.status == "failed":
                timed_out += 1
        orphans = 0
        if look_for_orphans or seen:
            for job_id in self.blobs.job_ids(now - ORPHAN_AGE) - seen:
                if self.store.get(job_id) is None:
                    self.blobs.delete_job(job_id)
                    orphans += 1
        if removed or timed_out or orphans:
            log.info("sweep: %d removed, %d timed out, %d orphans", removed, timed_out, orphans)
        return {"jobs": len(seen), "removed": removed, "timed_out": timed_out, "orphans": orphans}

    def check_waiting(self) -> None:
        if self.s.max_waiting and sum(1 for j in self.store.all() if j.status == "queued") >= self.s.max_waiting:
            raise ApiError(503, "queue_full", "Too many scans are waiting. Try again in a minute.")

    def job_json(self, job: Job) -> dict:
        position = None
        if job.status == "queued" and self.launcher.name == "local":
            waiting = sorted((j for j in self.store.all() if j.status == "queued"), key=lambda j: j.created_at)
            position = next((i for i, j in enumerate(waiting, start=1) if j.id == job.id), None)
        seconds = None
        if job.status == "done":
            seconds = [round(job.page_seconds.get(n, 0.0), 2) for n in range(1, job.pages + 1)]
        return {
            "id": job.id,
            "status": job.status,
            "pages": job.pages,
            "queue_position": position,
            "created_at": _iso(job.created_at),
            "started_at": _iso(job.started_at),
            "finished_at": _iso(job.finished_at),
            "expires_at": _iso(job.expires_at),
            "page_seconds": seconds,
            "error": job.error,
            "musicxml_url": f"/v1/jobs/{job.id}/musicxml" if job.status == "done" else None,
            "engine": {"name": self.launcher.engine_name, "version": self.launcher.engine_version},
        }


class BodyLimit:
    """Rejects request bodies over the limit, whether or not they declare a length."""

    def __init__(self, app: ASGIApp, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            await self._too_large()(scope, receive, send)
            return
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.limit:
                    raise self._error()
            return message

        await self.app(scope, counted, send)

    def _error(self) -> ApiError:
        return ApiError(
            413, "request_too_large", f"The request is larger than {self.limit // (1024 * 1024)} MB."
        )

    def _too_large(self) -> JSONResponse:
        return JSONResponse({"error": self._error().detail}, status_code=413)


def _parse_pages(body: object) -> list[dict]:
    bad = ApiError(400, "bad_upload", 'Send JSON like {"pages": [{"bytes": 1234, "type": "image/jpeg"}]}.')
    if not isinstance(body, dict) or not isinstance(body.get("pages"), list):
        raise bad
    pages = body["pages"]
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("type"), str):
            raise bad
        size = page.get("bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise bad
    return pages


def build_app(backend: Backend, s: Settings, lifespan=None) -> FastAPI:
    service = Service(backend, s)
    store, blobs, launcher = backend.store, backend.blobs, backend.launcher
    app = FastAPI(
        title="Fiddling sheet reader",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # Uploads go straight to storage on AWS, so the largest body here is one page sent to
    # the local server's own upload address.
    app.add_middleware(BodyLimit, limit=s.max_page_bytes + 64 * 1024)
    app.state.service = service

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

    def authorise(request: Request) -> None:
        if s.token:
            header = request.headers.get("authorization", "")
            scheme, _, given = header.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip(), s.token):
                raise ApiError(401, "unauthorised", "A valid bearer token is required.")

    def retry_after(job: Job, response: Response) -> None:
        if job.status in ("uploading", "queued", "running"):
            response.headers["Retry-After"] = str(s.retry_after)

    @app.get("/health")
    async def health() -> dict:
        jobs = store.all() if launcher.name == "local" else []
        return {
            "status": "ok" if launcher.ready else "starting",
            "engine": {"name": launcher.engine_name, "version": launcher.engine_version},
            "waiting_jobs": sum(1 for j in jobs if j.status == "queued"),
            "running": any(j.status == "running" for j in jobs),
            "limits": {
                "max_pages": s.max_pages,
                "max_page_bytes": s.max_page_bytes,
                "max_pixels": s.max_pixels,
            },
        }

    @app.get("/source")
    async def source() -> dict:
        return {
            "licence": "AGPL-3.0-or-later",
            "reason": "The service runs homr, which is licensed under the AGPL.",
            "source": s.source_url or None,
        }

    @app.post("/v1/jobs", status_code=201)
    async def create_job(request: Request, response: Response) -> dict:
        authorise(request)
        try:
            body = await request.json()
        except Exception:
            body = None
        try:
            pages = _parse_pages(body)
            if not pages:
                raise ApiError(400, "no_pages", "Send at least one page.")
            if len(pages) > s.max_pages:
                raise ApiError(413, "too_many_pages", f"A job takes at most {s.max_pages} pages, not {len(pages)}.")
            for number, page in enumerate(pages, start=1):
                if page["type"] not in TYPES:
                    raise ApiError(
                        415, "unsupported_image",
                        f"Page {number} is {page['type'][:40]}, and only JPEG and PNG are accepted.",
                    )
                if page["bytes"] > s.max_page_bytes:
                    raise ApiError(
                        413, "page_too_large",
                        f"Page {number} is larger than {s.max_page_bytes // (1024 * 1024)} MB.",
                    )
            service.check_waiting()
            # Say so now if the ceilings would refuse the start, before any page is sent.
            # Nothing is charged until the start.
            now = time.time()
            today, this_month = store.usage(day_key(now), month_key(now))
            if s.max_pages_per_day and today + len(pages) > s.max_pages_per_day:
                raise _daily_limit()
            _, reservations, _ = plan(len(pages), s)
            if s.max_gb_seconds_per_month and this_month + sum(reservations) > s.max_gb_seconds_per_month:
                raise _monthly_limit()
        except ApiError as e:
            log.info("rejected a job: %s", e.detail["code"])
            raise
        job = Job(
            id=secrets.token_urlsafe(16),
            page_bytes=[p["bytes"] for p in pages],
            page_types=[p["type"] for p in pages],
            created_at=now,
            upload_expires_at=now + s.upload_seconds,
            upload_key=secrets.token_urlsafe(24) if hasattr(blobs, "write") else None,
        )
        store.create(job)
        log.info("job %s created with %d page(s)", job.short_id, job.pages)
        base = str(request.base_url)
        answer = service.job_json(job)
        answer["uploads"] = [blobs.upload_target(job, n, base) for n in range(1, job.pages + 1)]
        answer["upload_expires_at"] = _iso(job.upload_expires_at)
        response.headers["Location"] = f"/v1/jobs/{job.id}"
        retry_after(job, response)
        return answer

    if hasattr(blobs, "write"):

        @app.put("/v1/uploads/{job_id}/{page}")
        async def upload_page(job_id: str, page: int, request: Request) -> Response:
            # The per-job key in the query stands in for the bearer token, as a presigned
            # URL does on AWS.
            job = store.get(job_id)
            given = request.query_params.get("key", "")
            if job is None or not job.upload_key or not hmac.compare_digest(given, job.upload_key):
                raise ApiError(403, "upload_refused", "This upload address isn't valid.")
            if job.status != "uploading" or time.time() > job.upload_expires_at:
                raise ApiError(403, "upload_refused", "This upload address has expired.")
            if not 1 <= page <= job.pages:
                raise ApiError(404, "not_found", "There's nothing here.")
            if request.headers.get("content-type", "") != job.page_types[page - 1]:
                raise ApiError(400, "bad_upload", f"Page {page} must be sent as {job.page_types[page - 1]}.")
            data = await request.body()
            if len(data) != job.page_bytes[page - 1]:
                raise ApiError(
                    400, "bad_upload",
                    f"Page {page} is {len(data)} bytes, not the {job.page_bytes[page - 1]} declared.",
                )
            blobs.write(job_id, upload_name(page), data)  # type: ignore[attr-defined]
            return Response(status_code=200)

    @app.post("/v1/jobs/{job_id}/start", status_code=202)
    async def start_job(job_id: str, request: Request, response: Response) -> dict:
        authorise(request)
        job = service.find(job_id)
        if job.status != "uploading":
            retry_after(job, response)
            return service.job_json(job)
        try:
            for number in range(1, job.pages + 1):
                size = blobs.size(job_id, upload_name(number))
                if size is None:
                    raise ApiError(409, "bad_upload", f"Page {number} hasn't arrived.")
                if size != job.page_bytes[number - 1]:
                    raise ApiError(
                        409, "bad_upload",
                        f"Page {number} is {size} bytes, not the {job.page_bytes[number - 1]} declared.",
                    )
            service.check_waiting()
            now = time.time()
            lanes, reservations, longest = plan(job.pages, s)
            deadline = None
            if launcher.name != "local":
                deadline = now + s.queue_room + longest + 30
            charge = Charge(
                day_key(now), job.pages, s.max_pages_per_day,
                month_key(now), round(sum(reservations), 3), s.max_gb_seconds_per_month,
            )
            if charge.day_limit and charge.pages > charge.day_limit:
                raise _daily_limit()
            if charge.month_limit and charge.gb_seconds > charge.month_limit:
                raise _monthly_limit()
            result = store.start(job_id, lanes, deadline, charge)
            if result == "daily_limit":
                raise _daily_limit()
            if result == "monthly_limit":
                raise _monthly_limit()
        except ApiError as e:
            log.info("job %s not started: %s", job.short_id, e.detail["code"])
            raise
        if result == "started":
            log.info("job %s started: %d page(s) in %d lane(s)", job.short_id, job.pages, lanes)
            for lane in range(lanes):
                try:
                    size = len(lane_pages(job.pages, lanes, lane))
                    launcher.launch(job_id, lane, size, charge.month, reservations[lane])
                except Exception as e:
                    log.info("job %s: lane %d couldn't be launched: %s", job.short_id, lane + 1, type(e).__name__)
                    error = {"code": "engine_error", "message": "Recognition failed unexpectedly."}
                    store.fail(job_id, error, time.time(), s.job_ttl)
                    blobs.delete_job(job_id)
                    break
        job = service.find(job_id)
        retry_after(job, response)
        return service.job_json(job)

    @app.get("/v1/jobs/{job_id}")
    async def get_job(job_id: str, request: Request, response: Response) -> dict:
        authorise(request)
        job = service.find(job_id)
        retry_after(job, response)
        return service.job_json(job)

    @app.get("/v1/jobs/{job_id}/musicxml")
    async def get_musicxml(job_id: str, request: Request) -> Response:
        authorise(request)
        job = service.find(job_id)
        if job.status == "failed":
            raise ApiError(409, "job_failed", "This job failed, so there's no score.")
        musicxml = blobs.get_text(job_id, SCORE) if job.status == "done" else None
        if musicxml is None:
            raise ApiError(409, "not_ready", "The score isn't ready yet.")
        return Response(musicxml, media_type="application/vnd.recordare.musicxml+xml")

    @app.delete("/v1/jobs/{job_id}", status_code=204)
    async def delete_job(job_id: str, request: Request) -> Response:
        authorise(request)
        job = service.find(job_id)
        # A lane still reading stops at its next page and throws away what it read.
        service.remove(job, "deleted")
        return Response(status_code=204)

    return app


def _local_app(s: Settings) -> FastAPI:
    from app.local import DiskBlobs, LocalLauncher, MemoryJobs
    from app.worker import Worker

    store = MemoryJobs()
    blobs = DiskBlobs(s.work_dir / "jobs")
    reader = Worker(
        max_side=s.max_side, max_pages_per_process=s.pages_per_process,
        max_pixels=s.max_pixels, max_child_mb=s.child_max_mb,
    )
    launcher = LocalLauncher(store, blobs, reader, s)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        shutil.rmtree(s.work_dir, ignore_errors=True)
        s.work_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not s.token:
            log.warning("OMR_TOKEN is unset, so anyone who can reach the service can use it")

        async def sweep_forever() -> None:
            while True:
                await asyncio.sleep(s.sweep_seconds)
                try:
                    app.state.service.sweep(time.time())
                except Exception:
                    log.exception("the sweep failed")

        tasks = [asyncio.create_task(launcher.run_forever()), asyncio.create_task(sweep_forever())]
        yield
        for task in tasks:
            task.cancel()
        await asyncio.to_thread(reader.stop)
        shutil.rmtree(s.work_dir, ignore_errors=True)

    return build_app(Backend(store, blobs, launcher), s, lifespan)


def make_app(s: Settings | None = None) -> FastAPI:
    s = s or Settings.from_env()
    if s.backend == "aws":
        from app.aws import aws_backend

        return build_app(aws_backend(s), s)
    return _local_app(s)
