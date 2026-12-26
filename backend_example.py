"""Run on your trusted backend. Supply the tenant from your authenticated session."""

import os
from pathlib import Path
import time
import httpx


def extract(path: Path, tenant: str, *, wait_seconds: int = 600):
    base = os.environ["PDF_SERVICE_URL"].rstrip("/")
    if not base.startswith("https://") and not base.startswith("http://127.0.0.1:"):
        raise ValueError("Use HTTPS outside local development")
    headers = {
        "Authorization": "Bearer " + os.environ["PDF_SERVICE_KEY"],
        "X-Tenant-ID": tenant,
    }
    with httpx.Client(base_url=base, headers=headers, timeout=90) as api:
        with path.open("rb") as pdf:
            result = (
                api.post(
                    "/documents",
                    content=pdf,
                    headers={"Content-Type": "application/pdf"},
                )
                .raise_for_status()
                .json()
            )
        deadline = time.monotonic() + wait_seconds
        while True:
            job = api.get("/jobs/" + result["jobId"]).raise_for_status().json()
            if job["state"] in {"complete", "partial", "failed"}:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Still processing job " + result["jobId"])
            time.sleep(1)
        result.update(job=job, pages=[], incomplete=True)
        if job["state"] == "failed":
            return result
        start = 1
        while start:
            response = api.get(
                "/documents/" + result["filename"], params={"start_page": start}
            )
            if response.status_code == 409:
                result["incomplete"] = True
                return result
            batch = response.raise_for_status().json()
            if batch["documentHash"] != job["documentHash"]:
                raise ValueError("Document changed")
            result["pages"].extend(batch["pages"])
            start = batch["nextPage"]
        result["incomplete"] = (
            not job["coverageComplete"] or len(result["pages"]) != job["pageCount"]
        )
        return result
