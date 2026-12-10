"""`teams watch` / `teams subjects`: poll once, diff against saved state, push a digest to Telegram.

Loaded lazily by the `teams` script, which passes itself in as `T`.
"""
import copy
import hashlib
import html
import json
import os
import re
import sys
import time
import tomllib
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

T = None  # the teams module, bound on entry

CONF_DIR = Path(os.environ.get("TEAMS_CONFIG_DIR") or Path.home() / ".config/teams-cli")
CONF_FILE = CONF_DIR / "watch.toml"
ENV_FILE = CONF_DIR / "tracker.env"
EXAMPLE_CONF = Path(__file__).resolve().parent / "watch.example.toml"

DEFAULTS = {
    "tz": "Europe/Belgrade",
    "subjects": {"teams": []},
    "detect": {"include": r"^EN - ", "calendar_days": 30, "assignment_days": 60, "post_days": 30},
    "mail": {"domains": ["singimail.rs", "singidunum.ac.rs"], "folder": "inbox", "limit": 25},
    "calendar": {"past_days": 1, "days": 21},
    "posts": {"page_size": 50},
    "quiet": {"start": "00:00", "end": "08:00"},
    "reminders": {"hours": [24, 2]},
}

PRUNE_AFTER = 60 * 86400
CHANNEL_TTL = 6 * 3600
DEAD_CHANNEL_TTL = 24 * 3600
OUTBOX_CAP = 300
TG_LIMIT = 4096
BODY_MAX = 700

SECTIONS = [
    ("system", "⚠️ System"),
    ("reminders", "⏰ Deadlines"),
    ("assignments", "📝 Assignments"),
    ("posts", "💬 Posts"),
    ("calendar", "🗓 Calendar"),
    ("mail", "✉️ Mail"),
]


# ---------------------------------------------------------------- helpers

