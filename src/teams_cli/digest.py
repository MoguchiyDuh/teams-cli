"""Turn watch changes into a Telegram report: plain render, opencode summary, delivery."""

import asyncio
import html
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from .calendar import local_stamp
from .transport import transport

TG_LIMIT = 4000
TG_API = "https://api.telegram.org"

KIND_LABELS = {
    "assignment_new": "New assignment",
    "assignment_changed": "Assignment updated",
    "assignment_removed": "Assignment removed",
    "grade": "Graded / returned",
    "post_new": "New post",
    "reply_new": "New reply",
    "post_edited": "Post edited",
    "post_deleted": "Post deleted",
    "meeting_new": "New meeting",
    "meeting_changed": "Meeting changed",
    "meeting_cancelled": "Meeting cancelled",
    "meeting_removed": "Meeting removed",
    "mail_new": "New email",
}
KIND_ORDER = list(KIND_LABELS)

AGENT_PROMPT = """You write a daily digest of school/university updates for one student.
You never use tools. You reply with the final digest text only."""

DIGEST_PROMPT = """The attached JSON lists everything that changed since the previous report
in the student's Microsoft Teams subjects and Outlook mailbox.

Write a concise daily digest in English for a Telegram message.

Rules:
- Output Telegram HTML only. Allowed tags: <b>, <i>, <u>, <s>, <code>, <pre>, <a href="...">.
  No Markdown, no other tags, escape &, < and > in text as &amp; &lt; &gt;.
- First line: <b>{title}</b>
- Group by subject (use the subject name as a bold heading); put emails in a final "Mail" group.
- Mention EVERY item; do not drop anything. Keep each item to 1-3 short lines.
- Put deadlines (due dates) and grades/points first within a subject and make them stand out.
- For edits, say briefly what changed (old -> new) instead of repeating the full text.
- For deleted posts, say whose post was deleted and give a short snippet of what it said.
- "subject" "Mail" items are emails: sender, title and the gist of the body.
- For "pdf" entries with status "found", list the student's own values as "Column: value"
  pairs using the header; for "not_found" say the student ID was not in the file.
- Summarize long posts and emails to their actionable essence (what, when, what to do).
- Include links (webUrl) only for assignments.
- No preamble, no closing remarks.
"""


def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=False)


def short(text: Any, size: int = 300) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= size else value[: size - 1] + "…"


def when(value: Any) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    return local_stamp({"dateTime": raw.rstrip("Z")[:19], "timeZone": "UTC"})


