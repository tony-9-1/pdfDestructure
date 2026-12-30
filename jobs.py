"""Durable, tenant-scoped queue and trusted operator commands."""

import argparse
import json
import os
import subprocess
import threading
import time
import uuid

from storage import request_tenant, root
from storage import VERSION, db, snapshot, log, filename, page, read

MAX_TRIES = 3


def submit(name):
    now = time.time()
    with snapshot(name) as (digest, _), db(True) as c:
        if request_tenant.get():
            (root() / ".pending").touch()
        row = c.execute(
            """SELECT id FROM jobs WHERE name=? AND digest=? AND version=?
                     AND state IN ('queued','running')""",
            (name, digest, VERSION),
        ).fetchone()
        if row:
            return row["id"]
        jid = uuid.uuid4().hex
        c.execute(
            """INSERT INTO jobs(id,name,digest,version,state,created,updated)
                     VALUES(?,?,?,?,'queued',?,?)""",
            (jid, name, digest, VERSION, now, now),
        )
    log("submitted", job=jid)
    return jid


def status(jid):
    with db() as c:
        j = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if j is None:
        raise ValueError("Unknown job")
    return dict(
        jobId=jid,
        state=j["state"],
        documentHash=j["digest"],
        pageCount=j["total"],
        processedPages=j["done"],
        failedPages=json.loads(j["failed"]),
        error=j["error"],
        currentAttempts=j["attempts"],
        coverageComplete=j["state"] == "complete",
    )


def failed_page(name, digest, num):
    """Expose exhausted pages without caching transient errors as permanent results."""
    with db() as c:
        row = c.execute(
            """SELECT state,total,failed FROM jobs WHERE name=? AND digest=? AND version=?
               ORDER BY created DESC LIMIT 1""",
            (name, digest, VERSION),
        ).fetchone()
    if row and row["state"] == "partial" and num in json.loads(row["failed"]):
        return row["total"], dict(
            pageNo=num,
            status="failed",
            extraction="unknown",
            blocks=[],
            error="retries_exhausted",
            warnings=["manual_review_required"],
            quality={
                "score": 0,
                "level": "failed",
                "requiresReview": True,
                "deductions": {"retries_exhausted": 100},
            },
            visualReviewBlocks=[],
        )
    return None


def claim():
    now = time.time()
    with db(True) as c:
        row = c.execute(
            """SELECT * FROM jobs WHERE state IN ('queued','running') AND ready<=?
                          ORDER BY updated LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return None
        token = uuid.uuid4().hex
        expiry = now + float(os.getenv("PDF_TIMEOUT", "90")) + 60
        c.execute(
            """UPDATE jobs SET state='running',lease=?,ready=?,updated=?,attempts=attempts+1
                     WHERE id=?""",
            (token, expiry, now, row["id"]),
        )
        return dict(row, lease=token, attempts=row["attempts"] + 1)


def step():
    job = claim()
    if not job:
        return False
    n = job["done"] + 1
    total = job["total"]
    failures = json.loads(job["failed"])
    attempts = job["attempts"]
    error = None
    hit = False
    retry = False
    fatal = False
    try:
        if job["version"] != VERSION or attempts > MAX_TRIES:
            raise ValueError("Job expired or processing version changed")
        with snapshot(job["name"], job["digest"]) as snap:
            total, body, hit = page(snap, n)
        if body["status"] != "success":
            error = body["error"]
            retry = error != "no_readable_text"
    except (ValueError, FileNotFoundError, PermissionError) as exc:
        fatal = True
        error = type(exc).__name__
    except Exception as exc:
        error = type(exc).__name__
        retry = True
    now = time.time()
    ready = now
    done = job["done"]
    if fatal:
        state = "failed"
    elif retry and attempts < MAX_TRIES:
        state = "queued"
        ready += 2 ** (attempts - 1)
    elif not total:
        state = "failed"
    else:
        done = n
        if error:
            failures.append(n)
        attempts = 0
        state = "queued" if n < total else ("partial" if failures else "complete")
    with db(True) as c:
        changed = c.execute(
            """UPDATE jobs SET state=?,total=?,done=?,failed=?,attempts=?,lease=NULL,
          ready=?,updated=?,error=? WHERE id=? AND lease=?""",
            (
                state,
                total,
                done,
                json.dumps(failures),
                attempts,
                ready,
                now,
                error,
                job["id"],
                job["lease"],
            ),
        ).rowcount
    if changed:
        log(
            "job_page",
            job=job["id"],
            page=n,
            state=state,
            error=error,
            hit=hit,
            attempt=job["attempts"],
        )
    return True


def delete(name, expected=None):
    """Explicit operator deletion. Refuse to remove a replacement file."""
    with snapshot(name, expected) as (digest, _), db(True) as c:
        if read(name)[0] != digest:
            raise ValueError("Source changed")
        filename(name).unlink()
        c.execute("DELETE FROM uploads WHERE name=?", (name,))
        c.execute("DELETE FROM jobs WHERE name=?", (name,))
        # Identical uploads in the same tenant share the content-addressed cache.
        c.execute(
            """DELETE FROM pages WHERE digest=? AND NOT EXISTS
                     (SELECT 1 FROM uploads WHERE digest=?)""",
            (digest, digest),
        )
    log("deleted")


def sweep():
    now = time.time()
    cutoff = now - float(os.getenv("PDF_CACHE_HOURS", "168")) * 3600
    ttl = float(os.getenv("PDF_UPLOAD_HOURS", "0"))
    with db(True) as c:
        c.execute("DELETE FROM pages WHERE created<?", (cutoff,))
        c.execute(
            "DELETE FROM jobs WHERE updated<? AND state NOT IN ('queued','running')",
            (cutoff,),
        )
        rows = c.execute(
            "SELECT * FROM uploads WHERE created<?", (now - ttl * 3600,)
        ).fetchall()
        if not ttl:
            c.execute(
                "DELETE FROM uploads WHERE created<? AND name NOT IN (SELECT name FROM jobs)",
                (cutoff,),
            )
    if ttl > 0:
        for r in rows:
            try:
                delete(r["name"], r["digest"])
            except (FileNotFoundError, ValueError):
                with db(True) as c:
                    c.execute(
                        "DELETE FROM uploads WHERE name=? AND digest=?",
                        (r["name"], r["digest"]),
                    )


def loop(stop, maintenance):
    next_sweep = 0
    while not stop.is_set():
        try:
            if maintenance and time.monotonic() >= next_sweep:
                sweep()
                next_sweep = time.monotonic() + 300
            if not step():
                stop.wait(1)
        except Exception as exc:
            log("worker_error", error=type(exc).__name__)
            stop.wait(2)


def start():
    stop = threading.Event()
    count = int(os.getenv("PDF_WORKERS", "2"))
    if not 0 <= count <= 8:
        raise ValueError("PDF_WORKERS must be between 0 and 8")
    for i in range(count):
        threading.Thread(target=loop, args=(stop, i == 0), daemon=True).start()
    return stop


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["worker", "sweep", "delete", "submit", "status"]
    )
    parser.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.action == "worker":
        start().wait()
    elif args.action == "sweep":
        sweep()
    elif args.action == "delete":
        delete(args.value)
    elif args.action == "submit":
        print(submit(args.value))
    else:
        print(json.dumps(status(args.value)))