def log(msg: str) -> None:
    print(msg, flush=True)


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def clip(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def clean_text(content: str) -> str:
    s = html.unescape(T.strip_html(str(content or "")))
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


_DT = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?$")


def parse_dt(s) -> datetime | None:
    m = _DT.match(str(s or "").strip())
    if not m:
        return None
    off = m.group(2) or "+00:00"
    if off == "Z":
        off = "+00:00"
    elif ":" not in off:
        off = off[:3] + ":" + off[3:]
    return datetime.fromisoformat(m.group(1) + off)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Ctx:
    def __init__(self, cfg: dict, state: dict):
        self.cfg = cfg
        self.state = state
        self.a: dict = {}
        self.now = datetime.now(timezone.utc)
        self.ts = self.now.timestamp()
        try:
            self.tz = ZoneInfo(cfg["tz"])
        except (ZoneInfoNotFoundError, ValueError):
            log(f"warn: unknown tz {cfg['tz']!r}, using system local time")
            self.tz = None
        self.events: list[dict] = []
        self.fresh: set[tuple[str, str]] = set()
        self.stats: dict[str, dict[str, int]] = {}
        self.pinned = pinned_subjects(cfg)

    def local(self, dt: datetime) -> datetime:
        return dt.astimezone(self.tz) if self.tz else dt.astimezone()

    def fmt(self, dt: datetime | None, with_day: bool = True) -> str:
        if not dt:
            return "—"
        return self.local(dt).strftime("%a %d %b %H:%M" if with_day else "%H:%M")

    def bump(self, src: str, key: str) -> None:
        s = self.stats.setdefault(src, {})
        s[key] = s.get(key, 0) + 1

    def emit(self, src: str, text: str, urgent: bool = False) -> None:
        self.events.append({"src": src, "html": text, "urgent": urgent, "ts": self.ts})

    def track(self, src: str, scope: str, key: str, fields: dict) -> tuple[str | None, dict | None]:
        """Record an item; return ("new"|"changed"|None, old_fields). First sight of a scope is silent."""
        fields = json.loads(json.dumps(fields))
        scopes = self.state["scopes"].setdefault(src, {})
        if scope not in scopes:
            self.fresh.add((src, scope))
        scopes[scope] = self.ts
        seen = self.state["seen"].setdefault(src, {})
        old = seen.get(key)
        seen[key] = {"f": fields, "t": self.ts}
        if (src, scope) in self.fresh:
            self.bump(src, "baseline")
            return None, None
        if old is None:
            return "new", None
        if old.get("f") != fields:
            return "changed", old.get("f") or {}
        return None, None


def pinned_subjects(cfg: dict) -> dict[str, str]:
    out = {}
    for t in cfg.get("subjects", {}).get("teams", []):
        if isinstance(t, str):
            out[t] = t
        elif isinstance(t, dict) and t.get("id"):
            out[t["id"]] = t.get("short") or short_team(t.get("name") or t["id"])
    return out


def short_team(name: str) -> str:
    return re.sub(r"^[A-Z]{2} - [^-]+? - [\d,]+ - ", "", name).strip() or name


# ---------------------------------------------------------------- config / state

def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if CONF_FILE.exists():
        try:
            with CONF_FILE.open("rb") as f:
                user = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            T.die(f"{CONF_FILE}: {e}")
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def load_env_file() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


def state_file() -> Path:
    return Path(os.environ.get("TEAMS_WATCH_STATE") or T.STATE_DIR / "watch-state.json")


def load_state() -> dict:
    p = state_file()
    s = json.loads(p.read_text()) if p.exists() else {}
    for k in ("seen", "scopes", "reminded", "channels", "dead", "meta"):
        s.setdefault(k, {})
    s.setdefault("outbox", [])
    s["version"] = 1
    return s


def save_state(s: dict) -> None:
    T.write_private(state_file(), json.dumps(s, ensure_ascii=False, separators=(",", ":")))


def prune(ctx: Ctx) -> None:
    cut = ctx.ts - PRUNE_AFTER
    st = ctx.state
    for src in list(st["seen"]):
        st["seen"][src] = {k: v for k, v in st["seen"][src].items() if v.get("t", 0) >= cut}
    for src in list(st["scopes"]):
        st["scopes"][src] = {k: v for k, v in st["scopes"][src].items() if v >= cut}
    st["reminded"] = {k: v for k, v in st["reminded"].items() if v >= ctx.ts - 7 * 86400}
    st["channels"] = {k: v for k, v in st["channels"].items() if k in ctx.pinned}
    st["dead"] = {k: v for k, v in st["dead"].items() if v >= ctx.ts - DEAD_CHANNEL_TTL}


# ---------------------------------------------------------------- data access

def edu_get(ctx: Ctx, path: str) -> dict:
    t = T.token(ctx.a, "edu", T.SCOPE_EDU)
    return T.get_json(f"{T.EDU_BASE}{path}", {"Authorization": f"Bearer {t}", "Accept": "application/json"})


def graph_all(ctx: Ctx, path: str, headers: dict | None = None, cap: int = 1000) -> list:
    rows: list = []
    while path and len(rows) < cap:
        j = T.graph(ctx.a, path, headers)
        rows.extend(j.get("value", []))
        nxt = j.get("@odata.nextLink")
        path = nxt[len(T.GRAPH_BASE):] if nxt and nxt.startswith(T.GRAPH_BASE) else None
    return rows


def team_channels(ctx: Ctx, tid: str, cached: bool = True) -> list[dict]:
    c = ctx.state["channels"].get(tid)
    if cached and c and ctx.ts - c["t"] < CHANNEL_TTL:
        return c["list"]
    rows = T.graph(ctx.a, f"/teams/{tid}/channels")["value"]
    lst = [{"id": r["id"], "name": r.get("displayName", "")} for r in rows]
    ctx.state["channels"][tid] = {"t": ctx.ts, "list": lst}
    return lst


def channel_messages(ctx: Ctx, chid: str, size: int) -> list[dict]:
    cid = urllib.parse.quote(chid, safe="")
    j = T.chatsvc(ctx.a, f"{T.TEAMS_BASE}/api/chatsvc/emea/v1/users/ME/conversations/{cid}/messages?pageSize={size}")
    return [m for m in j.get("messages", []) if isinstance(m, dict)]


def is_404(e: Exception) -> bool:
    return str(e).startswith("404")


# ---------------------------------------------------------------- sources

def src_assignments(ctx: Ctx) -> None:
    if not ctx.pinned:
        log("assignments: skipped — no pinned subjects (run: teams subjects --detect)")
        return
    qs = urllib.parse.urlencode({"$top": "60", "$orderby": "dueDateTime desc"})
    rows = edu_get(ctx, f"/me/work?{qs}").get("value", [])
    hours = sorted({float(h) for h in ctx.cfg["reminders"]["hours"]}, reverse=True)
    reminded = ctx.state["reminded"]
    for x in reversed(rows):
        cid = x.get("classId")
        if cid not in ctx.pinned:
            continue
        cls = ctx.pinned[cid]
        title = x.get("displayName") or "(untitled)"
        due_s = x.get("latestExtendedDueDateTime") or x.get("dueDateTime")
        due = parse_dt(due_s)
        f = {"title": title, "due": iso(due) if due else None, "status": x.get("status")}
        kind, old = ctx.track("assignments", cid, x["id"], f)
        link = f'\n<a href="{html.escape(x["webUrl"])}">open</a>' if x.get("webUrl") else ""
        head = f"<b>{esc(title)}</b> · {esc(cls)}"
        if kind == "new":
            ctx.bump("assignments", "new")
            ctx.emit("assignments", f"🆕 {head}\ndue {esc(ctx.fmt(due))}{link}")
        elif kind == "changed":
            ctx.bump("assignments", "changed")
            lines = []
            for k, label in (("title", "title"), ("due", "due"), ("status", "status")):
                if old.get(k) != f[k]:
                    a, b = old.get(k), f[k]
                    if k == "due":
                        a, b = ctx.fmt(parse_dt(a)), ctx.fmt(parse_dt(b))
                    lines.append(f"{label}: {esc(a)} → <b>{esc(b)}</b>")
            ctx.emit("assignments", f"✏️ {head}\n" + "\n".join(lines) + link)

        # deadline reminders
        if x.get("isCompleted") or not due or due <= ctx.now:
            continue
        left = due - ctx.now
        hit = [h for h in hours if left <= timedelta(hours=h)]
        keys = [f"{x['id']}|{iso(due)}|{h:g}" for h in hit]
        if not keys or all(k in reminded for k in keys):
            continue
        for k in keys:
            reminded[k] = due.timestamp()
        if ("assignments", cid) in ctx.fresh:
            continue
        mins = int(left.total_seconds() // 60)
        human = f"{mins // 60}h {mins % 60:02d}m" if mins >= 60 else f"{mins}m"
        ctx.bump("reminders", "sent")
        ctx.emit("reminders", f"⏰ {head}\ndue in <b>{human}</b> — {esc(ctx.fmt(due))}{link}", urgent=True)


def src_calendar(ctx: Ctx) -> None:
    c = ctx.cfg["calendar"]
    start = ctx.now - timedelta(days=c["past_days"])
    end = ctx.now + timedelta(days=c["days"])
    sel = "id,subject,start,end,location,isCancelled,createdDateTime,lastModifiedDateTime"
    rows = graph_all(ctx, f"/me/calendarview?startDateTime={iso(start)}&endDateTime={iso(end)}"
                          f"&$top=200&$orderby=start/dateTime&$select={sel}",
                     {"Prefer": 'outlook.timezone="UTC"'})
    meta = ctx.state["meta"]
    last_ok = meta.get("cal_last_ok")
    for e in rows:
        s, en = parse_dt(e["start"]["dateTime"]), parse_dt(e["end"]["dateTime"])
        subj = e.get("subject") or "(no subject)"
        loc = (e.get("location") or {}).get("displayName", "")
        f = {"subject": subj, "start": iso(s), "end": iso(en), "location": loc,
             "cancelled": bool(e.get("isCancelled"))}
        kind, old = ctx.track("calendar", "calendar", e["id"], f)
        when = f"{ctx.fmt(s)}–{ctx.fmt(en, with_day=False)}"
        where = f" · {esc(loc)}" if loc else ""
        if kind == "new":
            # occurrences of old series slide into the window daily — only report recently touched ones
            touched = max(filter(None, [parse_dt(e.get("createdDateTime")), parse_dt(e.get("lastModifiedDateTime"))]),
                          default=None)
            if last_ok and touched and touched.timestamp() < last_ok - 3600:
                continue
            ctx.bump("calendar", "new")
            icon = "❌ cancelled:" if f["cancelled"] else "🆕"
            ctx.emit("calendar", f"{icon} <b>{esc(subj)}</b>\n{esc(when)}{where}")
        elif kind == "changed":
            ctx.bump("calendar", "changed")
            if f["cancelled"] and not old.get("cancelled"):
                name = re.sub(r"^(Canceled|Cancelled|Otkazano):\s*", "", subj, flags=re.I)
                ctx.emit("calendar", f"❌ <b>Cancelled:</b> {esc(name)}\n{esc(when)}{where}")
                continue
            lines = []
            if (old.get("start"), old.get("end")) != (f["start"], f["end"]):
                was = f"{ctx.fmt(parse_dt(old.get('start')))}–{ctx.fmt(parse_dt(old.get('end')), with_day=False)}"
                lines.append(f"time: {esc(was)} → <b>{esc(when)}</b>")
            if old.get("location") != loc:
                lines.append(f"room: {esc(old.get('location') or '—')} → <b>{esc(loc or '—')}</b>")
            if old.get("subject") != subj:
                lines.append(f"was: {esc(old.get('subject'))}")
            if old.get("cancelled") and not f["cancelled"]:
                lines.append("<b>no longer cancelled</b>")
            ctx.emit("calendar", f"✏️ <b>{esc(subj)}</b>\n{esc(when)}{where}\n" + "\n".join(lines))
    meta["cal_last_ok"] = ctx.ts


def src_posts(ctx: Ctx) -> None:
    if not ctx.pinned:
        log("posts: skipped — no pinned subjects (run: teams subjects --detect)")
        return
    size = int(ctx.cfg["posts"]["page_size"])
    oid = ctx.a.get("oid") or "\0"
    dead = ctx.state["dead"]
    for tid, team in ctx.pinned.items():
        for ch in team_channels(ctx, tid):
            if ctx.ts - dead.get(ch["id"], 0) < DEAD_CHANNEL_TTL:
                continue
            try:
                msgs = channel_messages(ctx, ch["id"], size)
            except T.AuthError:
                raise
            except T.CliError as e:
                if is_404(e):
                    dead[ch["id"]] = ctx.ts
                else:
                    log(f"posts: {team} › {ch['name']}: {e}")
                    ctx.bump("posts", "errors")
                continue
            for m in sorted(msgs, key=lambda m: str(m.get("originalarrivaltime", ""))):
                if m.get("messagetype") not in ("RichText/Html", "Text", "RichText"):
                    continue
                mid = str(m.get("id", ""))
                if str(m.get("rootMessageId") or mid) != mid:
                    continue  # reply
                p = m.get("properties") or {}
                if p.get("deletetime"):
                    continue
                text = clean_text(m.get("content", ""))
                subj = p.get("subject") or p.get("title") or ""
                f = {"subject": subj, "h": hashlib.sha1(text.encode()).hexdigest()[:16]}
                kind, _ = ctx.track("posts", ch["id"], mid, f)
                if not kind or oid in str(m.get("from", "")):
                    continue
                ctx.bump("posts", kind)
                icon = "🆕" if kind == "new" else "✏️ edited"
                who = T.msg_sender(m)
                title = f" — <b>{esc(subj)}</b>" if subj else ""
                ctx.emit("posts", f"{icon} <b>{esc(team)} › {esc(ch['name'])}</b>\n"
                                  f"<i>{esc(who)}</i>{title}\n{esc(clip(text, BODY_MAX))}")


def src_mail(ctx: Ctx) -> None:
    m = ctx.cfg["mail"]
    domains = [d.lower().lstrip("@") for d in m["domains"]]
    fid = T.resolve_folder(ctx.a, m["folder"])
    q = urllib.parse.urlencode({
        "$top": str(m["limit"]),
        "$orderby": "ReceivedDateTime desc",
        "$select": "Subject,From,ReceivedDateTime,BodyPreview",
    })
    rows = T.outlook(ctx.a, f"/me/mailfolders/{fid}/messages?{q}").get("value", [])
    for x in reversed(rows):
        frm = (x.get("From") or {}).get("EmailAddress") or {}
        addr = str(frm.get("Address", "")).lower()
        dom = addr.rsplit("@", 1)[-1]
        if not any(dom == d or dom.endswith("." + d) for d in domains):
            continue
        kind, _ = ctx.track("mail", f"folder:{m['folder']}", x["Id"], {})
        if kind != "new":
            continue
        ctx.bump("mail", "new")
        prev = clip(re.sub(r"\s+", " ", str(x.get("BodyPreview", ""))), 300)
        ctx.emit("mail", f"✉️ <b>{esc(frm.get('Name') or addr)}</b>: {esc(x.get('Subject') or '(no subject)')}\n"
                         f"{esc(prev)}")


SOURCES = [
    ("assignments", src_assignments),
    ("posts", src_posts),
    ("calendar", src_calendar),
    ("mail", src_mail),
]


# ---------------------------------------------------------------- telegram

def tg_send(tok: str, chat: str, text: str) -> None:
    body = json.dumps({"chat_id": chat, "text": text, "parse_mode": "HTML",
                       "link_preview_options": {"is_disabled": True}}).encode()
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    for _ in range(4):
        st, resp = T.http(url, {"Content-Type": "application/json"}, body, "POST")
        try:
            j = json.loads(resp)
        except json.JSONDecodeError:
            j = {}
        if st == 200 and j.get("ok"):
            return
        if st == 429:
            time.sleep(min(int((j.get("parameters") or {}).get("retry_after", 5)), 60) + 1)
            continue
        if st >= 500:
            time.sleep(3)
            continue
        break
    T.die(f"telegram {st}: {j.get('description', '')[:200]}")


def render(items: list[dict], header: str) -> list[tuple[str, list[int]]]:
    """Group items by source and pack into <=4096-char messages. Returns [(text, [item indexes])]."""
    order = {k: i for i, (k, _) in enumerate(SECTIONS)}
    titles = dict(SECTIONS)
    idx = sorted(range(len(items)), key=lambda i: (order.get(items[i]["src"], 99), items[i]["ts"]))
    chunks: list[tuple[str, list[int]]] = []
    buf, ids, cur_src = header, [], None
    for i in idx:
        it = items[i]
        sec = f"\n\n<b>{titles.get(it['src'], it['src'])}</b>" if it["src"] != cur_src else ""
        piece = f"{sec}\n{it['html']}" if sec else f"\n\n{it['html']}"
        if len(buf) + len(piece) > TG_LIMIT and ids:
            chunks.append((buf, ids))
            sec = f"<b>{titles.get(it['src'], it['src'])}</b> (cont.)"
            buf, ids = "", []
            piece = f"{sec}\n{it['html']}"
        buf += piece
        ids.append(i)
        cur_src = it["src"]
    if ids:
        chunks.append((buf.strip(), ids))
    return chunks


def in_quiet(ctx: Ctx) -> bool:
    q = ctx.cfg["quiet"]
    if not q.get("start") or not q.get("end"):
        return False
    s = datetime.strptime(q["start"], "%H:%M").time()
    e = datetime.strptime(q["end"], "%H:%M").time()
    cur = ctx.local(ctx.now).time()
    if s == e:
        return False
    return s <= cur < e if s < e else (cur >= s or cur < e)


def deliver(ctx: Ctx, tok: str, chats: list[str]) -> list[str]:
    quiet = in_quiet(ctx)
    failed = []
    outbox = ctx.state["outbox"]
    for chat in chats:
        items = [it for it in outbox if chat in it["to"] and (it["urgent"] or not quiet)]
        if not items:
            continue
        n = len(items)
        header = f"<b>Teams</b> · {n} update{'s' if n != 1 else ''}"
        try:
            for i, (text, ids) in enumerate(render(items, header)):
                if i:
                    time.sleep(1.1)
                tg_send(tok, chat, text)
                for j in ids:
                    items[j]["to"].remove(chat)
                ctx.state["outbox"] = [it for it in outbox if it["to"]]
                save_state(ctx.state)
        except T.CliError as e:
            log(f"telegram: chat {chat}: {e}")
            failed.append(chat)
        outbox = ctx.state["outbox"]
    held = sum(1 for it in ctx.state["outbox"] if not it["urgent"]) if quiet else 0
    if held:
        log(f"quiet hours: holding {held} item(s)")
    return failed


def tg_config(required: bool) -> tuple[str, list[str]]:
    tok = os.environ.get("TG_TOKEN", "").strip()
    chats = [c for c in re.split(r"[,\s]+", os.environ.get("TG_CHAT_IDS", "")) if c]
    if required and (not tok or not chats):
        T.die(f"TG_TOKEN / TG_CHAT_IDS not set — edit {ENV_FILE}")
    return tok, chats


# ---------------------------------------------------------------- commands

def cmd_watch(mod, args) -> None:
    global T
    T = mod
    load_env_file()
    cfg = load_config()

    if args.ping:
        tok, chats = tg_config(True)
        for c in chats:
            tg_send(tok, c, f"✅ teams watch on <b>{esc(os.uname().nodename)}</b> can reach this chat.")
            log(f"ping: sent to {c}")
        return

    tok, chats = tg_config(False)
    if not args.dry_run and not (tok and chats):
        tg_config(True)
    state = load_state()
    ctx = Ctx(cfg, state)

    auth_err = None
    failed = []
    try:
        ctx.a = T.load_auth()
    except T.AuthError as e:
        auth_err = e
    if not auth_err:
        for name, fn in SOURCES:
            snap = copy.deepcopy(ctx.state)
            n = len(ctx.events)
            try:
                fn(ctx)
            except T.AuthError as e:
                ctx.state, auth_err = snap, e
                del ctx.events[n:]
                break
            except Exception as e:  # one source failing must not block the others
                ctx.state = snap
                del ctx.events[n:]
                failed.append(name)
                log(f"{name}: failed: {type(e).__name__}: {e}")

    meta = ctx.state["meta"]
    if auth_err:
        log(f"auth: {auth_err}")
        if not meta.get("auth_alerted"):
            ctx.emit("system", f"Teams auth is broken on <b>{esc(os.uname().nodename)}</b>:\n"
                               f"<code>{esc(clip(str(auth_err), 300))}</code>\n"
                               f"Fix: <code>teams auth login</code> (or copy a fresh auth.json).")
            meta["auth_alerted"] = ctx.ts
    elif meta.pop("auth_alerted", None):
        ctx.emit("system", "✅ Teams auth works again.")

    prune(ctx)
    for src, s in sorted(ctx.stats.items()):
        log(f"{src}: " + ", ".join(f"{v} {k}" for k, v in sorted(s.items())))
    log(f"events: {len(ctx.events)}")

    if args.dry_run:
        if ctx.events:
            print()
            for text, _ in render(ctx.events, f"<b>Teams</b> · {len(ctx.events)} updates (dry run)"):
                print(text)
                print("-" * 40)
        if in_quiet(ctx):
            log("(quiet hours now: non-urgent items would be held)")
        log("dry run: state not saved, nothing sent")
    else:
        for ev in ctx.events:
            ev["to"] = list(chats)
            ctx.state["outbox"].append(ev)
        if len(ctx.state["outbox"]) > OUTBOX_CAP:
            drop = len(ctx.state["outbox"]) - OUTBOX_CAP
            log(f"outbox over cap, dropping {drop} oldest item(s)")
            ctx.state["outbox"] = ctx.state["outbox"][drop:]
        save_state(ctx.state)
        bad_chats = deliver(ctx, tok, chats)
        if bad_chats:
            failed.append("telegram")

    if auth_err:
        T.die(f"auth failure: {auth_err}")
    if failed:
        T.die(f"failed: {', '.join(failed)}")


def cmd_subjects(mod, a: dict, args) -> None:
    global T
    T = mod
    cfg = load_config()
    if not args.detect:
        pinned = cfg["subjects"]["teams"]
        if not pinned:
            print(f"no subjects pinned in {CONF_FILE} — run: teams subjects --detect")
        for t in pinned:
            print(f"{t['id']}  {t.get('name', '')}" if isinstance(t, dict) else t)
        return

    ctx = Ctx(cfg, load_state())
    ctx.a = a
    d = cfg["detect"]
    inc = re.compile(d["include"])
    teams = [t for t in T.graph(a, "/me/joinedTeams")["value"] if inc.search(t.get("displayName", ""))]
    why: dict[str, set[str]] = {t["id"]: set() for t in teams}
    by_name = {t.get("displayName", ""): t["id"] for t in teams}

    chan2team: dict[str, str] = {}
    for t in teams:
        for c in team_channels(ctx, t["id"], cached=False):
            chan2team[c["id"]] = t["id"]

    cd = timedelta(days=d["calendar_days"])
    events = graph_all(ctx, f"/me/calendarview?startDateTime={iso(ctx.now - cd)}&endDateTime={iso(ctx.now + cd)}"
                            f"&$top=200&$select=subject,organizer,onlineMeeting,onlineMeetingUrl",
                       {"Prefer": 'outlook.timezone="UTC"'})
    for e in events:
        url = urllib.parse.unquote((e.get("onlineMeeting") or {}).get("joinUrl") or e.get("onlineMeetingUrl") or "")
        m = re.search(r"(19:[^/?]+@thread\.[a-z0-9]+)", url)
        org = ((e.get("organizer") or {}).get("emailAddress") or {}).get("name", "")
        tid = (chan2team.get(m.group(1)) if m else None) or by_name.get(org)
        if tid in why:
            why[tid].add("calendar")

    cut = ctx.now - timedelta(days=d["assignment_days"])
    work = edu_get(ctx, "/me/work?" + urllib.parse.urlencode({"$top": "200", "$orderby": "dueDateTime desc"}))
    for x in work.get("value", []):
        when = max(filter(None, [parse_dt(x.get("assignedDateTime")), parse_dt(x.get("dueDateTime"))]), default=None)
        if x.get("classId") in why and when and when >= cut:
            why[x["classId"]].add("assignments")

    pcut = ctx.now - timedelta(days=d["post_days"])
    for t in teams:
        if why[t["id"]]:
            continue
        for c in ctx.state["channels"][t["id"]]["list"]:
            try:
                msgs = channel_messages(ctx, c["id"], 5)
            except T.AuthError:
                raise
            except T.CliError:
                continue
            if any((parse_dt(m.get("originalarrivaltime")) or ctx.now - timedelta(days=9999)) >= pcut for m in msgs):
                why[t["id"]].add("posts")
                break

    active = [t for t in teams if why[t["id"]]]
    for t in sorted(teams, key=lambda t: (not why[t["id"]], t.get("displayName", ""))):
        mark = "+" if why[t["id"]] else "-"
        print(f"{mark} {t.get('displayName', '')[:70]:70}  {','.join(sorted(why[t['id']])) or 'inactive'}")
    if args.dry_run:
        print("dry run: config not written")
        return
    write_subjects(active)
    print(f"pinned {len(active)} subject(s) in {CONF_FILE}")


def write_subjects(teams: list[dict]) -> None:
    def q(s: str) -> str:
        return json.dumps(s, ensure_ascii=False)
    lines = ["[subjects]",
             "# Teams watched for posts + assignments. Written by `teams subjects --detect`;",
             "# edit freely (remove lines to mute, optional `short = \"...\"` for display).",
             "teams = ["]
    lines += [f"  {{ id = {q(t['id'])}, name = {q(t.get('displayName', ''))} }}," for t in teams]
    lines += ["]", ""]
    block = "\n".join(lines)
    if CONF_FILE.exists():
        text = CONF_FILE.read_text()
    elif EXAMPLE_CONF.exists():
        text = EXAMPLE_CONF.read_text()
    else:
        text = ""
    pat = re.compile(r"^\[subjects\][ \t]*\n.*?(?=^\[[A-Za-z_]|\Z)", re.M | re.S)
    if pat.search(text):
        text = pat.sub(lambda _: block + "\n", text, count=1)
    else:
        text = block + "\n" + text
    tomllib.loads(text)  # validate before writing
    T.write_private(CONF_FILE, text.rstrip() + "\n")
