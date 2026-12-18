"""teams watch: daily digest of changes in your current subjects and Outlook mail.

Each run snapshots the configured subjects (channel posts, assignments, grades),
subject meetings and new mail, diffs against the saved state, optionally
summarizes the diff with `opencode run`, and sends it to Telegram. Nothing is
sent when nothing changed. State is committed only after a successful send.
"""

import argparse
import base64
import contextlib
import fcntl
import hashlib
import html
import io
import json
import os
import re
import sys
import tempfile
import tomllib
import urllib.parse
from collections.abc import Awaitable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import core
from .calendar import GRAPH_UTC, calendar_window
from .core import (
    GRAPH_BASE,
    RECURSIVE_LIMIT,
    SCOPE_GRAPH,
    chatsvc,
    die,
    fetch_to,
    fold,
    graph_all,
    graph_page,
    quote_segment,
    token,
    trusted_service_link,
)
from .digest import render_plain, send_telegram, summarize
from .education import (
    assignment_detail,
    edu_classes,
    edu_page,
    own_submission,
    resource_rows,
)
from .grades import MAX_PDF_BYTES, extract_pdf, is_pdf
from .mail import (
    MAIL_DETAIL_SELECT,
    legacy_address,
    message_attachments,
    resolve_folder,
)
from .meetings import online_join
from .teams import message_page, message_url, msg_sender, strip_html

STATE_VERSION = 1
TOKEN_ENV = "TEAMS_WATCH_TG_TOKEN"
CONFIG_ENV = "TEAMS_WATCH_CONFIG"
MAX_TEXT = 4000
MAX_CHANNEL_MESSAGES = 2000
MAIL_KEEP_DAYS = 30
MEETING_SELECT = ("id,subject,start,end,isAllDay,location,organizer,onlineMeeting,"
                  "onlineMeetingUrl,isOnlineMeeting,isCancelled,seriesMasterId,type,"
                  "createdDateTime,lastModifiedDateTime,webLink")
SYSTEM_CONTENT = ("<addmember", "<deletemember", "<subscription", "<topicupdate",
                  "<historydisclosedupdate", "<pictureupdate", "<joiningenabledupdate")
SYSTEM_TYPES = ("ThreadActivity/", "Event/", "Control/")

TEMPLATE = """\
# teams-cli watch configuration — see README, section "Daily digest".

# Your student ID exactly as it appears in grade reports (PDF). A list is allowed,
# e.g. ["123456", "Ivanov Ivan"]. Only PDF rows containing one of these are kept;
# classmates' rows never leave this machine.
student_id = ""

# Your current subjects: team names (or a unique part of them), as shown by `teams teams`.
# All channels, assignments and grades of each team are watched; calendar meetings
# are matched when scheduled in the team or when their title contains the name.
subjects = [
    "Linear Algebra",
]

# How many days back channel posts are re-checked for edits and deletions.
post_window_days = 7
# How many days ahead the calendar is checked for subject meetings.
meeting_days = 14

[telegram]
# Bot token: set TEAMS_WATCH_TG_TOKEN (preferred, e.g. via the systemd EnvironmentFile)
# or uncomment token below (this file is created with mode 600).
chat_id = ""
# token = ""

[llm]
# Summarize the changes with `opencode run`. Empty model = send the plain report.
enabled = true
model = ""            # e.g. "anthropic/claude-haiku-4-5"
# command = ["opencode", "run"]
timeout = 300

[mail]
enabled = true
folders = ["inbox"]
exclude_senders = ["noreply@email.teams.microsoft.com"]
unread_only = false
max_chars = 3000
"""


# ---------------------------------------------------------------- config / state

def config_path() -> Path:
    env = os.environ.get(CONFIG_ENV, "").strip()
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    return Path(base) / "teams-cli" / "watch.toml"


def state_path() -> Path:
    return core.STATE_DIR / "watch-state.json"


def str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, list):
        die(f"expected a list, got {type(value).__name__}")
    return [str(x).strip() for x in value if str(x).strip()]


def normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    if "subject" in raw:
        die("[[subject]] blocks are no longer supported — use subjects = [\"Name 1\", \"Name 2\"] "
            "near the top of the config (before [telegram])")
    subjects = [{"team": name, "name": "", "channels": [], "class": "", "keywords": [name]}
                for name in dict.fromkeys(str_list(raw.get("subjects")))]
    tg = raw.get("telegram") if isinstance(raw.get("telegram"), dict) else {}
    llm = raw.get("llm") if isinstance(raw.get("llm"), dict) else {}
    mail = raw.get("mail") if isinstance(raw.get("mail"), dict) else {}
    cfg = {
        "student_ids": str_list(raw.get("student_id")),
        "post_window_days": max(1, int(raw.get("post_window_days") or 7)),
        "meeting_days": max(1, int(raw.get("meeting_days") or 14)),
        "telegram": {"chat_id": str(tg.get("chat_id") or "").strip(),
                     "token": str(tg.get("token") or "").strip()},
        "llm": {"enabled": bool(llm.get("enabled", True)),
                "model": str(llm.get("model") or "").strip(),
                "command": str_list(llm.get("command")) or ["opencode", "run"],
                "timeout": int(llm.get("timeout") or 300)},
        "mail": {"enabled": bool(mail.get("enabled", True)),
                 "folders": str_list(mail.get("folders")) or ["inbox"],
                 "exclude_senders": [fold(x) for x in str_list(mail.get("exclude_senders"))],
                 "unread_only": bool(mail.get("unread_only", False)),
                 "max_chars": int(mail.get("max_chars") or 3000)},
        "subjects": subjects,
    }
    if not subjects and not cfg["mail"]["enabled"]:
        die("watch config has no subjects and mail is disabled — nothing to watch")
    return cfg


