"""Run a live MCP smoke test for each PDF in PDF_ROOT."""
import asyncio
import base64
import io
import os
from pathlib import Path
import sys

from PIL import Image
import pymupdf as pdf
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check():
    root = Path(os.getenv("PDF_ROOT", "uploads")).resolve()
    params = StdioServerParameters(command=sys.executable,
        args=[str(Path(__file__).with_name("server.py"))], env={**os.environ, "PDF_ROOT": str(root)})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        assert {"extract_pdf","get_page_image","get_page_text","verify_citation"} <= {
            t.name for t in (await client.list_tools()).tools}
        for path in sorted(root.glob("*.pdf")):
            with pdf.open(path) as doc:
                for p in doc:
                    args = dict(filename=path.name, page_no=p.number+1)
                    async def call(tool, **kw):
                        result = await client.call_tool(tool, {**args, **kw})
                        assert not result.isError, result.content
                        return result
                    data = (await call("get_page_text")).structuredContent
                    assert data["pageNo"] == p.number+1 and data["pageCount"] == len(doc)
                    image = (await call("get_page_image", max_side=800)).content[0]
                    pic = Image.open(io.BytesIO(base64.b64decode(image.data)))
                    pic.load()
                    assert pic.format == "PNG" and 799 <= max(pic.size) <= 801
                    assert abs(pic.width/pic.height - p.rect.width/p.rect.height) < .02
                    if not data["text"]:
                        print(path.name, p.number+1, data["error"], flush=True)
                        continue
                    lines = [line for line in data["text"].splitlines() if line.startswith("[") and "] " in line]
                    line = max(lines, key=len)
                    label, quote = line[1:].split("] ",1)
                    idx = int(label.split()[0])
                    match = (await call("verify_citation", quote=quote, block_index=idx)).structuredContent
                    assert match["verified"], match
                    assert not (await call("verify_citation", quote=quote+"__ALTERED__")).structuredContent["verified"]
                    print(path.name, p.number+1, data["extraction"], len(data["text"]), pic.size,
                          "native overlap:", quote in p.get_text(), flush=True)


if __name__ == "__main__":
    asyncio.run(check())
