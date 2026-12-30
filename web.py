"""Backend-only HTTP interface. Never expose the service key to a browser."""

import contextlib
import hmac
import os
from pathlib import Path
import re
import threading
import time
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.concurrency import run_in_threadpool

import jobs
import storage
from server import mcp

ROOT = Path(os.environ["PDF_ROOT"]).resolve()
KEY = os.environ["PDF_SERVICE_KEY"]
if len(KEY) < 32 or not KEY.isascii() or not KEY.isprintable():
    raise RuntimeError(
        "Provide a random ASCII PDF_SERVICE_KEY of at least 32 characters"
    )
TENANT = re.compile(r"[a-z0-9_-]{1,80}")
DOC = re.compile(r"[a-f0-9]{32}\.pdf")
mcp.settings.transport_security = None  # Host and Origin enforced by outer ASGI gate.
mcp_app = mcp.streamable_http_app()


def worker(stop, maintenance):
    """Resume per-user SQLite queues on startup. Take one page per user per round."""
    sweep_at = 0
    while not stop.is_set():
        busy = False
        cleanup = maintenance and time.monotonic() >= sweep_at
        for folder in ROOT.iterdir():
            if stop.is_set():
                return
            if (
                not TENANT.fullmatch(folder.name)
                or folder.is_symlink()
                or not folder.is_dir()
            ):
                continue
            token = storage.request_tenant.set(folder.name)
            try:
                if cleanup:
                    jobs.sweep()
                if (folder / ".pending").exists():
                    busy |= jobs.step()
                    # Serialize the idle check with submitters so wakeups cannot be lost.
                    with storage.db(True) as c:
                        if not c.execute(
                            "SELECT 1 FROM jobs WHERE state IN ('running','queued') LIMIT 1"
                        ).fetchone():
                            (folder / ".pending").unlink(missing_ok=True)
            except Exception as exc:
                storage.log("worker_error", error=type(exc).__name__)
            finally:
                storage.request_tenant.reset(token)
        if cleanup:
            sweep_at = time.monotonic() + 300
        stop.wait(0.02 if busy else 1)


@contextlib.asynccontextmanager
async def lifespan(app):
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    stop = threading.Event()
    count = int(os.getenv("PDF_WORKERS", "1"))
    if not 1 <= count <= 4:
        raise RuntimeError("Use 1 to 4 HTTP workers")
    workers = [
        threading.Thread(target=worker, args=(stop, i == 0), daemon=True)
        for i in range(count)
    ]
    for thread in workers:
        thread.start()
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        stop.set()


def error(code, message):
    return JSONResponse({"error": message}, status_code=code)


async def health(request):
    return JSONResponse({"status": "ok"})


def enqueue(tmp, name):
    dest = storage.filename(name)
    tmp.replace(dest)
    try:
        jid = jobs.submit(name)
        return {"filename": name, "jobId": jid}
    except Exception:
        dest.unlink(missing_ok=True)
        raise


async def upload(request):
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/pdf"
    ):
        return error(415, "Send raw PDF bytes with Content-Type application/pdf")
    name = uuid.uuid4().hex + ".pdf"
    tmp = storage.root() / (name + ".part")
    size = 0
    try:
        with tmp.open("xb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > storage.MAX_BYTES:
                    return error(413, "PDF exceeds 50 MiB")
                await run_in_threadpool(output.write, chunk)
        with tmp.open("rb") as f:
            if b"%PDF-" not in f.read(1024):
                return error(400, "Missing PDF header")
        return JSONResponse(
            await run_in_threadpool(enqueue, tmp, name), status_code=202
        )
    finally:
        tmp.unlink(missing_ok=True)


def status(request):
    try:
        return JSONResponse(jobs.status(request.path_params["job_id"]))
    except ValueError:
        return error(404, "Unknown job")


def document(request):
    name = request.path_params["name"]
    if not DOC.fullmatch(name):
        return error(404, "Unknown document")
    try:
        if request.method == "DELETE":
            jobs.delete(name)
            return JSONResponse({"deleted": True})
        start = int(request.query_params.get("start_page", "1"))
        limit = int(request.query_params.get("limit", "5"))
        if start < 1 or not 1 <= limit <= 25:
            return error(400, "Invalid range")
        with storage.snapshot(name) as (digest, _):
            pages = []
            for n in range(start, start + limit):
                entry = storage.cached(digest, n) or jobs.failed_page(name, digest, n)
                if not entry:
                    return error(
                        409,
                        "Page unavailable. Check job progress or resubmit after expiry.",
                    )
                total, body = entry
                pages.append(body)
                if n == total:
                    break
        return JSONResponse(
            dict(
                documentHash=digest,
                pageCount=total,
                pages=pages,
                nextPage=n + 1 if n < total else None,
            )
        )
    except FileNotFoundError:
        return error(404, "Unknown document")
    except ValueError:
        return error(400, "Invalid request")


router = Starlette(
    lifespan=lifespan,
    routes=[
        Route("/healthz", health),
        Route("/documents", upload, methods=["POST"]),
        Route("/jobs/{job_id}", status),
        Route("/documents/{name}", document, methods=["GET", "DELETE"]),
        Mount("/", app=mcp_app),
    ],
)


async def app(scope, receive, send):
    if scope["type"] != "http" or scope["path"] == "/healthz":
        return await router(scope, receive, send)
    request = Request(scope)
    host = request.headers.get("host", "").split(":")[0].lower()
    allowed_host = (
        os.environ.get("PDF_HOST")
        or os.environ.get("RENDER_EXTERNAL_HOSTNAME")
        or "127.0.0.1"
    )
    if host != allowed_host.lower() or "origin" in request.headers:
        return await error(403, "Backend access only")(scope, receive, send)
    auth = request.headers.get("authorization", "").encode("latin1")
    if not hmac.compare_digest(auth, ("Bearer " + KEY).encode()):
        return await error(401, "Unauthorized")(scope, receive, send)
    tenant = request.headers.get("x-tenant-id", "")
    if not TENANT.fullmatch(tenant):
        return await error(400, "Invalid tenant")(scope, receive, send)
    folder = ROOT / tenant
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink():
        return await error(403, "Invalid directory")(scope, receive, send)
    token = storage.request_tenant.set(tenant)

    async def private(message):
        if message["type"] == "http.response.start":
            message["headers"] = list(message["headers"]) + [
                (b"cache-control", b"no-store")
            ]
        await send(message)

    try:
        await router(scope, receive, private)
    finally:
        storage.request_tenant.reset(token)
