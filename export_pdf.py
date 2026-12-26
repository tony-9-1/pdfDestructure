"""Export every PDF page, including failed pages, as JSONL or a JSON array."""

import argparse
import json
import sys
from contextlib import nullcontext
from pathlib import Path

from server import extract_pdf


def iter_pages(filename: str):
    start = 1
    total = None
    while True:
        batch = extract_pdf(filename, start_page=start)
        if total is None:
            total = batch["pageCount"]
            digest = batch["documentHash"]
        if batch["documentHash"] != digest:
            raise ValueError("Input changed during export")
        if batch["pageCount"] != total or not batch["pages"]:
            raise ValueError("Page count changed or empty batch received")
        for page in batch["pages"]:
            if page["pageNo"] != start or start > total:
                raise ValueError(f"Unexpected page sequence at page {start}")
            yield page
            start += 1
        if batch["nextPage"] is None:
            if start != total + 1:
                raise ValueError(f"Export ended after {start - 1} of {total} pages")
            return
        if batch["nextPage"] != start:
            raise ValueError(f"Expected next page {start}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "filename", help="PDF basename in PDF_ROOT (default directory: uploads)"
    )
    parser.add_argument("--format", choices=("jsonl", "json"), default="jsonl")
    parser.add_argument(
        "-o", "--output", type=Path, help="Create a new file (default: stdout)"
    )
    args = parser.parse_args()
    array = args.format == "json"
    failed = 0
    try:
        pages = iter_pages(args.filename)
        first = next(pages)
        target = (
            args.output.open("x", encoding="utf-8")
            if args.output
            else nullcontext(sys.stdout)
        )
        with target as stream:
            if array:
                stream.write("[\n")
            page = first
            while page is not None:
                if page["status"] == "failed":
                    failed += 1
                if array and page["pageNo"] > 1:
                    stream.write(",\n")
                print(
                    json.dumps(page, ensure_ascii=False, allow_nan=False),
                    file=stream,
                    end="" if array else "\n",
                    flush=True,
                )
                page = next(pages, None)
            if array:
                print("\n]", file=stream)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    if failed:
        print(
            f"Review required: {failed} failed page(s) included in output.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
