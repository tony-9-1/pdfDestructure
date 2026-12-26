import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path
import pymupdf as pdf
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from test_scan import grid, cv2


async def test():
    with tempfile.TemporaryDirectory() as root:
        with pdf.open() as doc:
            doc.new_page(width=700, height=425).insert_image(
                (0, 0, 700, 425), stream=cv2.imencode(".png", grid())[1].tobytes()
            )
            doc.save(Path(root) / "fees.pdf")

        async def callback(ctx, params):
            assert "$35" not in params.messages[0].content.text
            assert params.messages[1].content.mimeType == "image/png"
            return types.CreateMessageResult(
                role="assistant",
                model="fixture",
                content=types.TextContent(
                    type="text", text='{"values":["$35","$100"],"uncertain":false}'
                ),
            )

        for enabled in ("0", "1"):
            server = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).with_name("server.py"))],
                env={
                    **os.environ,
                    "PDF_ROOT": root,
                    "PDF_TENANT": "",
                    "PDF_STATE_DIR": root + "/db",
                    "PDF_VISION_SAMPLING": enabled,
                },
            )
            async with (
                stdio_client(server) as (r, w),
                ClientSession(r, w, sampling_callback=callback) as c,
            ):
                await c.initialize()
                data = (
                    await c.call_tool("extract_pdf", {"filename": "fees.pdf"})
                ).structuredContent
                assert data["pages"][0]["visualReviewBlocks"]
                reply = await c.call_tool(
                    "review_financial_page", {"filename": "fees.pdf", "page_no": 1}
                )
                assert not reply.isError, reply.content
                if enabled == "0":
                    assert "$35" in reply.content[0].text
                    assert base64.b64decode(reply.content[1].data).startswith(
                        b"\x89PNG"
                    )
                else:
                    assert "values_match" in reply.content[0].text, reply.content[
                        0
                    ].text
                print("passed sampling mode", enabled)


if __name__ == "__main__":
    asyncio.run(test())
