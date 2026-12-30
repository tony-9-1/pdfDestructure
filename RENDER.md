# Deploy the PDF service on Render

The Blueprint runs one Free Docker web service. The queue runs inside that service. Uploads, cached results and job progress live on the temporary filesystem under /data and can disappear on spin-down, restart or redeploy. Save needed results in your web app and re-upload the source if the job is lost.

## Deployment

1. Use the latest main branch with Dockerfile and render.yaml at the repository root.
2. In Render, create a new Blueprint from that repository. Check that the preview lists one Free web service and no disk. Apply to deploy. The build uses Python 3.12 and uv, installs OCR models and checks their hashes. The health path is /healthz. Check that GET https://YOUR-SERVICE.onrender.com/healthz returns {"status":"ok"}.
3. Copy the generated PDF_SERVICE_KEY into the secret settings of your web app backend. Set PDF_SERVICE_URL there to the HTTPS base URL without /mcp. Never put this key in frontend code. Use the default Render hostname. For a custom domain, set PDF_HOST on the service to that exact hostname without the scheme or path.
4. Authenticate users in your backend. Assign each account an opaque stable ID such as a lowercase UUID. Set X-Tenant-ID yourself, overriding any incoming value. Only lowercase letters, digits, underscores and hyphens up to 80 characters are accepted. The service trusts the backend. Possession of the shared key permits selecting any tenant. Never supply these headers to an LLM. Configure upload quotas and rate limits in the backend.
5. Test with a synthetic PDF before handling customer files. Confirm deletion and audit requirements. The application has no automatic source deletion by default. Use DELETE after processing or set PDF_UPLOAD_HOURS to a positive retention time. PDF_CACHE_HOURS defaults to 168. These settings do not guarantee persistence.

Render references: [Blueprint specification](https://render.com/docs/blueprint-spec), [Free service limits](https://render.com/docs/free), [web services](https://render.com/docs/web-services).

## Backend requests

All endpoints except /healthz require both headers. Requests with Origin are rejected because the service is for server-to-server use.

```sh
# Provide PDF_SERVICE_KEY and PDF_SERVICE_URL as backend environment variables.
curl --fail-with-body -X POST "$PDF_SERVICE_URL/documents" \
  -H "Authorization: Bearer $PDF_SERVICE_KEY" \
  -H "X-Tenant-ID: synthetic-test" \
  -H "Content-Type: application/pdf" --data-binary @sample.pdf
```

- POST /documents takes raw PDF bytes up to 50 MiB. It returns HTTP 202 with filename and jobId. Save both under the authenticated account. The file header check is preliminary. Parsing happens asynchronously.
- GET /jobs/{jobId} returns state, processedPages, pageCount, failedPages and coverageComplete. Poll until complete, partial or failed. Expose partial results with warnings. Do not claim a full review on missing or failed pages.
- GET /documents/{filename}?start_page=1&limit=5 returns cached results. Follow nextPage until null. A partial job can include failed page records with error retries_exhausted. Show these gaps alongside the successful pages. A 409 means a requested page is unavailable. After cache expiry use the submit_extraction MCP tool to queue processing again.
- POST /mcp is the Streamable HTTP endpoint for a compatible MCP client using the same two headers. Pass the generated filename to the tools. Upload through /documents first. The MCP methods include extraction, citation and financial checks. Contract interpretation requires a reviewing model in your app. Keep server-initiated sampling off in this stateless setup. Use the image returned by review_financial_page with an authorized vision model in your backend, then compare_page_amounts.
- DELETE /documents/{filename} removes the source, associated job records and cached pages when the last registered copy in the tenant is removed. Keep any needed results according to your policy before deletion.

The Python backend_example.py uses httpx. Call extract(Path("sample.pdf"), tenant="synthetic-test") in a background task. It polls synchronously and returns an incomplete flag. For long documents use the individual HTTP endpoints and persist the job ID immediately.

## Local verification

Install dependencies and models as in README.md. Run python test_http.py for a temporary loopback test of authentication, queue processing, retrieval, MCP isolation and deletion. To test the container, build the image from this directory, then run it with PDF_SERVICE_KEY supplied. Bind port 10000 to 127.0.0.1 for local testing. The public health endpoint reports process liveness only.

## Request a contract review

After POST /documents, poll the job until it reaches a terminal state. Use the returned filename and jobId in the same tenant's MCP session. Pass the prompt messages and tool definitions to the reviewing model.

```python
prompt = await session.get_prompt("review_contract", {
    "filename": upload["filename"],
    "job_id": upload["jobId"],
})
```

The optional job_id reuses the upload job. Filename-only requests still work. The prompt does not start an LLM on Render. If temporary storage is lost, upload the original again and use the new identifiers.
