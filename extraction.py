import re
import pymupdf as pdf
from functools import lru_cache


@lru_cache(maxsize=1)
def engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def block(kind, rect, **data):
    return dict(type=kind, bbox=[round(x, 2) for x in rect], **data)


from scan import raster, prepare, original_box, english, text_rows, tables


def recognize(page, out):
    import cv2

    gray, scale = raster(page)
    image, matrix, meta = prepare(gray)
    out["scan"] = meta
    words = english(image)
    import numpy as np

    ink = (image < 165).astype(np.uint8)
    initial = int(ink.sum())
    for _, x, y, right, bottom, _, _ in words:
        ink[max(0, y - 2) : bottom + 2, max(0, x - 2) : right + 2] = 0
    meta["uncoveredInk"] = round(float(ink.sum()) / max(1, initial), 3)
    meta["weakNumericWords"] = sum(
        any(c.isdigit() for c in w[5]) and w[6] < 0.80 for w in words
    )
    grids, remaining = tables(image, words)
    lines = list(text_rows(remaining))
    meta["engine"] = "tesseract-eng"
    if not words and image.std() > 2:
        lines, _ = engine()(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR))
        meta["engine"] = "rapidocr"
    items = [(pts, "text", {"text": value}, score) for pts, value, score in lines or []]
    items.extend((pts, "table", {"rows": rows}, score) for pts, rows, score in grids)
    for points, kind, data, score in sorted(
        items, key=lambda row: (row[0][0][1], row[0][0][0])
    ):
        yield block(
            kind,
            original_box(points, matrix, scale, page),
            **data,
            confidence=round(float(score), 4),
        )


def native(page, raw, warnings):
    tables = []
    try:
        # Rounded buttons and background fills can form a spurious page-wide grid.
        rules = [
            path
            for path in page.get_drawings()
            if all(item[0] in ("l", "re") for item in path["items"])
            and (
                path["type"] != "f" or min(path["rect"].width, path["rect"].height) <= 2
            )
        ]
        for table in page.find_tables(use_layout=False, paths=rules).tables:
            if table.row_count < 2 or table.col_count < 2:
                continue
            rows = table.extract()
            if any(cell for row in rows for cell in row):
                tables.append(block("table", table.bbox, rows=rows))
    except Exception:
        warnings.append("table_detection_failed")
    yield from tables
    for b in raw:
        if b["type"] != 0:
            continue
        lines = []
        for line in b["lines"]:
            center = pdf.Rect(line["bbox"])
            if any(
                pdf.Rect(t["bbox"]).contains((center.tl + center.br) / 2)
                for t in tables
            ):
                continue
            lines.append("".join(s["text"] for s in line["spans"]))
        value = "\n".join(lines).rstrip()
        if value:
            yield block("text", b["bbox"], text=value)


def extract_page(doc, index, force):
    out = dict(
        pageNo=index + 1,
        extraction="ocr" if force else "normal",
        status="failed",
        blocks=[],
        warnings=[],
        error=None,
    )
    warnings = out["warnings"]
    try:
        p = doc[index]
        frame = p.rect * p.derotation_matrix
        out.update(width=frame.width, height=frame.height, rotation=p.rotation)
        images = [pdf.Rect(i["bbox"]) & frame for i in p.get_image_info()]
        coverage = sum(r.get_area() for r in images) / frame.get_area()
        raw = (
            []
            if force
            else p.get_text(
                "dict", flags=pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES
            )["blocks"]
        )
        value = "".join(
            s["text"] for b in raw for line in b.get("lines", []) for s in line["spans"]
        )
        # Google Search printouts repeat the query and URL in the print margins.
        search_print = any(
            b["bbox"][1] > frame.height * 0.94
            and any(
                span["text"].startswith("https://www.google.com/search?")
                for line in b.get("lines", [])
                for span in line["spans"]
            )
            for b in raw
        )
        if search_print:
            raw = [
                b
                for b in raw
                if not (
                    b["bbox"][3] <= frame.height * 0.05
                    or (
                        b["bbox"][1] > frame.height * 0.94
                        and any(
                            "https://www.google.com/search?" in span["text"]
                            for line in b.get("lines", [])
                            for span in line["spans"]
                        )
                    )
                )
            ]
            warnings.append("print_margins_and_navigation_filtered")
        count = sum(c.isalnum() for c in value)
        if (
            force
            or not count
            or (coverage > 0.45 and count < 100)
            or value.count("�") > count * 0.05
        ):
            out["extraction"] = "ocr"
            blocks = list(recognize(p, out))
            warnings.append("verify_ocr_and_table_layout")
            if any(b["confidence"] < 0.85 for b in blocks):
                warnings.append("low_confidence")
        else:
            blocks = list(native(p, raw, warnings))
            if coverage > 0.45:
                warnings.append("large_image_check_for_missing_text")
        if not blocks:
            out["error"] = "no_readable_text"
        if search_print and any(
            b["type"] == "text" and pdf.Rect(b["bbox"]).intersects(r)
            for b in blocks
            for r in images
        ):
            warnings.append("text_overlaps_image_verify_visibility")
        for rect in images:
            if not rect.is_empty:
                blocks.append(
                    block(
                        "image",
                        rect,
                        pageSized=rect.get_area() >= 0.75 * frame.get_area(),
                    )
                )
        seen = set()
        for link in p.get_links():
            uri = link.get("uri", "")
            if search_print and uri.startswith("https://www.google.com/webhp?"):
                continue
            key = (tuple(link["from"]), uri, link.get("page"))
            if key in seen:
                continue
            seen.add(key)
            rect = link["from"] * p.derotation_matrix
            if link.get("uri"):
                blocks.append(block("link", rect, url=link["uri"]))
            elif link.get("page", -1) >= 0:
                blocks.append(block("link", rect, targetPage=link["page"] + 1))
        out["blocks"] = (
            blocks
            if out["extraction"] == "ocr"
            else sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0]))
        )
        out["visualReviewBlocks"] = review_indices(out)
        if not out["error"]:
            out["status"] = "success"
    except Exception as exc:
        out["error"] = type(exc).__name__
    out.setdefault("visualReviewBlocks", [])
    out["quality"] = assess_quality(out)
    return out


