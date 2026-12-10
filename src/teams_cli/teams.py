import argparse
import html
import json
import re
import sys
import time
import urllib.parse
import uuid
from typing import Any

from .core import (
    GRAPH_BASE,
    NOTIFICATIONS_ID,
    SCOPE_GRAPH,
    SCOPE_IC3,
    SCOPE_SUBSTRATE,
    SUBSTRATE_BASE,
    TEAMS_BASE,
    api_request,
    chatsvc,
    chatsvc_call,
    conversation_pages,
    csa_snapshot,
    die,
    fold,
    get_json,
    graph,
    graph_all,
    resolve_team,
    tenant_region,
    token,
    trusted_service_link,
)


async def cmd_teams(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await graph_all(a, "/me/joinedTeams")
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for t in rows:
        print(f"{t['id']}  {t.get('displayName', '')}")


async def cmd_channels(a: dict[str, Any], args: argparse.Namespace) -> None:
    t = await resolve_team(a, args.team)
    rows = await graph_all(a, f"/teams/{t['id']}/channels")
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for c in rows:
        print(f"{c['id']}  {c.get('displayName', '')}")


def strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<!--.*?-->", " ", s)
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"</p>\s*", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    for ent, ch in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"')):
        s = s.replace(ent, ch)
    return s.strip()


def msg_sender(m: dict[str, Any]) -> str:
    frm = m.get("from", "")
    if isinstance(frm, dict):
        u = frm.get("user") or {}
        return u.get("displayName") or str(u.get("id", "?"))[:12]
    if m.get("imdisplayname"):
        return m["imdisplayname"]
    return "[system]"


def message_page(j: dict[str, Any]) -> list[dict[str, Any]]:
    rows = j.get("messages")
    if not isinstance(rows, list):
        die("unexpected messages shape")
    return [m for m in rows if isinstance(m, dict)]


async def read_conversation(a: dict[str, Any], thread_id: str, limit: int) -> list[dict[str, Any]]:
    cid = urllib.parse.quote(thread_id, safe="")
    meta = await chatsvc(a, f"{TEAMS_BASE}/api/chatsvc/{tenant_region(a)}/v1/users/ME/conversations/{cid}"
                      "?view=msnp24Equivalent")
    url = meta.get("messages")
    if not (isinstance(url, str) and url.startswith("http")):
        return []
    url = trusted_service_link(url, TEAMS_BASE, "/api/chatsvc/")
    j = await chatsvc(a, url)
    msgs = message_page(j)
    seen = {url}
    link = (j.get("_metadata") or {}).get("backwardLink")
    while isinstance(link, str) and link and len(msgs) < limit:
        link = trusted_service_link(link, url, "/api/chatsvc/")
        if link in seen:
            die("paging loop detected")
        seen.add(link)
        j = await chatsvc(a, link)
        msgs.extend(message_page(j))
        link = (j.get("_metadata") or {}).get("backwardLink")
    return msgs[:limit] if limit and len(msgs) > limit else msgs


def conv_name(c: dict[str, Any]) -> str:
    tp = c.get("threadProperties") or {}
    topic = str(tp.get("topic") or "").strip()
    if topic:
        return topic
    if c.get("id") == NOTIFICATIONS_ID:
        return "Activity"
    if c.get("id") == "48:notes":
        return "Personal notes (You)"
    lm = c.get("lastMessage") or {}
    who = str(lm.get("imdisplayname") or "").strip()
    return who or "Unnamed chat"


def conv_kind(c: dict[str, Any]) -> str:
    cid = str(c.get("id", ""))
    if "@thread.tacv2" in cid:
        return "channel"
    if "meeting_" in cid:
        return "meeting"
    if "@unq.gbl.spaces" in cid:
        return "chat"
    if "@thread.v2" in cid:
        return "group"
    return "conversation"


async def graph_channel_matches(a: dict[str, Any], sel: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for t in await graph_all(a, "/me/joinedTeams"):
        for c in await graph_all(a, f"/teams/{t['id']}/channels"):
            name = str(c.get("displayName") or "")
            if fold(sel) in fold(name):
                hits.append({
                    **c,
                    "threadProperties": {"topic": name},
                    "_team": t.get("displayName", ""),
                })
    return hits


async def resolve_conversation(a: dict[str, Any], sel: str) -> dict[str, Any]:
    rows = await conversation_pages(a)
    exact = [c for c in rows if sel == c.get("id")]
    if exact:
        return exact[0]
    hits = [c for c in rows if fold(sel) in fold(conv_name(c))]
    seen = {str(c.get("id")) for c in hits}
    hits.extend(c for c in await graph_channel_matches(a, sel) if str(c.get("id")) not in seen)
    if not hits and sel.startswith("19:") and "@thread." in sel:
        return {"id": sel, "threadProperties": {"topic": ""}}
    if not hits:
        die(f"conversation not found: {sel}")
    if len(hits) > 1:
        for c in hits:
            team = f" [{c['_team']}]" if c.get("_team") else ""
            print(f"amb: {c.get('id')}  {conv_name(c)}{team}", file=sys.stderr)
        die("matches multiple conversations, be specific")
    return hits[0]


async def resolve_channel(a: dict[str, Any], team_id: str, sel: str) -> dict[str, Any]:
    rows = await graph_all(a, f"/teams/{team_id}/channels")
    exact = [c for c in rows if sel == c.get("id")]
    hits = exact or [c for c in rows if fold(sel) in fold(str(c.get("displayName", "")))]
    if not hits:
        die(f"channel not found: {sel}")
    if len(hits) > 1 and not exact:
        for c in hits:
            print(f"amb: {c.get('id')}  {c.get('displayName', '')}", file=sys.stderr)
        die("matches multiple channels, be specific")
    return hits[0]


def message_url(a: dict[str, Any], conversation_id: str, thread_id: str | None = None) -> str:
    target = f"{conversation_id};messageid={thread_id}" if thread_id else conversation_id
    return (f"{TEAMS_BASE}/api/chatsvc/{tenant_region(a)}/v1/users/ME/conversations/"
            f"{urllib.parse.quote(target, safe='')}/messages")


async def read_messages(a: dict[str, Any], conversation_id: str, limit: int,
                  thread_id: str | None = None) -> list[dict[str, Any]]:
    base = message_url(a, conversation_id, thread_id)
    url = f"{base}?view=msnp24Equivalent|supportsMessageProperties&pageSize=50&startTime=1"
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_url: str | None = url
    while next_url and len(rows) < limit:
        if next_url != url:
            next_url = trusted_service_link(next_url, url, "/api/chatsvc/")
        if next_url in seen:
            die("paging loop detected")
        seen.add(next_url)
        j = await chatsvc(a, next_url)
        rows.extend(message_page(j))
        link = (j.get("_metadata") or {}).get("backwardLink")
        next_url = link if isinstance(link, str) and link else None
    return rows[:limit] if limit and len(rows) > limit else rows


def message_html(text: str) -> str:
    escaped = html.escape(text.replace("\r\n", "\n").replace("\r", "\n"))
    return "<p>" + escaped.replace("\n", "<br>") + "</p>"


def message_id_from_location(location: str) -> str:
    if not location:
        return ""
    path = urllib.parse.urlsplit(location).path.rstrip("/")
    return urllib.parse.unquote(path.rsplit("/", 1)[-1]) if path else ""


async def send_message(a: dict[str, Any], conversation_id: str, text: str,
                 thread_id: str | None = None) -> tuple[str, int]:
    target = f"{conversation_id};messageid={thread_id}" if thread_id else conversation_id
    path = f"/users/ME/conversations/{urllib.parse.quote(target, safe='')}/messages"
    payload = {
        "content": message_html(text),
        "messagetype": "RichText/Html",
        "contenttype": "text",
        "clientmessageid": f"{int(time.time() * 1000)}{uuid.uuid4().int % 1000000:06d}",
        "properties": {"importance": ""},
    }
    if thread_id:
        payload["replyChainId"] = thread_id
    st, rh, j = await chatsvc_call(a, path, "POST", payload)
    msg_id = message_id_from_location(rh.get("location", ""))
    if not msg_id and isinstance(j, dict):
        msg_id = str(j.get("id") or j.get("OriginalArrivalTime") or "")
    return msg_id, st


async def latest_message_id(a: dict[str, Any], conversation_id: str) -> str:
    base = message_url(a, conversation_id)
    j = await chatsvc(a, f"{base}?view=msnp24Equivalent|supportsMessageProperties&pageSize=50&startTime=1")
    ids = [str(m.get("id")) for m in message_page(j)
           if str(m.get("id", "")).isdigit()]
    return max(ids, key=int) if ids else str(int(time.time() * 1000))


async def graph_people(a: dict[str, Any], query: str, limit: int) -> list[dict[str, Any]]:
    t = await token(a, "graph", SCOPE_GRAPH)
    safe_query = query.replace('"', "")
    qs = urllib.parse.urlencode({
        "$search": f'"displayName:{safe_query}"',
        "$select": "id,displayName,mail,userPrincipalName",
        "$top": str(limit),
    })
    j = await get_json(f"{GRAPH_BASE}/users?{qs}", {
        "Authorization": f"Bearer {t}",
        "ConsistencyLevel": "eventual",
        "Accept": "application/json",
    })
    rows = j.get("value", [])
    return [x for x in rows if isinstance(x, dict)] if isinstance(rows, list) else []


async def resolve_person(a: dict[str, Any], sel: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", sel):
        u = await graph(a, f"/users/{urllib.parse.quote(sel)}")
        if isinstance(u, dict) and u.get("id"):
            return u
        die(f"person not found: {sel}")
    if "@" in sel:
        u = await graph(a, f"/users/{urllib.parse.quote(sel)}")
        if isinstance(u, dict) and u.get("id"):
            return u
        die(f"person not found: {sel}")
    rows = await graph_people(a, sel, 25)
    exact = [u for u in rows if fold(sel) == fold(str(u.get("displayName", "")))]
    part = [u for u in rows if fold(sel) in fold(str(u.get("displayName", "")))]
    hits = exact or part
    if not hits:
        die(f"person not found: {sel}")
    if len(hits) > 1 and not exact:
        for u in hits:
            print(f"amb: {u.get('id')}  {u.get('displayName', '')}", file=sys.stderr)
        die("matches multiple people, be specific")
    return hits[0]


def one_on_one_id(a: dict[str, Any], target_id: str) -> str:
    self_id = str(a.get("oid") or "")
    if not self_id:
        die("no object id in auth state — run: teams auth login")
    lo, hi = sorted((self_id.lower(), target_id.lower()))
    return f"19:{lo}_{hi}@unq.gbl.spaces"


async def dm_conversation(a: dict[str, Any], target_id: str) -> str:
    want = one_on_one_id(a, target_id)
    for c in await conversation_pages(a):
        if c.get("id") == want:
            return want
    self_id = str(a.get("oid") or "")
    payload = {
        "members": [
            {"id": f"8:orgid:{self_id}", "role": "Admin"},
            {"id": f"8:orgid:{target_id}", "role": "Admin"},
        ],
        "properties": {"threadType": "chat", "fixedRoster": True, "uniquerosterthread": True},
    }
    url = f"{TEAMS_BASE}/api/chatsvc/{tenant_region(a)}/v1/threads"
    _, rh, _ = await api_request(a, "ic3", SCOPE_IC3, url, "POST", payload, ok=(200, 201))
    location = rh.get("location", "")
    if not location:
        die("chat creation returned no location")
    location = trusted_service_link(location, url, "/api/chatsvc/")
    cid = message_id_from_location(location)
    if not cid:
        die("chat creation returned no conversation id")
    return cid


async def activity_rows(a: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    base = message_url(a, NOTIFICATIONS_ID)
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_sync: set[str] = set()
    sync: str | None = None
    for _ in range(20):
        if len(rows) >= limit:
            break
        url = f"{base}?view=msnp24Equivalent&pageSize={min(max(limit, 1), 50)}"
        if sync:
            url += f"&syncState={urllib.parse.quote(sync, safe='')}"
        j = await chatsvc(a, url)
        page = message_page(j)
        for m in page:
            mid = str(m.get("id") or "")
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            rows.append(m)
        link = (j.get("_metadata") or {}).get("syncState")
        nxt = None
        if isinstance(link, str) and link:
            try:
                nxt = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query).get("syncState", [None])[0]
            except ValueError:
                nxt = link
        if not nxt or nxt == sync or nxt in seen_sync:
            break
        seen_sync.add(nxt)
        sync = nxt
    return rows[:limit]


def activity_fields(m: dict[str, Any]) -> dict[str, Any]:
    props = m.get("properties") or {}
    act = props.get("activity") if isinstance(props.get("activity"), dict) else {}
    raw_read = props.get("isread")
    if isinstance(raw_read, str):
        is_read = raw_read.lower() == "true"
    else:
        is_read = bool(raw_read)
    return {
        "id": m.get("id"),
        "type": act.get("activitySubtype") or act.get("activityType") or m.get("messagetype"),
        "sender": act.get("sourceUserImDisplayName") or m.get("imdisplayname"),
        "preview": strip_html(str(act.get("messagePreview") or m.get("content") or "")),
        "time": act.get("activityTimestamp") or m.get("originalarrivaltime") or m.get("composetime"),
        "conversation": act.get("sourceThreadId"),
        "read": is_read,
    }


async def search_rows(a: dict[str, Any], query: str, limit: int) -> list[dict[str, Any]]:
    payload = {
        "entityRequests": [{
            "entityType": "Message",
            "contentSources": ["Teams"],
            "propertySet": "Optimized",
            "fields": [
                "Extension_SkypeSpaces_ConversationPost_Extension_FromSkypeInternalId_String",
                "Extension_SkypeSpaces_ConversationPost_Extension_ThreadType_String",
                "Extension_SkypeSpaces_ConversationPost_Extension_SkypeGroupId_String",
            ],
            "query": {
                "queryString": f"{query} AND NOT (isClientSoftDeleted:TRUE)",
                "displayQueryString": query,
            },
            "from": 0,
            "size": limit,
            "topResultsCount": min(limit, 5),
        }],
        "QueryAlterationOptions": {
            "EnableAlteration": True,
            "EnableSuggestion": True,
            "SupportedRecourseDisplayTypes": ["Suggestion"],
        },
        "cvid": str(uuid.uuid4()),
        "logicalId": str(uuid.uuid4()),
        "scenario": {
            "Dimensions": [
                {"DimensionName": "QueryType", "DimensionValue": "Messages"},
                {"DimensionName": "FormFactor", "DimensionValue": "general.web.reactSearch"},
            ],
            "Name": "powerbar",
        },
        "timezone": "UTC",
    }
    _, _, body = await api_request(a, "substrate", SCOPE_SUBSTRATE,
                             f"{SUBSTRATE_BASE}/searchservice/api/v2/query", "POST", payload)
    rows: list[dict[str, Any]] = []
    if not isinstance(body, dict):
        return rows
    for es in body.get("EntitySets") or []:
        if not isinstance(es, dict):
            continue
        for rs in es.get("ResultSets") or []:
            if not isinstance(rs, dict):
                continue
            for r in rs.get("Results") or []:
                if not isinstance(r, dict):
                    continue
                src = r.get("Source") if isinstance(r.get("Source"), dict) else {}
                sender = ((src.get("Sender") or {}).get("EmailAddress") or {}).get("Name")
                conv = (src.get("ConversationId") or {}).get("Id")
                rows.append({
                    "id": src.get("Id") or r.get("ReferenceId"),
                    "conversation": conv,
                    "thread": src.get("ClientThreadId"),
                    "topic": src.get("ConversationTopic") or src.get("ChannelName") or src.get("Subject"),
                    "team": src.get("TeamName"),
                    "sender": sender,
                    "time": src.get("DateTimeSent") or src.get("DateTimeReceived"),
                    "preview": strip_html(str(src.get("Preview") or r.get("HitHighlightedSummary") or "")),
                })
    return rows[:limit]


async def cmd_posts(a: dict[str, Any], args: argparse.Namespace) -> None:
    t = await resolve_team(a, args.team)
    chan = await resolve_channel(a, str(t["id"]), args.channel)
    msgs = await read_conversation(a, str(chan["id"]), args.limit)
    if args.json:
        print(json.dumps(msgs, indent=1))
        return
    printed = 0
    for m in msgs:
        content = str(m.get("content", ""))
        if content.startswith(("<addmember", "<subscription")):
            continue
        printed += 1
        who = msg_sender(m)
        ts = str(m.get("originalarrivaltime", ""))[:16].replace("T", " ")
        print(f"[{ts}] {who}: {strip_html(content)}")
    if not printed and msgs:
        print(f"({len(msgs)} system events only in the recent window — try a bigger page via the web client)", file=sys.stderr)


async def cmd_chats(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = [c for c in await conversation_pages(a)
            if conv_kind(c) in ("chat", "group", "meeting")]
    rows = rows[:args.limit]
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for c in rows:
        lm = c.get("lastMessage") or {}
        ts = str(lm.get("originalarrivaltime") or lm.get("composetime") or "")[:16].replace("T", " ")
        who = str(lm.get("imdisplayname") or "")
        preview = strip_html(str(lm.get("content") or ""))[:48]
        print(f"{conv_kind(c):7} {ts}  {conv_name(c)[:36]:36}  {who[:16]:16}  {preview}"
              f"  {c.get('id', '')}")


async def cmd_messages(a: dict[str, Any], args: argparse.Namespace) -> None:
    conv = await resolve_conversation(a, args.conversation)
    msgs = await read_messages(a, str(conv["id"]), args.limit, args.thread)
    if args.json:
        print(json.dumps(msgs, indent=1))
        return
    for m in msgs:
        content = str(m.get("content", ""))
        body = (f"({m.get('messagetype', 'system event')})"
                if content.startswith(("<addmember", "<subscription")) else strip_html(content))
        who = msg_sender(m)
        ts = str(m.get("originalarrivaltime", ""))[:16].replace("T", " ")
        rid = str(m.get("rootMessageId") or "")
        reply = "  > " if rid and rid != str(m.get("id")) else ""
        print(f"[{ts}] {who}: {reply}{body}")


async def cmd_activity(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await activity_rows(a, args.limit)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for m in rows:
        f = activity_fields(m)
        ts = str(f["time"] or "")[:16].replace("T", " ")
        mark = " " if f["read"] else "*"
        print(f"{mark}[{ts}] {str(f['type'] or 'activity')[:18]:18} "
              f"{str(f['sender'] or '?')[:20]:20}  {f['preview'][:80]}")


async def cmd_search(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await search_rows(a, args.query, args.limit)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for r in rows:
        ts = str(r.get("time") or "")[:16].replace("T", " ")
        place = r.get("topic") or r.get("team") or ""
        print(f"{ts}  {str(r.get('sender') or '?')[:18]:18}  {str(place)[:28]:28}  {r['preview'][:60]}")


async def cmd_people(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await graph_people(a, args.query, args.limit)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for u in rows:
        print(f"{u.get('id', ''):36}  {str(u.get('displayName', ''))[:32]:32}  "
              f"{u.get('mail') or u.get('userPrincipalName') or ''}")


async def cmd_unread(a: dict[str, Any], args: argparse.Namespace) -> None:
    snap = await csa_snapshot(a)
    rows: list[dict[str, Any]] = []
    for c in snap.get("chats") or []:
        if not isinstance(c, dict) or c.get("isRead") is not False:
            continue
        lm = c.get("lastMessage") if isinstance(c.get("lastMessage"), dict) else {}
        rows.append({
            "kind": "chat", "id": c.get("id"), "name": c.get("title") or "1:1 chat",
            "parent": "", "time": lm.get("originalarrivaltime") or lm.get("composetime") or "",
        })
    for t in snap.get("teams") or []:
        if not isinstance(t, dict):
            continue
        for ch in t.get("channels") or []:
            if not isinstance(ch, dict) or ch.get("isMessageRead") is not False:
                continue
            if ch.get("isEmptyConversation"):
                continue
            rows.append({
                "kind": "channel", "id": ch.get("id"), "name": ch.get("displayName") or "channel",
                "parent": t.get("displayName") or "", "time": "",
            })
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for r in rows:
        if r["kind"] == "channel":
            print(f"channel  {r['parent'][:24]} / {r['name']}")
        else:
            print(f"chat     {r['name']}")


def require_body(args: argparse.Namespace) -> str:
    text = args.body if args.body is not None else sys.stdin.read()
    if not text.strip():
        die("empty body — use --body or pipe stdin")
    return text


async def cmd_dm(a: dict[str, Any], args: argparse.Namespace) -> None:
    person = await resolve_person(a, args.person)
    text = require_body(args)
    cid = await dm_conversation(a, str(person["id"]))
    msg_id, st = await send_message(a, cid, text)
    if args.json:
        print(json.dumps({"conversation": cid, "messageId": msg_id, "to": person.get("displayName"),
                          "status": st}, indent=1))
        return
    print(f"sent to {person.get('displayName', '?')}")


async def cmd_post(a: dict[str, Any], args: argparse.Namespace) -> None:
    conv = await resolve_conversation(a, args.conversation)
    text = require_body(args)
    msg_id, st = await send_message(a, str(conv["id"]), text)
    if args.json:
        print(json.dumps({"conversation": conv["id"], "messageId": msg_id, "status": st}, indent=1))
        return
    print(f"posted to {conv_name(conv)}")


async def cmd_reply(a: dict[str, Any], args: argparse.Namespace) -> None:
    conv = await resolve_conversation(a, args.conversation)
    text = require_body(args)
    msg_id, st = await send_message(a, str(conv["id"]), text, args.message)
    if args.json:
        print(json.dumps({"conversation": conv["id"], "messageId": msg_id,
                          "root": args.message, "status": st}, indent=1))
        return
    print(f"replied in {conv_name(conv)}")


async def cmd_edit_message(a: dict[str, Any], args: argparse.Namespace) -> None:
    conv = await resolve_conversation(a, args.conversation)
    text = require_body(args)
    path = (f"/users/ME/conversations/{urllib.parse.quote(str(conv['id']), safe='')}"
            f"/messages/{urllib.parse.quote(args.message, safe='')}")
    payload = {"content": message_html(text), "messagetype": "RichText/Html", "contenttype": "text"}
    st, _, _ = await chatsvc_call(a, path, "PUT", payload)
    if args.json:
        print(json.dumps({"conversation": conv["id"], "messageId": args.message, "status": st}, indent=1))
        return
    print(f"edited {args.message}")


async def cmd_delete_message(a: dict[str, Any], args: argparse.Namespace) -> None:
    conv = await resolve_conversation(a, args.conversation)
    path = (f"/users/ME/conversations/{urllib.parse.quote(str(conv['id']), safe='')}"
            f"/messages/{urllib.parse.quote(args.message, safe='')}?behavior=softDelete")
    st, _, _ = await chatsvc_call(a, path, "DELETE")
    if args.json:
        print(json.dumps({"conversation": conv["id"], "messageId": args.message, "status": st}, indent=1))
        return
    print(f"deleted {args.message}")


async def reaction(a: dict[str, Any], args: argparse.Namespace, method: str) -> None:
    conv = await resolve_conversation(a, args.conversation)
    path = (f"/users/ME/conversations/{urllib.parse.quote(str(conv['id']), safe='')}"
            f"/messages/{urllib.parse.quote(args.message, safe='')}/properties?name=emotions")
    emotions: dict[str, Any] = {"key": args.emoji}
    if method == "PUT":
        emotions["value"] = int(time.time() * 1000)
    st, _, _ = await chatsvc_call(a, path, method, {"emotions": emotions})
    if args.json:
        print(json.dumps({"conversation": conv["id"], "messageId": args.message,
                          "emoji": args.emoji, "status": st}, indent=1))
        return
    verb = "reacted" if method == "PUT" else "removed reaction"
    print(f"{verb} {args.emoji} on {args.message}")


async def cmd_react(a: dict[str, Any], args: argparse.Namespace) -> None:
    await reaction(a, args, "PUT")


async def cmd_unreact(a: dict[str, Any], args: argparse.Namespace) -> None:
    await reaction(a, args, "DELETE")


async def cmd_mark_read(a: dict[str, Any], args: argparse.Namespace) -> None:
    conv = await resolve_conversation(a, args.conversation)
    msg_id = await latest_message_id(a, str(conv["id"]))
    now = int(time.time() * 1000)
    horizon = f"{now};{now};{msg_id}"
    path = (f"/users/ME/conversations/{urllib.parse.quote(str(conv['id']), safe='')}"
            "/properties?name=consumptionhorizon")
    st, _, _ = await chatsvc_call(a, path, "PUT", {"consumptionhorizon": horizon})
    if args.json:
        print(json.dumps({"conversation": conv["id"], "messageId": msg_id, "status": st}, indent=1))
        return
    print(f"marked read: {conv_name(conv)}")
