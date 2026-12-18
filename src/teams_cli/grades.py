"""Extract only the current student's rows from grade-report PDFs.

Classmates' rows never leave this module: callers get the table header plus the
rows (or text lines) that contain one of the configured student identifiers.
"""

import io
import re
from typing import Any

MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PAGES = 80
MAX_HITS = 40
LONG_NUMBER = re.compile(r"\d{4,}")


def id_pattern(ids: list[str]) -> re.Pattern[str] | None:
    parts = [re.escape(" ".join(i.split())) for i in ids if i and i.strip()]
    if not parts:
        return None
    body = "|".join(p.replace(r"\ ", r"\s+") for p in parts)
    return re.compile(rf"(?<![0-9A-Za-z])(?:{body})(?![0-9A-Za-z])", re.IGNORECASE)


def clean_cell(value: Any) -> str:
    return " ".join(str(value or "").split())


def is_header_line(line: str, pattern: re.Pattern[str]) -> bool:
    return bool(line.strip()) and not pattern.search(line) and not LONG_NUMBER.search(line)


def filter_pages(pages: list[dict[str, Any]], ids: list[str]) -> dict[str, Any]:
    """pages: [{"text": str, "tables": [[[cell, ...], ...], ...]}, ...]"""
    pattern = id_pattern(ids)
    if pattern is None:
        return {"status": "no_student_id"}
    has_text = False
    tables: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    headers_by_width: dict[int, list[str]] = {}
    for number, page in enumerate(pages, 1):
        text = str(page.get("text") or "")
        if text.strip():
            has_text = True
        table_hit = False
        for raw in page.get("tables") or []:
            rows = [[clean_cell(c) for c in r] for r in raw if r]
            rows = [r for r in rows if any(r)]
            if not rows:
                continue
            hits = [r for r in rows if any(pattern.search(c) for c in r)]
            first = rows[0]
            if first not in hits and not any(LONG_NUMBER.search(c) for c in first):
                headers_by_width[len(first)] = first
            if not hits:
                continue
            table_hit = True
            header = headers_by_width.get(len(hits[0]), [])
            tables.append({"page": number, "header": header, "rows": hits[:MAX_HITS]})
        if table_hit:
            continue
        page_lines = [clean_cell(x) for x in text.splitlines()]
        for index, line in enumerate(page_lines):
            if not pattern.search(line):
                continue
            header = ""
            for back in range(index - 1, max(index - 40, -1), -1):
                if is_header_line(page_lines[back], pattern):
                    header = page_lines[back]
                    break
            lines.append({"page": number, "header": header, "line": line})
            if len(lines) >= MAX_HITS:
                break
    if not has_text and not tables:
        return {"status": "no_text"}
    if not tables and not lines:
        return {"status": "not_found"}
    title = ""
    for raw_line in str(pages[0].get("text") or "").splitlines() if pages else []:
        if is_header_line(clean_cell(raw_line), pattern):
            title = clean_cell(raw_line)[:160]
            break
    return {"status": "found", "title": title, "tables": tables, "lines": lines}


def extract_pdf(data: bytes, ids: list[str]) -> dict[str, Any]:
    if len(data) > MAX_PDF_BYTES:
        return {"status": "too_large"}
    try:
        import pdfplumber
    except ImportError:
        return {"status": "unavailable",
                "error": "pdfplumber missing; install teams-cli[watch]"}
    pages: list[dict[str, Any]] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page in pdf.pages[:MAX_PAGES]:
                pages.append({"text": page.extract_text() or "",
                              "tables": page.extract_tables() or []})
    except Exception as error:  # noqa: BLE001 - any parser failure is reported, not fatal
        return {"status": "error", "error": f"{type(error).__name__}: {error}"[:200]}
    return filter_pages(pages, ids)


def is_pdf(name: str, data: bytes | None = None) -> bool:
    if data is not None and data[:5] == b"%PDF-":
        return True
    return name.lower().endswith(".pdf")
