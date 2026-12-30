# Contract PDF MCP
For the hosted web service, start with [RENDER.md](RENDER.md). The single-tenant environment instructions below apply to local stdio mode.

Python 3.12, Linux, local SQLite, stdio MCP. Keep the virtual environment and SQLite state on a local Linux filesystem. The source and PDFs can stay on the external drive.

## Start locally

Run in the project directory. Skip the first command for an existing environment.

```sh
uv venv --python 3.12 ~/.venvs/pdfExtractor
source ~/.venvs/pdfExtractor/bin/activate
uv pip install --python "$VIRTUAL_ENV/bin/python" -r requirements.txt
python setup_models.py
mkdir -p uploads
export PDF_ROOT="$PWD/uploads"
python server.py
```

A stdio client normally launches server.py. Supply absolute paths to the Python interpreter, server script and PDF_ROOT. setup_models.py installs the pinned English and orientation models once. Recognition is local. To use different model files set PDF_TESSDATA to their directory and change PDF_MODEL_VERSION.

## Queue and cache

Call submit_extraction(filename) with a basename, then poll extraction_status(job_id) using jobId. Total pages becomes available after the first page. Watch processedPages, failedPages, currentAttempts, error and state. Only complete means every page yielded content. A partial job has failures. A failed job may have stopped before the page count was known. After completion call extract_pdf in batches, checking documentHash against the job and following nextPage to null. Do not mark a partial document fully reviewed.

```sh
python jobs.py submit "contract.pdf"
# Use the returned ID
python jobs.py status JOB_ID
# For an independent long-running worker in another terminal
python jobs.py worker
# Direct export also populates the cache
python export_pdf.py "contract.pdf" --format json -o fresh-result.json
```

Two background workers start with the MCP server. A worker must be running for jobs or periodic cleanup to advance. A standalone worker must use identical tenant, root and state settings. Set PDF_WORKERS=0 on the server only if using a separate worker. A queued job survives restart. Expired leases are retried. Each page gets at most three attempts for transient errors. Blank pages are reported immediately. Each page is parsed in a separate subprocess. The queue shares cached pages with direct tool calls. Explicit force_ocr uses a separate cache key.

SHA-256 covers the upload bytes. Cache keys also include page number, mode, extractor code, requirements and model version. Files are read and hashed even for cache hits. Per-document locks reduce duplicate work. Every request uses an immutable byte snapshot. Use unique upload names and never overwrite live uploads. On replacement, submit a new job. JSON events go to stderr without document text. Framework diagnostics can also appear on stderr.

## Trusted host settings

| Variable | Default | Purpose |
|---|---|---|
| PDF_ROOT | uploads | Base directory containing PDFs or private tenant subdirectories |
| PDF_TENANT | empty | Trusted opaque subdirectory name, fixed per server process |
| PDF_STATE_DIR | ~/.local/state/pdfExtractor | Private database parent on local disk |
| PDF_WORKERS | 2 | Concurrent background pages per process, 0 through 8 |
| PDF_TIMEOUT | 90 | Wall seconds per parser operation |
| PDF_CPU_SECONDS | 60 | CPU seconds per parser subprocess |
| PDF_MEMORY_MB | 2048 | Virtual address space per parser subprocess in MiB |
| PDF_CACHE_HOURS | 168 | Page cache and finished job retention |
| PDF_UPLOAD_HOURS | 0 | Automatic source deletion disabled. Positive values opt into deletion |
| PDF_VISION_SAMPLING | 0 | Set to 1 only for an authorized vision-capable MCP client |

For web use authenticate the user in the host and map them to a server-generated tenant ID. Precreate a private PDF_ROOT/tenant-id directory. Launch a separate server per tenant with PDF_TENANT fixed by the host. Never accept it from an LLM. Use distinct lowercase IDs on case-insensitive drives. An unset tenant is a single-user workspace. Everyone with access to that server can request any PDF in its directory. Do not share it across users. This is application-level separation. Use OS isolation, encrypted storage, access control, quotas, restricted networking and per-service resource controls before public deployment. Child limits are per operation and do not cap the whole deployment. Inputs are limited to 50 MiB and 2,000 pages.

Operator-only commands run under the same tenant configuration. `python jobs.py delete "contract.pdf"` removes that upload, its jobs and cached pages once the last registered copy of that content in the tenant is removed. Other copies, exports, external backups and model logs must be managed separately. The command requires the source file to exist. `python jobs.py sweep` runs the same expiration check as the five-minute worker sweep. Opt-in upload expiry is measured from registration by a snapshot operation such as submission or extraction, not from file modification time. It does not cover unregistered files. The host should register every upload at ingestion. Expiry can interrupt long jobs. State contains sensitive plaintext. Deletion is logical, not guaranteed media sanitization.

## Financial review

Use prompts/get for review_contract(filename) and resources/read for contract://review/schema. Pass the prompt and tools to the reviewing model. The exporter only extracts data. Validate the final JSON and independently check findings before release.

- extract_pdf(filename, start_page=1, limit=5, force_ocr=false) returns up to 25 pages. get_page_text returns lightweight labels. All page numbers are 1-based. Block and cell indices are 0-based. Coordinates are original unrotated PDF points.
- get_page_image(filename, page_no, max_side=1600) returns the original page. verify_citation(filename, page_no, quote, block_index) checks verbatim presence within a text block or cell, with boundary checks against partial numbers. It cannot prove interpretation.
- audit_contract(filename, citations, force_ocr_pages, document_hash) checks only cached pages. Supply citations as objects with pageNo, blockIndex and quote. citationChecks follows input order. Pass the hash from extraction. Missing, expired and failed pages are explicit. Include page numbers retried in forced mode only when citing that extraction. The tool flags selected conflicting fees, rates, durations, near-identical negated statements and unresolved English section references. Check exceptions, versions, captions and surrounding pages yourself. An empty list does not establish consistency.
- review_financial_page(filename, page_no, force_ocr=false) renders the original page. With sampling enabled it asks the host model to transcribe monetary values and percentages independently of OCR and compares the results. The full page may reach a remote provider. Without sampling or on invalid replies it returns evidence and an image to the caller for review. Use compare_page_amounts(filename, page_no, visible_values, document_hash) to compare an independent reading with extraction. Include duplicates and units, for example ["$35","1.5%"]. No visual verification takes place during ordinary export. Values use common English currency formats. Verify signs, locale conventions, table associations and missing or duplicated lines manually. A numeric match cannot establish the correct clause, meaning or completeness.

Orientation, deskew, ruled-grid detection and English OCR are best effort. quality.score is a triage heuristic, not accuracy. Inspect quality.deductions, warnings and visualReviewBlocks. Unresolved visual checks or incomplete extraction must be disclosed.

## Tests

```sh
python -m unittest test_scan test_production
python test_server.py
python test_vision.py
python test_http.py
```

The vision regression uses a simulated sampling client. No paid model or remote endpoint is required. check_uploads.py is an optional local test for trusted PDFs in a single-user workspace. It directly opens files for comparison.
