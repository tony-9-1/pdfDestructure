import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pymupdf as pdf
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def fixture(path):
    doc = pdf.open()
    p = doc.new_page(width=400, height=260)
    p.insert_text((30, 40), "Account terms and conditions", fontsize=18)
    p.insert_text((30, 65), "See fee schedule")
    p.insert_link(
        dict(
            kind=pdf.LINK_URI,
            uri="https://example.org/fees",
            **{"from": pdf.Rect(30, 50, 120, 70)},
        )
    )
    for x in (30, 180, 330):
        p.draw_line((x, 90), (x, 170))
    for y in (90, 130, 170):
        p.draw_line((30, y), (330, y))
    for i, item in enumerate(["Fee", "Amount", "Late payment", "$35"]):
        p.insert_text((40 + i % 2 * 150, 115 + i // 2 * 40), item)
    doc.new_page(width=400, height=260)
    scan = pdf.open()
    s = scan.new_page(width=400, height=260)
    s.insert_text((30, 90), "Cancellation fee is $75.", fontsize=19)
    p = doc.new_page(width=400, height=260)
    p.insert_image(p.rect, stream=s.get_pixmap(matrix=pdf.Matrix(2, 2)).tobytes())
    doc.save(path)


async def test_mixed():
    with TemporaryDirectory() as root:
        fixture(Path(root) / "sample.pdf")
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("server.py"))],
            env={
                **os.environ,
                "PDF_ROOT": root,
                "PDF_TENANT": "",
                "PDF_STATE_DIR": root + "/db",
                "PDF_WORKERS": "2",
            },
        )
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as client,
        ):
            await client.initialize()
            assert "extract_pdf" in {t.name for t in (await client.list_tools()).tools}
            assert "review_contract" in {
                p.name for p in (await client.list_prompts()).prompts
            }
            uri = "contract://review/schema"
            assert uri in {
                str(r.uri) for r in (await client.list_resources()).resources
            }
            resource = await client.read_resource(uri)
            schema = resource.contents[0].text
            assert "findings" in json.loads(schema)["required"]
            prompt = await client.get_prompt(
                "review_contract", {"filename": "sample.pdf"}
            )
            message = prompt.messages[0].content.text
            assert schema in message and '"filename": "sample.pdf"' in message

            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert len(tools) == 9 and all(name in message for name in tools)
            assert '"job_id": null' in message
            for field in (
                "possibleContradictions",
                "unresolvedReferences",
                "citationChecks",
                "qualityReviewPages",
                "amountReviewPages",
                "unconfirmedExtracted",
                "imageOnly",
                "force_ocr_pages",
            ):
                assert field in message, field
            queued = await client.get_prompt(
                "review_contract", {"filename": "sample.pdf", "job_id": "a" * 32}
            )
            assert '"job_id": "' + "a" * 32 + '"' in queued.messages[0].content.text

            async def call(**kwargs):
                return await client.call_tool("extract_pdf", kwargs)

            assert (await call(filename="../sample.pdf")).isError
            result = await call(filename="sample.pdf", limit=2)
            data = result.structuredContent
            assert data, result.content
            assert data["nextPage"] == 3
            a, b = data["pages"]
            assert a["status"] == "success"
            assert {"table", "link", "text"} <= {x["type"] for x in a["blocks"]}
            assert b["status"] == "failed" and b["error"] == "no_readable_text"
            tail = (await call(filename="sample.pdf", start_page=3)).structuredContent
            (c,) = tail["pages"]
            assert tail["nextPage"] is None and c["extraction"] == "ocr"
            assert c["status"] == "success" and "75" in str(c["blocks"]), c

            async def invoke(tool, **args):
                result = await client.call_tool(tool, args)
                assert not result.isError, result.content
                return result.structuredContent

            args = dict(filename="sample.pdf", page_no=1)
            text = await invoke("get_page_text", **args)
            assert "$35" in text["text"]
            match = await invoke("verify_citation", **args, quote="$35")
            assert match["verified"] and match["matches"][0]["row"] == 1
            for tool in ("get_page_image", "review_financial_page"):
                result = await client.call_tool(tool, args)
                assert not result.isError and any(
                    x.type == "image" for x in result.content
                )
            report = await invoke(
                "audit_contract",
                filename="sample.pdf",
                document_hash=data["documentHash"],
                citations=[dict(pageNo=1, blockIndex=3, quote="$35")],
            )
            assert report["failedPages"] == [2] and report["citationChecks"] == [
                True
            ], report
            visual = await invoke(
                "compare_page_amounts",
                filename="sample.pdf",
                page_no=1,
                document_hash=data["documentHash"],
                visible_values=["$35"],
            )
            assert visual["state"] == "values_match", visual
            job = await invoke("submit_extraction", filename="sample.pdf")
            for _ in range(20):
                await asyncio.sleep(0.2)
                job = await invoke("extraction_status", job_id=job["jobId"])
                if job["state"] == "partial":
                    break
            assert job["processedPages"] == 3 and job["failedPages"] == [2], job
            print(json.dumps([data, tail], indent=2))


if __name__ == "__main__":
    asyncio.run(test_mixed())
