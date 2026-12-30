"""Exercise the deployed transport on loopback with temporary synthetic data."""

import asyncio, os, socket, subprocess, sys, tempfile, secrets
from pathlib import Path
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_server import fixture


async def test():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        fixture(path / "test.pdf")
        key = secrets.token_hex(32)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = dict(
            os.environ,
            PDF_ROOT=str(path / "uploads"),
            PDF_STATE_DIR=str(path / "state"),
            PDF_SERVICE_KEY=key,
            PDF_HOST="127.0.0.1",
            PDF_WORKERS="1",
            PDF_UPLOAD_HOURS="0",
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "web:app",
                "--port",
                str(port),
                "--no-access-log",
            ],
            env=env,
        )
        try:
            async with httpx.AsyncClient(
                base_url=base, timeout=60, trust_env=False
            ) as client:
                for _ in range(120):
                    try:
                        if (await client.get("/healthz")).is_success:
                            break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.1)
                assert (await client.post("/mcp")).status_code == 401
                client.headers.update(
                    {"Authorization": "Bearer " + key, "X-Tenant-ID": "alice"}
                )
                assert (
                    await client.post(
                        "/documents", headers={"Origin": "https://example.org"}
                    )
                ).status_code == 403
                assert (
                    await client.post("/documents", headers={"X-Tenant-ID": "../bad"})
                ).status_code == 400
                assert (
                    await client.post(
                        "/documents",
                        content=b"bad",
                        headers={"Content-Type": "application/pdf"},
                    )
                ).status_code == 400
                resp = await client.post(
                    "/documents",
                    content=(path / "test.pdf").read_bytes(),
                    headers={"Content-Type": "application/pdf"},
                )
                assert resp.status_code == 202, resp.text
                name = resp.json()["filename"]
                job = "/jobs/" + resp.json()["jobId"]
                for _ in range(180):
                    data = (await client.get(job)).json()
                    if data["state"] in ("complete", "partial", "failed"):
                        break
                    await asyncio.sleep(0.5)
                assert data["state"] == "partial" and data["failedPages"] == [2], data
                url = "/documents/" + name
                page = (await client.get(url + "?start_page=3")).json()["pages"][0]
                assert "75" in str(page)
                for route in (url, job):
                    assert (
                        await client.get(route, headers={"X-Tenant-ID": "bob"})
                    ).status_code == 404

                async def check(tenant):
                    async with httpx.AsyncClient(
                        headers={
                            "Authorization": "Bearer " + key,
                            "X-Tenant-ID": tenant,
                        },
                        trust_env=False,
                    ) as hc:
                        async with streamable_http_client(
                            base + "/mcp", http_client=hc
                        ) as (r, w, _):
                            async with ClientSession(r, w) as session:
                                await session.initialize()
                                assert len((await session.list_tools()).tools) == 9
                                result = await session.call_tool(
                                    "extract_pdf", {"filename": name}
                                )
                                assert result.isError == (tenant == "bob"), result
                                if tenant == "alice":
                                    assert result.structuredContent["cacheHits"] == 3
                                    params = dict(filename=name, page_no=1)

                                    async def invoke(tool, **args):
                                        response = await session.call_tool(tool, args)
                                        assert not response.isError, tool
                                        return response

                                    digest = data["documentHash"]
                                    for tool in (
                                        "get_page_image",
                                        "review_financial_page",
                                    ):
                                        reply = await invoke(tool, **params)
                                        assert any(
                                            x.type == "image" for x in reply.content
                                        )
                                    assert (
                                        "$35"
                                        in (
                                            await invoke("get_page_text", **params)
                                        ).structuredContent["text"]
                                    )
                                    assert (
                                        await invoke(
                                            "verify_citation", **params, quote="$35"
                                        )
                                    ).structuredContent["verified"]
                                    comparison = await invoke(
                                        "compare_page_amounts",
                                        **params,
                                        visible_values=["$35"],
                                        document_hash=digest,
                                    )
                                    assert (
                                        comparison.structuredContent["state"]
                                        == "values_match"
                                    )
                                    review = await invoke(
                                        "audit_contract",
                                        filename=name,
                                        document_hash=digest,
                                    )
                                    assert review.structuredContent["failedPages"] == [
                                        2
                                    ]
                                    queued = await invoke(
                                        "submit_extraction", filename=name
                                    )
                                    jid = queued.structuredContent["jobId"]
                                    assert (
                                        await invoke("extraction_status", job_id=jid)
                                    ).structuredContent["documentHash"] == digest
                                    prompt = await session.get_prompt(
                                        "review_contract",
                                        {"filename": name, "job_id": jid},
                                    )
                                    schema = await session.read_resource(
                                        "contract://review/schema"
                                    )
                                    assert (
                                        schema.contents[0].text
                                        in prompt.messages[0].content.text
                                    )

                await asyncio.gather(check("alice"), check("bob"))
                assert (await client.delete(url)).status_code == 200
                assert (await client.get(url)).status_code == 404
                import backend_example
                from unittest.mock import patch

                with patch.dict(os.environ, PDF_SERVICE_URL=base, PDF_SERVICE_KEY=key):
                    result = await asyncio.to_thread(
                        backend_example.extract, path / "test.pdf", "other"
                    )
                    assert result["incomplete"] and len(result["pages"]) == 3
                print("HTTP and MCP tests passed")
        finally:
            proc.terminate()
            proc.wait(timeout=15)


if __name__ == "__main__":
    asyncio.run(test())
