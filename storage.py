"""Trusted host configuration. One local database per tenant and input root."""

import contextlib
from contextvars import ContextVar
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
import threading

request_tenant = ContextVar("request_tenant", default=None)

HERE = Path(__file__).resolve().parent
VERSION = hashlib.sha256(
    b"".join(
        (HERE / f).read_bytes()
        for f in ("parser_child.py", "extraction.py", "scan.py", "requirements.txt")
    )
    + os.getenv("PDF_MODEL_VERSION", "fast-1").encode()
).hexdigest()
MAX_BYTES = 50 * 1024**2


def log(event, **fields):
    print(
        json.dumps(dict(time=time.time(), event=event, **fields)),
        file=sys.stderr,
        flush=True,
    )


def root():
    base = Path(os.getenv("PDF_ROOT", "uploads")).resolve()
    tenant = request_tenant.get() or os.getenv("PDF_TENANT", "")
    if tenant:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", tenant):
            raise ValueError("Invalid tenant")
        base = base / tenant
    if base.is_symlink() or not base.is_dir():
        raise ValueError("Private upload directory required")
    return base


def directory():
    parent = Path(
        os.getenv("PDF_STATE_DIR", str(Path.home() / ".local/state/pdfExtractor"))
    )
    scope = hashlib.sha256(str(root()).encode()).hexdigest()
    path = parent / scope
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        path.is_symlink()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise PermissionError("State directory must be private")
    return path


@contextlib.contextmanager
def db(write=False):
    conn = sqlite3.connect(directory() / "pages.db", timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript("""
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS pages(
          digest TEXT, version TEXT, num INTEGER, forced INTEGER, total INTEGER, body TEXT,
          created REAL, PRIMARY KEY(digest,version,num,forced));
        CREATE TABLE IF NOT EXISTS uploads(name TEXT PRIMARY KEY,digest TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, name TEXT,digest TEXT,version TEXT, state TEXT,
          total INTEGER, done INTEGER DEFAULT 0, failed TEXT DEFAULT '[]',
          attempts INTEGER DEFAULT 0, lease TEXT, ready REAL DEFAULT 0,
          error TEXT, created REAL, updated REAL);
        """)
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    finally:
        conn.close()


def filename(name):
    if (
        not name.isprintable()
        or Path(name).name != name
        or not name.lower().endswith(".pdf")
    ):
        raise ValueError("Expected PDF basename")
    return root() / name


def read(name):
    path = filename(name)
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as src:
        info = os.fstat(src.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > MAX_BYTES
            or info.st_nlink != 1
        ):
            raise ValueError("Invalid upload")
        data = src.read(MAX_BYTES + 1)
        if (
            len(data) != info.st_size
            or os.fstat(src.fileno()).st_mtime_ns != info.st_mtime_ns
        ):
            raise ValueError("Upload changed")
    return hashlib.sha256(data).hexdigest(), data


@contextlib.contextmanager
def snapshot(name, expected=None):
    digest, data = read(name)
    if expected and expected != digest:
        raise ValueError("Source changed")
    # A small fixed set of file locks also bounds the number of lock files.
    with (directory() / ("lock-" + digest[:2])).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if read(name)[0] != digest:
            raise ValueError("Source changed")
        with db(True) as c:
            c.execute(
                """INSERT INTO uploads VALUES(?,?,?) ON CONFLICT(name)
                DO UPDATE SET digest=excluded.digest,created=excluded.created
                WHERE uploads.digest!=excluded.digest""",
                (name, digest, time.time()),
            )
        yield digest, data


# Apply the same concurrency ceiling to queued pages and direct MCP calls.
_parser_slots = threading.BoundedSemaphore(
    max(1, min(8, int(os.getenv("PDF_WORKERS", "2"))))
)


def execute(data, mode, num, option):
    with _parser_slots:
        return _execute(data, mode, num, option)


def _execute(data, mode, num, option):
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in ("PATH", "LANG", "PDF_TESSDATA", "PDF_MEMORY_MB", "PDF_CPU_SECONDS", "HOME")
    }
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(HERE / "parser_child.py"),
            mode,
            str(num),
            str(int(option)),
        ],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        timeout=float(os.getenv("PDF_TIMEOUT", "90")),
    )
    if proc.returncode == 2:
        raise ValueError("Invalid, locked or oversized PDF or invalid page")
    if proc.returncode or not proc.stdout:
        raise RuntimeError("Page process failed or exceeded resource limits")
    return proc.stdout


def cached(digest, num, force=False):
    with db() as c:
        row = c.execute(
            """SELECT total,body FROM pages WHERE digest=? AND version=? AND num=? AND forced=?
            AND created>?""",
            (
                digest,
                VERSION,
                num,
                int(force),
                time.time() - float(os.getenv("PDF_CACHE_HOURS", "168")) * 3600,
            ),
        ).fetchone()
    return (row["total"], json.loads(row["body"])) if row else None


def page(snapshot_data, num, force=False):
    digest, data = snapshot_data
    hit = cached(digest, num, force)
    if hit:
        return *hit, True
    result = json.loads(execute(data, "page", num, force))
    total, body = result["total"], result["page"]
    if body["status"] == "success" or body["error"] == "no_readable_text":
        with db(True) as c:
            c.execute(
                "INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?,?)",
                (
                    digest,
                    VERSION,
                    num,
                    int(force),
                    total,
                    json.dumps(body),
                    time.time(),
                ),
            )
    return total, body, False


def batch(name, start, limit, force):
    if start < 1 or not 1 <= limit <= 25:
        raise ValueError("Use 1-based pages and limit 1–25")
    with snapshot(name) as snap:
        pages = []
        hits = 0
        for num in range(start, start + limit):
            total, body, hit = page(snap, num, force)
            pages.append(body)
            hits += hit
            if num == total:
                break
        log("extract", pages=len(pages), hits=hits)
        return dict(
            pageCount=total,
            nextPage=num + 1 if num < total else None,
            pages=pages,
            cacheHits=hits,
            documentHash=snap[0],
        )