def pdf_lines(files: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for f in files or []:
        name = esc(f.get("name"))
        pdf = f.get("pdf")
        if not isinstance(pdf, dict):
            out.append(f"  📎 {name}")
            continue
        status = pdf.get("status")
        if status != "found":
            reason = {"not_found": "your ID not found", "no_text": "no text layer (scan?)",
                      "too_large": "too large", "unavailable": "pdfplumber not installed",
                      "download_failed": "download failed"}.get(str(status), str(status))
            out.append(f"  📎 {name} — {esc(reason)}")
            continue
        out.append(f"  📎 {name} — your rows:")
        for table in pdf.get("tables") or []:
            header = table.get("header") or []
            for row in table.get("rows") or []:
                if header and len(header) == len(row):
                    pairs = [f"{h}: {v}" for h, v in zip(header, row, strict=True) if v]
                    out.append("    " + esc("; ".join(pairs)))
                else:
                    out.append("    " + esc(" | ".join(row)))
        for line in pdf.get("lines") or []:
            if line.get("header"):
                out.append("    " + esc(line["header"]))
            out.append("    " + esc(line.get("line")))
    return out


def item_lines(c: dict[str, Any]) -> list[str]:
    kind = c["kind"]
    label = KIND_LABELS.get(kind, kind)
    lines: list[str] = []
    if kind.startswith("assignment") or kind == "grade":
        head = f"• <b>{esc(label)}</b>: {esc(c.get('name'))}"
        if c.get("due"):
            head += f" — due {esc(when(c['due']))}"
        lines.append(head)
        for field, (old, new) in (c.get("fields") or {}).items():
            if field in ("due", "closes"):
                old, new = when(old) or old, when(new) or new
            lines.append(f"  {esc(field)}: {esc(short(old, 120))} → {esc(short(new, 200))}")
        if kind == "assignment_new" and c.get("instructions"):
            lines.append("  " + esc(short(c["instructions"], 400)))
        if kind == "grade":
            pts = c.get("points")
            if pts is not None:
                mx = c.get("maxPoints")
                lines.append(f"  points: <b>{esc(pts)}{'/' + esc(mx) if mx is not None else ''}</b>")
            if c.get("feedback"):
                lines.append("  feedback: " + esc(short(c["feedback"], 400)))
            if c.get("status"):
                lines.append(f"  status: {esc(c['status'])}")
        if c.get("webUrl") and kind != "assignment_removed":
            lines.append(f"  <a href=\"{html.escape(str(c['webUrl']))}\">open</a>")
    elif kind.startswith("post") or kind == "reply_new":
        where = esc(c.get("channel"))
        who = esc(c.get("author"))
        title = f" «{esc(c['title'])}»" if c.get("title") else ""
        lines.append(f"• <b>{esc(label)}</b> in #{where} by {who}{title}")
        if c.get("replyTo"):
            lines.append(f"  ↳ re: {esc(short(c['replyTo'], 80))}")
        if kind == "post_edited":
            lines.append(f"  before: {esc(short(c.get('old'), 300))}")
            lines.append(f"  after:  {esc(short(c.get('text'), 500))}")
        elif kind == "post_deleted":
            lines.append(f"  was: {esc(short(c.get('old'), 300))}")
        else:
            lines.append("  " + esc(short(c.get("text"), 600)))
        lines.extend(pdf_lines(c.get("files") or []))
    elif kind.startswith("meeting"):
        lines.append(f"• <b>{esc(label)}</b>: {esc(c.get('name'))} — {esc(when(c.get('start')))}")
        for field, (old, new) in (c.get("fields") or {}).items():
            if field in ("start", "end"):
                old, new = when(old), when(new)
            lines.append(f"  {esc(field)}: {esc(short(old, 80))} → {esc(short(new, 80))}")
    elif kind == "mail_new":
        lines.append(f"• <b>{esc(c.get('name'))}</b> — {esc(c.get('from'))}, {esc(when(c.get('received')))}")
        lines.append("  " + esc(short(c.get("text"), 500)))
        lines.extend(pdf_lines(c.get("files") or []))
    else:
        lines.append(f"• {esc(label)}: {esc(json.dumps(c, ensure_ascii=False)[:300])}")
    return lines


def render_plain(changes: list[dict[str, Any]], title: str,
                 errors: list[str] | None = None) -> str:
    groups: dict[str, list[dict[str, Any]]] = {}
    for c in changes:
        groups.setdefault(str(c.get("subject") or "Other"), []).append(c)
    out = [f"<b>{esc(title)}</b>"]
    for subject in sorted(groups, key=lambda s: (s == "Mail", s.lower())):
        out.append("")
        out.append(f"<b>{esc(subject)}</b>")
        rows = sorted(groups[subject], key=lambda c: KIND_ORDER.index(c["kind"])
                      if c["kind"] in KIND_ORDER else 99)
        for c in rows:
            out.extend(item_lines(c))
    if errors:
        out.append("")
        out.append("<i>Some sources failed: " + esc("; ".join(errors)[:600]) + "</i>")
    return "\n".join(out)


def llm_payload(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    slim: list[dict[str, Any]] = []
    for c in changes:
        item = {k: v for k, v in c.items() if v not in (None, "", [], {})}
        for key in ("due", "start", "end", "received", "time"):
            if key in item:
                item[key] = when(item[key])
        if isinstance(item.get("fields"), dict):
            item["fields"] = {
                k: ({"old": when(o) or o, "new": when(n) or n}
                    if k in ("due", "closes", "start", "end") else {"old": o, "new": n})
                for k, (o, n) in item["fields"].items()}
        slim.append(item)
    return slim


def opencode_text(stdout: str) -> str:
    parts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error":
            err = event.get("error")
            detail = (f"{err.get('type', '')}: {err.get('message', '')}".strip(": ")
                      if isinstance(err, dict) else str(err or event))
            raise RuntimeError(f"opencode error: {detail[:300]}")
        part = event.get("part")
        if event.get("type") == "text" and isinstance(part, dict):
            parts.append(str(part.get("text") or ""))
    return "".join(parts).strip()


def agent_file(model: str) -> str:
    return ("---\n"
            "description: Writes the teams-cli daily digest\n"
            "mode: primary\n"
            "hidden: true\n"
            f"model: {model}\n"
            "permissions:\n"
            "  - action: \"*\"\n"
            "    resource: \"*\"\n"
            "    effect: deny\n"
            "---\n\n" + AGENT_PROMPT + "\n")


async def summarize(changes: list[dict[str, Any]], title: str, llm: dict[str, Any]) -> str:
    command = [str(x) for x in llm.get("command") or ["opencode", "run"]]
    exe = shutil.which(command[0]) or command[0]
    model = str(llm.get("model") or "")
    if not model:
        raise RuntimeError("llm.model is not set")
    work = Path(tempfile.mkdtemp(prefix="teams-watch-"))
    try:
        agents = work / ".opencode" / "agents"
        agents.mkdir(parents=True)
        (agents / "teams-digest.md").write_text(agent_file(model), encoding="utf-8")
        data = work / "changes.json"
        data.write_text(json.dumps(llm_payload(changes), ensure_ascii=False, indent=1),
                        encoding="utf-8")
        data.chmod(0o600)
        argv = [exe, *command[1:], "--model", model, "--agent", "teams-digest", "--archived",
                "--format", "json", "--title", "teams-cli digest", "--file", str(data),
                DIGEST_PROMPT.format(title=title)]
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=work, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "NO_COLOR": "1"},
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), float(llm.get("timeout") or 300))
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("opencode timed out") from None
        if proc.returncode != 0:
            opencode_text(out.decode(errors="replace"))  # raises with the reported error, if any
            raise RuntimeError(f"opencode exited {proc.returncode}: "
                               f"{err.decode(errors='replace').strip()[-300:]}")
        text = opencode_text(out.decode(errors="replace"))
        if not text:
            raise RuntimeError("opencode returned no text")
        return strip_fences(text)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def strip_fences(text: str) -> str:
    value = text.strip()
    while value.startswith(("---", "***")):
        value = value.split("\n", 1)[1].lstrip() if "\n" in value else ""
    if value.startswith("```"):
        value = value.split("\n", 1)[1] if "\n" in value else ""
        if value.rstrip().endswith("```"):
            value = value.rstrip()[:-3]
    return value.strip()