def sources(page):
    for index, item in enumerate(page["blocks"]):
        if item["type"] == "text":
            yield index, None, None, item["text"]
        elif item["type"] == "table":
            for row, cells in enumerate(item["rows"]):
                for col, value in enumerate(cells):
                    if value and value.strip():
                        yield index, row, col, value


FINANCE = re.compile(
    r"[$£€₹%]|\b(?:fees?|charges?|rates?|liability|refunds?|exclusions?|premiums?|"
    r"deductibles?|interest|penalt(?:y|ies)|waiv\w*|payments?|balance|remittance|"
    r"limits?|withdrawals?|coverage|cancellation|overdraft|apr|debit|credit|amount)\b",
    re.I,
)


def assess_quality(page):
    """Triage score, not probability of correctness. Keep every deduction auditable."""
    if page["status"] != "success":
        return dict(
            score=0,
            level="failed",
            requiresReview=True,
            deductions={page.get("error") or "failed": 100},
        )
    deductions = {}
    blocks = page["blocks"]
    data = [b for b in blocks if b["type"] in ("text", "table")]
    text = " ".join(v for _, _, _, v in sources(page))
    tokens = text.split()
    if len(tokens) < 6:
        deductions["sparse_text"] = 15
    if any(len(t) > 24 and t.isalpha() for t in tokens):
        deductions["possible_joined_words"] = 12
    if "�" in text or (
        tokens
        and sum(not any(c.isalnum() for c in t) for t in tokens) > len(tokens) * 0.12
    ):
        deductions["unusual_symbols"] = 15
    if any(
        w in page["warnings"]
        for w in (
            "large_image_check_for_missing_text",
            "text_overlaps_image_verify_visibility",
            "table_detection_failed",
        )
    ):
        deductions["layout_uncertainty"] = 15
    if page["extraction"] == "ocr":
        conf = [b["confidence"] for b in data]
        if conf:
            deductions["recognition_uncertainty"] = round(
                25 * (1 - sum(conf) / len(conf))
            )
            if min(conf) < 0.65:
                deductions["weak_block"] = 10
        if any(b["type"] == "table" for b in data):
            deductions["check_scanned_grid"] = 10
        meta = page.get("scan", {})
        if meta.get("orientationConfidence", 0) < 1.5:
            deductions["orientation_uncertain"] = 8
        if meta.get("weakNumericWords", 0):
            deductions["uncertain_numbers"] = 18
        if meta.get("uncoveredInk", 0) > 0.35:
            deductions["possible_missing_content"] = 18
    deductions = {k: v for k, v in deductions.items() if v > 0}
    score = max(0, 100 - sum(deductions.values()))
    return dict(
        score=score,
        level="low" if score < 60 else "moderate" if score < 85 else "high",
        requiresReview=bool(
            score < 85
            or page["visualReviewBlocks"]
            or deductions.keys()
            & {
                "uncertain_numbers",
                "weak_block",
                "layout_uncertainty",
                "possible_joined_words",
            }
        ),
        deductions=deductions,
    )


def review_indices(page):
    if page["extraction"] != "ocr" and not page["warnings"]:
        return []
    return sorted({i for i, _, _, text in sources(page) if FINANCE.search(text)})