def load_config(path: Path | None = None) -> dict[str, Any]:
    p = path or config_path()
    if not p.exists():
        die(f"no watch config at {p} — run: teams watch init")
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        die(f"invalid watch config {p}: {error}")
    return normalize_config(raw)


def telegram_token(cfg: dict[str, Any]) -> str:
    return os.environ.get(TOKEN_ENV, "").strip() or cfg["telegram"]["token"]


def load_state() -> dict[str, Any] | None:
    p = state_path()
    if not p.exists():
        return None
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        die(f"corrupt watch state {p} — delete it or run: teams watch init")
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return None
    return state


def write_private(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    temp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp, p)
        p.chmod(0o600)
    finally:
        temp.unlink(missing_ok=True)


def save_state(state: dict[str, Any]) -> None:
    write_private(state_path(), json.dumps(state, ensure_ascii=False, indent=1))


@contextlib.contextmanager
def run_lock() -> Iterator[None]:
    core.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(core.STATE_DIR / "watch.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            die("another `teams watch` run is in progress")
        yield


# ---------------------------------------------------------------- helpers

async def guard[T](errors: list[str], label: str, op: Awaitable[T]) -> T | None:
    """Run one collector; record a failure instead of aborting the whole run."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            return await op
    except SystemExit:
        lines = [x for x in buf.getvalue().splitlines() if x.strip()]
        detail = lines[-1].removeprefix("error: ") if lines else "failed"
        errors.append(f"{label}: {detail}")
    except Exception as error:  # noqa: BLE001 - one broken source must not stop the digest
        errors.append(f"{label}: {type(error).__name__}: {error}"[:300])
    finally:
        leftover = buf.getvalue()
        if leftover:
            sys.stderr.write(leftover)
    return None


def digest_hash(*parts: Any) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def iso_ms(value: str) -> int:
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return 0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return int(stamp.timestamp() * 1000)


def iso(stamp: datetime) -> str:
    return stamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_of(content: Any) -> str:
    return html.unescape(strip_html(str(content or "")))[:MAX_TEXT]


def fields_diff(old: dict[str, Any], new: dict[str, Any],
                keys: dict[str, str]) -> dict[str, tuple[Any, Any]]:
    out: dict[str, tuple[Any, Any]] = {}
    for key, label in keys.items():
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        if isinstance(a, list) or isinstance(b, list):
            a, b = ", ".join(a or []) or "—", ", ".join(b or []) or "—"
        out[label] = (a if a not in (None, "") else "—", b if b not in (None, "") else "—")
    return out


# ---------------------------------------------------------------- subjects

def match_class(team: dict[str, Any], classes: list[dict[str, Any]]) -> str:
    tid = str(team.get("id") or "")
    for c in classes:
        if str(c.get("id") or "") == tid:
            return tid
    name = fold(str(team.get("displayName") or ""))
    for c in classes:
        if name and fold(str(c.get("name") or c.get("displayName") or "")) == name:
            return str(c.get("id") or "")
    return ""


async def resolve_subjects(a: dict[str, Any], cfg: dict[str, Any],
                           errors: list[str]) -> list[dict[str, Any]]:
    if not cfg["subjects"]:
        return []
    teams = await graph_all(a, "/me/joinedTeams")
    classes = await guard(errors, "education classes", edu_classes(a)) or []
    out: list[dict[str, Any]] = []
    for s in cfg["subjects"]:
        sel = s["team"]
        exact = [t for t in teams if t.get("id") == sel]
        full = [t for t in teams if fold(sel) == fold(str(t.get("displayName") or ""))]
        hits = exact or full or [t for t in teams if fold(sel) in fold(str(t.get("displayName") or ""))]
        if not hits:
            errors.append(f"subject {sel!r}: team not found")
            continue
        if len(hits) > 1:
            names = ", ".join(str(t.get("displayName") or t.get("id")) for t in hits)
            errors.append(f"subject {sel!r}: matches several teams ({names})")
            continue
        team = hits[0]
        out.append({
            "id": str(team["id"]),
            "name": s["name"] or str(team.get("displayName") or sel),
            "classId": s["class"] or match_class(team, classes),
            "channels": s["channels"],
            "keywords": s["keywords"],
            "channelIds": [],
        })
    return out


async def subject_channels(a: dict[str, Any], subject: dict[str, Any]) -> list[dict[str, str]]:
    rows = await graph_all(a, f"/teams/{quote_segment(subject['id'])}/channels")
    out = [{"id": str(c.get("id") or ""), "name": str(c.get("displayName") or "")}
           for c in rows if c.get("id")]
    wanted = subject["channels"]
    if wanted:
        out = [c for c in out if any(w == c["id"] or fold(w) in fold(c["name"]) for w in wanted)]
    return out


# ---------------------------------------------------------------- channel posts

def msg_ts(m: dict[str, Any]) -> int:
    mid = str(m.get("id") or "")
    if mid.isdigit():
        return int(mid)
    return iso_ms(str(m.get("originalarrivaltime") or m.get("composetime") or ""))


def is_system(m: dict[str, Any]) -> bool:
    kind = str(m.get("messagetype") or "")
    content = str(m.get("content") or "").lstrip()
    return kind.startswith(SYSTEM_TYPES) or content.startswith(SYSTEM_CONTENT)


def root_id(m: dict[str, Any]) -> str:
    for key in ("rootMessageId", "parentMessageId"):
        value = str(m.get(key) or "")
        if value:
            return value
    link = str(m.get("conversationLink") or m.get("conversationid") or "")
    match = re.search(r";messageid=(\d+)", link)
    return match.group(1) if match else ""


def msg_props(m: dict[str, Any]) -> dict[str, Any]:
    props = m.get("properties")
    return props if isinstance(props, dict) else {}


def msg_files(m: dict[str, Any]) -> list[dict[str, str]]:
    raw: Any = msg_props(m).get("files")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = []
    out: list[dict[str, str]] = []
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict):
            continue
        info = f.get("fileInfo") if isinstance(f.get("fileInfo"), dict) else {}
        url = str(info.get("fileUrl") or f.get("objectUrl") or info.get("shareUrl") or "")
        name = str(f.get("fileName") or f.get("title") or url.rsplit("/", 1)[-1] or "file")
        out.append({"name": name, "url": url})
    return out


def message_record(m: dict[str, Any]) -> dict[str, Any]:
    props = msg_props(m)
    title = text_of(props.get("subject"))[:300]
    text = text_of(m.get("content"))
    files = msg_files(m)
    deleted = bool(props.get("deletetime"))
    mid = str(m.get("id") or "")
    root = root_id(m)
    return {
        "ts": msg_ts(m),
        "author": msg_sender(m),
        "title": title,
        "text": text,
        "files": files,
        "root": "" if root == mid else root,
        "deleted": deleted,
        "h": digest_hash(title, text, [f["url"] or f["name"] for f in files]),
    }


async def channel_messages(a: dict[str, Any], channel_id: str,
                           since_ms: int) -> tuple[list[dict[str, Any]], int]:
    """Messages with arrival >= since_ms, plus the oldest timestamp covered completely."""
    base = message_url(a, channel_id)
    url = f"{base}?view=msnp24Equivalent|supportsMessageProperties&pageSize=50&startTime=1"
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    covered = since_ms
    next_url: str | None = url
    while next_url:
        if next_url != url:
            next_url = trusted_service_link(next_url, url, "/api/chatsvc/")
        if next_url in seen:
            break
        seen.add(next_url)
        j = await chatsvc(a, next_url)
        page = message_page(j)
        rows.extend(page)
        stamps = [msg_ts(m) for m in page if msg_ts(m)]
        if not page or (stamps and min(stamps) < since_ms):
            break
        if len(rows) >= MAX_CHANNEL_MESSAGES:
            covered = min(stamps) if stamps else since_ms
            break
        link = (j.get("_metadata") or {}).get("backwardLink")
        next_url = link if isinstance(link, str) and link else None
    return [m for m in rows if msg_ts(m) >= covered], covered


def reply_context(root: str, *maps: dict[str, Any]) -> str:
    for records in maps:
        rec = records.get(root)
        if rec:
            return rec.get("title") or rec.get("text", "")[:120]
    return ""


def diff_channel(subject: str, channel: str, old: dict[str, Any], new: dict[str, Any],
                 covered: int) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    base = {"subject": subject, "channel": channel}
    for mid, rec in sorted(new.items(), key=lambda x: x[1]["ts"]):
        prev = old.get(mid)
        common = {**base, "author": rec["author"], "title": rec["title"], "time": rec["ts"]}
        if rec["root"]:
            common["replyTo"] = reply_context(rec["root"], new, old)
        if prev is None:
            if rec["deleted"]:
                continue
            kind = "reply_new" if rec["root"] else "post_new"
            changes.append({"kind": kind, **common, "text": rec["text"],
                            "files": [dict(f) for f in rec["files"]]})
        elif rec["deleted"] and not prev.get("deleted"):
            changes.append({"kind": "post_deleted", **common, "old": prev.get("text", "")})
        elif not rec["deleted"] and rec["h"] != prev.get("h"):
            known = {f.get("url") or f.get("name") for f in prev.get("files") or []}
            added = [dict(f) for f in rec["files"] if (f["url"] or f["name"]) not in known]
            changes.append({"kind": "post_edited", **common, "old": prev.get("text", ""),
                            "text": rec["text"], "files": added})
    for mid, prev in old.items():
        if mid not in new and prev.get("ts", 0) >= covered and not prev.get("deleted"):
            changes.append({"kind": "post_deleted", **base, "author": prev.get("author", ""),
                            "title": prev.get("title", ""), "time": prev.get("ts"),
                            "old": prev.get("text", "")})
    for c in changes:
        stamp = c.pop("time", None)
        if isinstance(stamp, int) and stamp:
            c["time"] = iso(datetime.fromtimestamp(stamp / 1000, UTC))
    return changes


# ---------------------------------------------------------------- assignments

ASSIGNMENT_FIELDS = {"name": "title", "due": "due", "close": "closes", "status": "status",
                     "maxPoints": "max points", "resources": "resources",
                     "instructions": "instructions"}


def assignment_record(d: dict[str, Any]) -> dict[str, Any]:
    grading = d.get("grading") if isinstance(d.get("grading"), dict) else {}
    instructions = d.get("instructions") if isinstance(d.get("instructions"), dict) else {}
    rec = {
        "name": str(d.get("displayName") or ""),
        "due": d.get("dueDateTime") or "",
        "close": d.get("closeDateTime") or "",
        "status": str(d.get("status") or ""),
        "instructions": text_of(instructions.get("content")),
        "resources": sorted(r["name"] for r in resource_rows(d) if r["name"]),
        "maxPoints": grading.get("maxPoints"),
        "webUrl": str(d.get("webUrl") or ""),
    }
    rec["h"] = digest_hash({k: v for k, v in rec.items() if k != "webUrl"})
    return rec


def outcome_values(sub: dict[str, Any]) -> tuple[Any, str]:
    points: Any = None
    feedback: list[str] = []
    for o in sub.get("outcomes") or []:
        if not isinstance(o, dict):
            continue
        p = o.get("publishedPoints") or o.get("points")
        if isinstance(p, dict):
            p = p.get("points")
        if p is not None and points is None:
            points = p
        f = o.get("publishedFeedback") or o.get("feedback")
        if isinstance(f, dict):
            inner = f.get("text") if isinstance(f.get("text"), dict) else f.get("feedback")
            content = inner.get("content") if isinstance(inner, dict) else f.get("content")
            value = text_of(content)
            if value:
                feedback.append(value)
    return points, "\n".join(feedback)


async def class_assignments(a: dict[str, Any], class_id: str,
                            work: list[dict[str, Any]] | None,
                            errors: list[str], label: str) -> dict[str, dict[str, Any]] | None:
    """Assignment records keyed by id, or None when the class could not be read."""
    path = f"/classes/{quote_segment(class_id)}/assignments?$top=100&$expand=resources"
    local: list[str] = []
    rows = await guard(local, label, edu_page(a, path, None, f"class {class_id}"))
    if rows is not None:
        return {str(r.get("id")): assignment_record(r) for r in rows if r.get("id")}
    if work is None:
        errors.extend(local)
        return None
    out: dict[str, dict[str, Any]] = {}
    for w in work:
        if str(w.get("classId") or "") != class_id or not w.get("id"):
            continue
        detail = await guard(errors, f"{label}: {w.get('displayName', '')}",
                             assignment_detail(a, class_id, str(w["id"])))
        out[str(w["id"])] = assignment_record(detail) if detail else {"_failed": True}
    return out


def work_submissions(work: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for w in work or []:
        subs = w.get("submissions")
        if isinstance(subs, list) and subs and isinstance(subs[0], dict):
            out[str(w.get("id"))] = subs[0]
    return out


async def submission_records(a: dict[str, Any], class_id: str, ids: list[str],
                             subs: dict[str, dict[str, Any]], old: dict[str, Any],
                             errors: list[str], label: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for aid in ids:
        prev = old.get(aid)
        sub = subs.get(aid)
        if sub is None:
            if prev:
                out[aid] = prev
            continue
        status = str(sub.get("status") or "")
        returned = str(sub.get("returnedDateTime") or "")
        basic = [status, returned]
        if prev and prev.get("basic") == basic:
            out[aid] = prev
            continue
        rec: dict[str, Any] = {"basic": basic, "status": status, "returned": returned,
                               "points": None, "feedback": ""}
        if returned or status in ("returned", "reassigned"):
            full = await guard(errors, f"{label}: submission", own_submission(a, class_id, aid))
            if full is None:
                if prev:
                    out[aid] = prev
                continue
            rec["points"], rec["feedback"] = outcome_values(full)
        rec["h"] = digest_hash(rec["points"], rec["feedback"], returned)
        out[aid] = rec
    return out


def diff_assignments(subject: str, old: dict[str, Any], new: dict[str, Any],
                     old_subs: dict[str, Any] | None,
                     new_subs: dict[str, Any] | None) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    if old_subs is None or new_subs is None:
        old_subs, new_subs = {}, {}
    for aid, rec in new.items():
        prev = old.get(aid)
        base = {"subject": subject, "name": rec["name"], "due": rec["due"], "webUrl": rec["webUrl"]}
        if prev is None:
            changes.append({"kind": "assignment_new", **base, "instructions": rec["instructions"],
                            "resources": rec["resources"], "maxPoints": rec["maxPoints"]})
        elif rec["h"] != prev.get("h"):
            changes.append({"kind": "assignment_changed", **base,
                            "fields": fields_diff(prev, rec, ASSIGNMENT_FIELDS)})
        sub, prev_sub = new_subs.get(aid), old_subs.get(aid)
        graded = sub and (sub.get("returned") or sub.get("points") is not None
                          or sub.get("feedback"))
        if graded and (prev_sub is None or sub.get("h") != prev_sub.get("h")):
            changes.append({"kind": "grade", **base, "status": sub.get("status"),
                            "points": sub.get("points"), "maxPoints": rec["maxPoints"],
                            "feedback": sub.get("feedback")})
    for aid, prev in old.items():
        if aid not in new:
            changes.append({"kind": "assignment_removed", "subject": subject,
                            "name": prev.get("name", ""), "due": prev.get("due", "")})
    return changes


# ---------------------------------------------------------------- meetings

def meeting_record(e: dict[str, Any], subject_id: str) -> dict[str, Any]:
    location = e.get("location") if isinstance(e.get("location"), dict) else {}
    rec = {
        "subjectId": subject_id,
        "name": str(e.get("subject") or ""),
        "start": (e.get("start") or {}).get("dateTime") or "",
        "end": (e.get("end") or {}).get("dateTime") or "",
        "location": str(location.get("displayName") or ""),
        "cancelled": bool(e.get("isCancelled")),
        "series": str(e.get("seriesMasterId") or ""),
        "created": str(e.get("createdDateTime") or ""),
    }
    rec["h"] = digest_hash(rec["name"], rec["start"], rec["end"], rec["location"], rec["cancelled"])
    return rec


def meeting_subject(e: dict[str, Any], subjects: list[dict[str, Any]]) -> dict[str, Any] | None:
    join = urllib.parse.unquote(online_join(e)).lower()
    title = fold(str(e.get("subject") or ""))
    for s in subjects:
        if join and any(cid.lower() in join for cid in s["channelIds"]):
            return s
        if any(fold(k) in title for k in s["keywords"]):
            return s
    return None


async def subject_meetings(a: dict[str, Any], subjects: list[dict[str, Any]],
                           days: int) -> dict[str, dict[str, Any]]:
    qs = (f"{calendar_window(0, days)}&$top=100&$orderby=start/dateTime"
          f"&$select={urllib.parse.quote(MEETING_SELECT, safe=',')}")
    rows = await graph_page(a, f"/me/calendarView?{qs}", 2000, headers=GRAPH_UTC)
    out: dict[str, dict[str, Any]] = {}
    for e in rows:
        subject = meeting_subject(e, subjects)
        if subject and e.get("id"):
            out[str(e["id"])] = meeting_record(e, subject["id"])
    return out


def diff_meetings(old: dict[str, Any], new: dict[str, Any], names: dict[str, str],
                  last_run: str, now: datetime) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    since = iso_ms(last_run) if last_run else 0
    seen_series: set[str] = set()
    for eid, rec in sorted(new.items(), key=lambda x: x[1]["start"]):
        prev = old.get(eid)
        base = {"subject": names.get(rec["subjectId"], "Meetings"), "name": rec["name"],
                "start": rec["start"], "end": rec["end"], "location": rec["location"]}
        if prev is None:
            if rec["cancelled"] or iso_ms(rec["created"]) < since:
                continue
            if rec["series"]:
                if rec["series"] in seen_series:
                    continue
                seen_series.add(rec["series"])
                base["recurring"] = True
            changes.append({"kind": "meeting_new", **base})
        elif rec["h"] != prev.get("h"):
            if rec["cancelled"] and not prev.get("cancelled"):
                changes.append({"kind": "meeting_cancelled", **base})
            else:
                changes.append({"kind": "meeting_changed", **base, "fields": fields_diff(
                    prev, rec, {"name": "title", "start": "start", "end": "end",
                                "location": "location"})})
    horizon = iso_ms(iso(now))
    for eid, prev in old.items():
        if eid not in new and iso_ms(str(prev.get("start") or "")) > horizon \
                and not prev.get("cancelled") and prev.get("subjectId") in names:
            changes.append({"kind": "meeting_removed", "subject": names[prev["subjectId"]],
                            "name": prev.get("name", ""), "start": prev.get("start", "")})
    return changes


# ---------------------------------------------------------------- mail

def sender_text(m: dict[str, Any]) -> tuple[str, str]:
    who = legacy_address(m.get("from") or m.get("sender"))
    return who.get("Name", ""), who.get("Address", "")


async def mail_messages(a: dict[str, Any], folder_sel: str, since: str) -> list[dict[str, Any]]:
    folder = await resolve_folder(a, folder_sel)
    qs = urllib.parse.urlencode({
        "$top": "50", "$select": MAIL_DETAIL_SELECT, "$orderby": "receivedDateTime desc",
        "$filter": f"receivedDateTime ge {since}",
    })
    return await graph_page(a, f"/me/mailFolders/{quote_segment(str(folder['id']))}/messages?{qs}",
                            500, headers={"Prefer": 'outlook.body-content-type="text"'})


async def collect_mail(a: dict[str, Any], cfg: dict[str, Any], old: dict[str, Any] | None,
                       last_run: str, now: datetime, errors: list[str]
                       ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool]:
    mail_cfg = cfg["mail"]
    seen: dict[str, str] = dict((old or {}).get("seen") or {})
    start = (datetime.fromisoformat(last_run) - timedelta(days=1)
             if last_run and old is not None else now - timedelta(days=2))
    changes: list[dict[str, Any]] = []
    ok = False
    for folder in mail_cfg["folders"]:
        rows = await guard(errors, f"mail {folder}", mail_messages(a, folder, iso(start)))
        if rows is None:
            continue
        ok = True
        for m in rows:
            mid = str(m.get("id") or "")
            if not mid or mid in seen:
                continue
            seen[mid] = str(m.get("receivedDateTime") or iso(now))
            if old is None or m.get("isDraft"):
                continue
            name, address = sender_text(m)
            who = fold(f"{name} {address}")
            if any(x and x in who for x in mail_cfg["exclude_senders"]):
                continue
            if mail_cfg["unread_only"] and m.get("isRead"):
                continue
            body = text_of((m.get("body") or {}).get("content") or m.get("bodyPreview"))
            changes.append({
                "kind": "mail_new", "subject": "Mail", "folder": folder,
                "name": str(m.get("subject") or "(no subject)"),
                "from": f"{name} <{address}>" if name else address,
                "received": m.get("receivedDateTime") or "",
                "text": body[: mail_cfg["max_chars"]],
                "files": [], "_mid": mid, "_attachments": bool(m.get("hasAttachments")),
            })
    if not ok:
        return old, [], False
    cutoff = iso_ms(iso(now - timedelta(days=MAIL_KEEP_DAYS)))
    seen = {k: v for k, v in seen.items() if iso_ms(v) >= cutoff}
    return {"seen": seen}, changes, True


# ---------------------------------------------------------------- attachments

def share_token(url: str) -> str:
    safe = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    return "u!" + base64.urlsafe_b64encode(safe.encode()).decode().rstrip("=")


async def fetch_bytes(url: str, headers: dict[str, str]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="teams-watch-") as folder:
        out = Path(folder) / "file"
        await fetch_to(url, out, headers)
        if out.stat().st_size > MAX_PDF_BYTES:
            raise ValueError("file too large")
        return out.read_bytes()


async def share_bytes(a: dict[str, Any], url: str) -> bytes:
    headers = {"Authorization": f"Bearer {await token(a, 'graph', SCOPE_GRAPH)}"}
    return await fetch_bytes(f"{GRAPH_BASE}/shares/{share_token(url)}/driveItem/content", headers)


async def mail_attachment_bytes(a: dict[str, Any], mid: str, aid: str) -> bytes:
    headers = {"Authorization": f"Bearer {await token(a, 'graph', SCOPE_GRAPH)}"}
    url = (f"{GRAPH_BASE}/me/messages/{quote_segment(mid)}/attachments/"
           f"{quote_segment(aid)}/$value")
    return await fetch_bytes(url, headers)


async def enrich_files(a: dict[str, Any], changes: list[dict[str, Any]], ids: list[str]) -> None:
    for c in changes:
        mid = c.pop("_mid", "")
        if c.pop("_attachments", False) and mid:
            rows = await guard([], "mail attachments", message_attachments(a, mid)) or []
            for r in rows:
                kind = str(r.get("@odata.type") or "")
                if r.get("isInline") or kind.endswith(("referenceAttachment", "itemAttachment")):
                    continue
                c["files"].append({"name": str(r.get("name") or "attachment"),
                                   "_aid": str(r.get("id") or ""),
                                   "_size": int(r.get("size") or 0)})
        for f in c.get("files") or []:
            aid = f.pop("_aid", "")
            size = f.pop("_size", 0)
            url = f.pop("url", "")
            if not is_pdf(f["name"]):
                continue
            if size > MAX_PDF_BYTES:
                f["pdf"] = {"status": "too_large"}
                continue
            if aid:
                data = await guard([], f"pdf {f['name']}", mail_attachment_bytes(a, mid, aid))
            elif url:
                data = await guard([], f"pdf {f['name']}", share_bytes(a, url))
            else:
                data = None
            f["pdf"] = {"status": "download_failed"} if data is None else extract_pdf(data, ids)


# ---------------------------------------------------------------- collect

async def collect(a: dict[str, Any], cfg: dict[str, Any], old: dict[str, Any] | None,
                  now: datetime | None = None
                  ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    now = now or datetime.now(UTC)
    errors: list[str] = []
    changes: list[dict[str, Any]] = []
    prev_state = old or {}
    last_run = str(prev_state.get("last_run") or "")
    old_subjects: dict[str, Any] = prev_state.get("subjects") or {}
    state: dict[str, Any] = {"version": STATE_VERSION, "last_run": iso(now), "subjects": {},
                             "meetings": prev_state.get("meetings"), "mail": prev_state.get("mail")}
    since_ms = iso_ms(iso(now - timedelta(days=cfg["post_window_days"])))

    subjects = await resolve_subjects(a, cfg, errors)
    work: list[dict[str, Any]] | None = None
    if any(s["classId"] for s in subjects):
        work = await guard(errors, "assignments",
                           edu_page(a, "/me/work?$top=100&$expand=submissions", RECURSIVE_LIMIT))
    subs = work_submissions(work)

    for s in subjects:
        prev = old_subjects.get(s["id"])
        prev_channels: dict[str, Any] = (prev or {}).get("channels") or {}
        cur: dict[str, Any] = {"name": s["name"], "channels": {},
                               "assignments": (prev or {}).get("assignments"),
                               "submissions": (prev or {}).get("submissions")}
        channels = await guard(errors, f"{s['name']}: channels", subject_channels(a, s))
        if channels is None:
            cur["channels"] = prev_channels
            s["channelIds"] = list(prev_channels)
        else:
            s["channelIds"] = [c["id"] for c in channels]
            for ch in channels:
                prev_ch = prev_channels.get(ch["id"])
                got = await guard(errors, f"{s['name']} #{ch['name']}",
                                  channel_messages(a, ch["id"], since_ms))
                if got is None:
                    if prev_ch:
                        cur["channels"][ch["id"]] = prev_ch
                    continue
                msgs, covered = got
                records = {str(m["id"]): message_record(m) for m in msgs
                           if m.get("id") and not is_system(m)}
                if prev_ch is not None:
                    changes.extend(diff_channel(s["name"], ch["name"],
                                                prev_ch.get("messages") or {}, records, covered))
                cur["channels"][ch["id"]] = {"name": ch["name"], "messages": records}

        if s["classId"]:
            label = f"{s['name']}: assignments"
            assignments = await class_assignments(a, s["classId"], work, errors, label)
            if assignments is not None:
                old_assign = cur["assignments"] or {}
                for aid, rec in list(assignments.items()):
                    if rec.get("_failed"):
                        if aid in old_assign:
                            assignments[aid] = old_assign[aid]
                        else:
                            del assignments[aid]
                old_subs = cur["submissions"]
                new_subs = (await submission_records(a, s["classId"], list(assignments), subs,
                                                     old_subs or {}, errors, label)
                            if work is not None else old_subs)
                if cur["assignments"] is not None:
                    changes.extend(diff_assignments(s["name"], old_assign, assignments,
                                                    old_subs, new_subs))
                cur["assignments"], cur["submissions"] = assignments, new_subs
        state["subjects"][s["id"]] = cur

    if subjects:
        names = {s["id"]: s["name"] for s in subjects}
        meetings = await guard(errors, "meetings", subject_meetings(a, subjects, cfg["meeting_days"]))
        if meetings is not None:
            old_meetings = prev_state.get("meetings")
            if old_meetings is not None:
                changes.extend(diff_meetings(old_meetings, meetings, names, last_run, now))
            state["meetings"] = meetings

    if cfg["mail"]["enabled"]:
        state["mail"], mail_changes, mail_ok = await collect_mail(
            a, cfg, prev_state.get("mail"), last_run, now, errors)
        if not mail_ok and not subjects:
            raise RuntimeError("; ".join(errors) or "mail unavailable")
        changes.extend(mail_changes)

    if changes:
        await enrich_files(a, changes, cfg["student_ids"])
    return state, changes, errors


def state_counts(state: dict[str, Any]) -> dict[str, int]:
    subjects = state.get("subjects") or {}
    return {
        "subjects": len(subjects),
        "channels": sum(len(s.get("channels") or {}) for s in subjects.values()),
        "posts": sum(len(c.get("messages") or {}) for s in subjects.values()
                     for c in (s.get("channels") or {}).values()),
        "assignments": sum(len(s.get("assignments") or {}) for s in subjects.values()),
        "meetings": len(state.get("meetings") or {}),
        "mail": len((state.get("mail") or {}).get("seen") or {}),
    }


def digest_title(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).astimezone()
    return f"Teams digest — {stamp:%a %d %b %Y}"


# ---------------------------------------------------------------- commands

async def cmd_watch_init(a: dict[str, Any], args: argparse.Namespace) -> None:
    path = config_path()
    if not path.exists():
        write_private(path, TEMPLATE)
        print(f"wrote config template: {path}")
        print("edit it (student_id, telegram.chat_id, llm.model, subjects), "
              "then run `teams watch init` again to record the baseline")
        return
    cfg = load_config(path)
    with run_lock():
        state, _, errors = await collect(a, cfg, None)
        save_state(state)
    counts = state_counts(state)
    print("baseline saved: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    for error in errors:
        print(f"warning: {error}", file=sys.stderr)


async def deliver(cfg: dict[str, Any], text: str) -> None:
    tok = telegram_token(cfg)
    chat = cfg["telegram"]["chat_id"]
    if not tok or not chat:
        die(f"telegram not configured: set {TOKEN_ENV} and telegram.chat_id")
    try:
        await send_telegram(tok, chat, text)
    except RuntimeError as error:
        die(str(error))


async def build_report(cfg: dict[str, Any], changes: list[dict[str, Any]], errors: list[str],
                       title: str, use_llm: bool = True) -> str:
    text = None
    if use_llm and cfg["llm"]["enabled"] and cfg["llm"]["model"]:
        try:
            text = await summarize(changes, title, cfg["llm"])
        except Exception as error:  # noqa: BLE001 - fall back to the plain report
            print(f"warning: summary failed, sending plain report: {error}", file=sys.stderr)
    if text is None:
        return render_plain(changes, title, errors)
    if errors:
        text += "\n\n<i>Some sources failed: " + html.escape("; ".join(errors)[:600]) + "</i>"
    return text


def sample_changes(student_ids: list[str]) -> list[dict[str, Any]]:
    """Made-up changes that exercise every report section."""
    now = datetime.now(UTC)
    at = lambda days, hour=0: iso((now + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0))
    me = student_ids[0] if student_ids else "20231234"
    return [
        {"kind": "assignment_new", "subject": "Linear Algebra (sample)", "name": "Homework 5",
         "due": at(5, 21), "maxPoints": 10, "instructions": "Solve exercises 4.1–4.12. Show all steps.",
         "webUrl": "https://teams.microsoft.com/"},
        {"kind": "assignment_changed", "subject": "Linear Algebra (sample)", "name": "Homework 4",
         "due": at(3, 21), "webUrl": "https://teams.microsoft.com/",
         "fields": {"due": (at(1, 21), at(3, 21))}},
        {"kind": "grade", "subject": "Linear Algebra (sample)", "name": "Homework 3",
         "due": at(-6, 21), "status": "returned", "points": 8.5, "maxPoints": 10,
         "feedback": "Good work, minor mistake in 3.7.", "webUrl": "https://teams.microsoft.com/"},
        {"kind": "post_new", "subject": "Linear Algebra (sample)", "channel": "General",
         "author": "Prof. Ivanova", "title": "Midterm results", "time": at(0),
         "text": "Midterm results are attached. Appeals until Friday 18:00 in room 305.",
         "files": [{"name": "midterm_results.pdf", "pdf": {
             "status": "found", "title": "Midterm exam — results",
             "tables": [{"page": 1, "header": ["Student ID", "Task 1", "Task 2", "Task 3", "Total"],
                         "rows": [[me, "8", "7", "10", "25"]]}], "lines": []}}]},
        {"kind": "post_edited", "subject": "Linear Algebra (sample)", "channel": "General",
         "author": "Prof. Ivanova", "time": at(0),
         "old": "Lecture on Thursday is in room 210.",
         "text": "Lecture on Thursday is moved to room 118."},
        {"kind": "reply_new", "subject": "Physics II (sample)", "channel": "Lab group B",
         "author": "TA Petrov", "replyTo": "Lab 3 report", "time": at(0),
         "text": "Reports without error analysis will be returned for revision."},
        {"kind": "post_deleted", "subject": "Physics II (sample)", "channel": "General",
         "author": "TA Petrov", "old": "Lab is cancelled tomorrow.", "time": at(0)},
        {"kind": "meeting_changed", "subject": "Physics II (sample)", "name": "Lecture 12",
         "start": at(2, 12), "end": at(2, 14), "location": "Online",
         "fields": {"start": (at(2, 10), at(2, 12)), "end": (at(2, 12), at(2, 14))}},
        {"kind": "meeting_new", "subject": "Physics II (sample)", "name": "Exam consultation",
         "start": at(6, 15), "end": at(6, 16), "location": "Room 401"},
        {"kind": "mail_new", "subject": "Mail", "folder": "inbox", "name": "Exam schedule",
         "from": "Dean's office <dean@uni.example>", "received": at(0),
         "text": "The winter exam schedule is published. Register for exams by December 25.",
         "files": [{"name": "schedule.xlsx"}]},
    ]


async def cmd_watch_test_report(a: dict[str, Any], args: argparse.Namespace) -> None:
    cfg = load_config()
    changes = sample_changes(cfg["student_ids"])
    title = f"{digest_title()} — TEST REPORT (sample data)"
    text = await build_report(cfg, changes, [], title, not args.no_llm)
    if args.dry_run:
        print(text)
        return
    await deliver(cfg, text)
    print(f"sent test report with {len(changes)} sample change(s)")


async def cmd_watch_run(a: dict[str, Any], args: argparse.Namespace) -> None:
    cfg = load_config()
    with run_lock():
        old = load_state()
        if old is None:
            state, _, errors = await collect(a, cfg, None)
            if not args.dry_run:
                save_state(state)
            print("no previous state: baseline recorded, nothing sent")
            for error in errors:
                print(f"warning: {error}", file=sys.stderr)
            return
        fatal: list[str] = []
        result = await guard(fatal, "collect", collect(a, cfg, old))
        if result is None:
            message = f"⚠️ teams watch failed: {'; '.join(fatal)}"
            print(message, file=sys.stderr)
            if not args.dry_run:
                await deliver(cfg, html.escape(message, quote=False))
            sys.exit(1)
        state, changes, errors = result
        for error in errors:
            print(f"warning: {error}", file=sys.stderr)
        if args.json:
            print(json.dumps({"changes": changes, "errors": errors}, ensure_ascii=False, indent=1))
        if not changes:
            if not args.json:
                print("no changes")
            if not args.dry_run:
                save_state(state)
            return
        text = await build_report(cfg, changes, errors, digest_title(), not args.no_llm)
        if (args.dry_run or args.print) and not args.json:
            print(text)
        if args.dry_run:
            return
        await deliver(cfg, text)
        save_state(state)
        print(f"sent digest with {len(changes)} change(s)")


async def cmd_watch_status(a: dict[str, Any], args: argparse.Namespace) -> None:
    path = config_path()
    print(f"config:   {path} ({'present' if path.exists() else 'missing'})")
    if path.exists():
        cfg = load_config(path)
        print(f"subjects: {', '.join(s['team'] for s in cfg['subjects']) or '-'}")
        print(f"student:  {'set' if cfg['student_ids'] else 'NOT SET (PDF grades disabled)'}")
        print(f"telegram: chat {'set' if cfg['telegram']['chat_id'] else 'MISSING'}, "
              f"token {'set' if telegram_token(cfg) else 'MISSING'}")
        llm = cfg["llm"]
        print(f"llm:      {llm['model'] if llm['enabled'] and llm['model'] else 'off (plain report)'}")
        print(f"mail:     {', '.join(cfg['mail']['folders']) if cfg['mail']['enabled'] else 'off'}")
    state = load_state()
    if state is None:
        print("state:    none (run `teams watch init`)")
        return
    counts = state_counts(state)
    print(f"state:    last run {state.get('last_run', '?')}; "
          + ", ".join(f"{v} {k}" for k, v in counts.items()))


async def cmd_watch_check(a: dict[str, Any], args: argparse.Namespace) -> None:
    cfg = load_config()
    errors: list[str] = []
    for s in await resolve_subjects(a, cfg, errors):
        print(f"{s['name']}  (team {s['id']}, class {s['classId'] or '-'})")
        channels = await guard(errors, f"{s['name']}: channels", subject_channels(a, s)) or []
        for ch in channels:
            print(f"  #{ch['name']}")
    if cfg["mail"]["enabled"]:
        for folder in cfg["mail"]["folders"]:
            found = await guard(errors, f"mail folder {folder}", resolve_folder(a, folder))
            if found:
                print(f"mail folder: {found.get('path') or found.get('displayName') or folder}")
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    if errors:
        sys.exit(1)


async def cmd_watch_test_telegram(a: dict[str, Any], args: argparse.Namespace) -> None:
    cfg = load_config()
    await deliver(cfg, "<b>teams-cli watch</b>: Telegram delivery works ✅")
    print("sent")