def split_message(text: str, limit: int = TG_LIMIT) -> list[str]:
    chunks: list[str] = []
    current = ""
    for block in text.split("\n"):
        candidate = f"{current}\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(block) > limit:
            chunks.append(block[:limit])
            block = block[limit:]
        current = block
    if current.strip():
        chunks.append(current)
    return chunks


def html_to_text(text: str) -> str:
    from .teams import strip_html

    return html.unescape(strip_html(text.replace("\n", "<br>")))


async def tg_post(token: str, method: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    url = f"{TG_API}/bot{token}/{method}"
    for attempt in range(4):
        try:
            response = await transport().request(
                "POST", url, headers={"Content-Type": "application/json"},
                content=json.dumps(payload).encode())
        except (httpx.TransportError, httpx.TimeoutException) as error:
            if attempt == 3:
                raise RuntimeError(f"telegram network error: {type(error).__name__}") from None
            await asyncio.sleep(2 * (attempt + 1))
            continue
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code == 429:
            retry = int(((body.get("parameters") or {}).get("retry_after")) or 5)
            await asyncio.sleep(min(retry, 60))
            continue
        return response.status_code, body if isinstance(body, dict) else {}
    raise RuntimeError("telegram rate limited")


async def send_telegram(token: str, chat_id: str, text: str) -> int:
    sent = 0
    for chunk in split_message(text):
        st, body = await tg_post(token, "sendMessage", {
            "chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        })
        if st == 400:
            print(f"telegram rejected HTML ({body.get('description', '')}); sending as text",
                  file=sys.stderr)
            st, body = await tg_post(token, "sendMessage", {
                "chat_id": chat_id, "text": html_to_text(chunk)[:4096],
                "link_preview_options": {"is_disabled": True},
            })
        if st != 200 or not body.get("ok"):
            raise RuntimeError(f"telegram send failed: {st} {str(body.get('description', ''))[:200]}")
        sent += 1
    return sent
