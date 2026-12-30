"""Conservative checks. Candidate conflicts never establish which clause applies."""

import re
from collections import defaultdict
from decimal import Decimal

import storage
from extraction import sources

NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3}|\d+)(?:\.\d+)?"
UNIT = r"(?:USD|INR|CAD|GBP|EUR|AUD|[$£€₹])"
MONEY = re.compile(
    rf"(?<![\w.,])(?P<sign>[+−-]\s*)?(?:"
    rf"(?P<unit>{UNIT})\s*(?P<inner>[+−-]\s*)?(?P<n>{NUMBER})|"
    rf"(?P<m>{NUMBER})\s*(?P<suffix>{UNIT}|%))(?!\w|[.,]\d)",
    re.I,
)
TERM = re.compile(
    r"\b(?:late (?:payment )?fee|annual fee|monthly fee|overdraft fee|"
    r"withdrawal fee|cancellation fee|interest rate|apr|deductible|premium|"
    r"cash advance fee|processing fee|waiting period|grace period)\b",
    re.I,
)
REFERENCE = re.compile(
    r"\b(section|clause|schedule|appendix|annex|article)\s+(\d+(?:\.\d+)*|[A-Z])\b",
    re.I,
)
HEADING = re.compile(
    r"^\s*(?:(section|clause|schedule|appendix|annex|article)\s+)?(\d+(?:\.\d+)*|[A-Z])(?=[.\s:)-]|$)",
    re.I,
)
DURATION = re.compile(r"\b\d+\s+(?:business )?(?:days?|months?|years?)\b", re.I)


def amounts(text):
    previous_end = None
    for match in MONEY.finditer(text):
        unit = (match["unit"] or match["suffix"]).upper()
        number = Decimal((match["n"] or match["m"]).replace(",", ""))
        sign = match["sign"] or match["inner"] or ""
        # A hyphen between two amounts is a range separator, not a debit.
        separator = (
            sign.strip() == "-"
            and previous_end is not None
            and not text[previous_end : match.start()].strip()
        )
        previous_end = match.end()
        if not separator and sign.strip() in ("-", "−"):
            number = number.copy_negate()
        raw = match.group()[len(sign) :] if separator else match.group()
        yield (unit, number), raw


def compare_visual(page, observed):
    """Count literal amount occurrences. Do not infer row or clause equivalence."""
    from collections import Counter

    expected = [(i, k, s) for i, _, _, v in sources(page) for k, s in amounts(v)]
    seen = Counter()
    for token in observed:
        if not MONEY.fullmatch(token.strip()):
            raise ValueError("Expected a monetary value or percentage")
        seen[next(amounts(token.strip()))[0]] += 1
    missing = []
    for i, key, raw in expected:
        if seen[key]:
            seen[key] -= 1
        else:
            missing.append(dict(blockIndex=i, value=raw))
    extra = [dict(unit=k[0], value=str(k[1]), count=n) for k, n in seen.items() if n]
    state = (
        "discrepancy"
        if missing or extra
        else ("values_match" if expected else "no_values")
    )
    return {
        "state": state,
        "unconfirmedExtracted": missing,
        "imageOnly": extra,
        "compared": len(expected),
        "meaningVerified": False,
    }


def occurrence_count(source, quote):
    # Avoid validating "$1" inside "$100", or "5%" inside "15%".
    if not quote.strip():
        return 0
    pattern = re.escape(quote)
    if quote[0].isalnum():
        pattern = r"(?<!\w)" + pattern
    if quote[-1].isalnum():
        pattern += r"(?!\w)"
    if quote[-1].isdigit():
        pattern += r"(?![.,]\d)"
    if quote[0].isdigit():
        pattern = r"(?<!\d[.,])" + pattern
    # A citation must not silently remove a financial sign or part of a value.
    spans = [(m.start(), m.end()) for m in MONEY.finditer(source)]
    return sum(
        1
        for match in re.finditer(pattern, source)
        if not any(lo < match.start() < hi or lo < match.end() < hi for lo, hi in spans)
    )


def contains_exact(source, quote):
    return occurrence_count(source, quote) > 0


