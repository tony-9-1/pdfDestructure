"""Bound a single parser operation. No PDF path or API keys in arguments."""

import sys
import resource
import os
import json


def main():
    for kind, key, default, scale in (
        (resource.RLIMIT_CPU, "PDF_CPU_SECONDS", "60", 1),
        (resource.RLIMIT_AS, "PDF_MEMORY_MB", "2048", 1024**2),
    ):
        limit = int(os.getenv(key, default)) * scale
        resource.setrlimit(kind, (limit, limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    import pymupdf as pdf

    pdf.TOOLS.mupdf_display_errors(False)
    pdf.TOOLS.mupdf_display_warnings(False)
    mode, number, option = sys.argv[1:]
    num = int(number)
    arg = int(option)
    try:
        doc = pdf.open(stream=sys.stdin.buffer.read(), filetype="pdf")
    except Exception:
        sys.exit(2)
    with doc:
        if not doc.is_pdf or doc.needs_pass or not 1 <= num <= len(doc) <= 2000:
            sys.exit(2)
        if mode == "count":
            result = str(len(doc)).encode()
        elif mode == "page":
            from extraction import extract_page

            result = json.dumps(
                dict(total=len(doc), page=extract_page(doc, num - 1, bool(arg)))
            ).encode()
        elif mode == "image":
            p = doc[num - 1]
            scale = arg / max(p.rect.width, p.rect.height)
            result = p.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False).tobytes(
                "png"
            )
        else:
            raise ValueError("Unknown operation")
        if len(result) > 32 * 1024**2:
            raise ValueError("Oversized result")
        sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