def inspect_page(page, terms, headings, refs):
    for index, block in enumerate(page["blocks"]):
        if block["type"] == "text":
            rows = block["text"].splitlines()
        elif block["type"] == "table":
            rows = [" | ".join(v or "" for v in row) for row in block["rows"]]
        else:
            continue
        for line in rows:
            anchor = dict(pageNo=page["pageNo"], blockIndex=index)
            header = HEADING.match(line)
            # A leading reference such as "Section 7 applies" is not a definition.
            heading = header and not re.match(
                r"\s+(?:applies|governs|provides|requires|shall|of|states|is|will|does|must|may)\b",
                line[header.end() :],
                re.I,
            )
            if heading and (header[1] or header[2][0].isdigit()):
                headings.add(((header[1] or "section").lower(), header[2].lower()))
            for ref in REFERENCE.finditer(line):
                if heading and ref.start() == len(line) - len(line.lstrip()):
                    continue
                refs.append(
                    (
                        (ref[1].lower(), ref[2].lower()),
                        dict(**anchor, reference=ref.group()),
                    )
                )
            # Flag near-identical propositions differing by explicit negation.
            for sentence in re.split(r"(?<=[.!?])\s+", line):
                proposition = re.sub(
                    r"^\s*(?:(?:section|clause)\s+)?\d+(?:\.\d+)*[.:]?\s+",
                    "",
                    sentence.lower(),
                )
                if re.search(r"\b(?:will|is|are|may|must|shall|can)\b", proposition):
                    positive = re.sub(r"\bnot\s+", "", proposition)
                    key = "negative" if proposition != positive else "affirmative"
                    normalized = " ".join(positive.strip(". ").split())
                    if 3 <= len(normalized.split()) <= 40:
                        terms[normalized].setdefault(key, dict(**anchor, value=key))
            matches = list(TERM.finditer(line))
            for j, t in enumerate(matches):
                after = line[
                    t.end() : matches[j + 1].start() if j + 1 < len(matches) else None
                ]
                before = line[max(0, t.start() - 16) : t.start()]
                values = [(key, value) for key, value in amounts(after)]
                values.extend((v.lower(), v) for v in DURATION.findall(after))
                if re.search(r"\bno\s+$", before, re.I) or re.match(
                    r"\s*(?:is )?(?:waived|does not apply|not charged)", after, re.I
                ):
                    values.append(("waived", "waived or absent"))
                if len(values) == 1:
                    key, value = values[0]
                    term = t.group().lower().replace("late payment fee", "late fee")
                    terms[term].setdefault(key, dict(**anchor, value=value))


def audit(name, citations, forced, expected=None):
    terms = defaultdict(dict)
    headings = set()
    refs = []
    pages_ok = []
    failed = []
    missing = []
    flagged = []
    monetary = []
    findings = [False] * len(citations)
    with storage.snapshot(name, expected) as (digest, data):
        total = int(storage.execute(data, "count", 1, 0))
        for n in range(1, total + 1):
            entry = storage.cached(digest, n, n in forced)
            if not entry:
                missing.append(n)
                continue
            _, body = entry
            if body["status"] != "success":
                failed.append(n)
                continue
            pages_ok.append(n)
            if body["quality"]["requiresReview"]:
                flagged.append(n)
            if any(MONEY.search(v) for _, _, _, v in sources(body)):
                monetary.append(n)
            inspect_page(body, terms, headings, refs)
            for j, c in enumerate(citations):
                if c.pageNo == n:
                    findings[j] = any(
                        i == c.blockIndex and contains_exact(v, c.quote)
                        for i, _, _, v in sources(body)
                    )
    unresolved = [v for k, v in refs if k not in headings]
    conflicts = [
        {"term": k, "alternatives": list(v.values())}
        for k, v in terms.items()
        if len(v) > 1
    ]
    complete = not (failed or missing)
    return {
        "documentHash": digest,
        "pageCount": total,
        "reviewablePages": pages_ok,
        "coverageComplete": complete,
        "coverageNotice": "All pages extracted. Accuracy not established."
        if complete
        else "Incomplete extraction. Do not issue a complete review.",
        "failedPages": failed,
        "missingPages": missing,
        "qualityReviewPages": flagged,
        "amountReviewPages": monetary,
        "citationChecks": findings,
        "possibleContradictions": conflicts,
        "unresolvedReferences": unresolved,
        "manualReviewRequired": bool(
            not complete
            or flagged
            or monetary
            or conflicts
            or unresolved
            or not all(findings)
        ),
    }
