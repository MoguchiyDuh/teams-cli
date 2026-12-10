import argparse
import html
import json
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .calendar import GRAPH_UTC, event_page, local_stamp
from .core import (
    AMS_SUFFIX,
    JOIN_HOSTS,
    MESSAGE_ID_RE,
    SCOPE_IC3,
    SCOPE_SPACES,
    SCOPE_SUBSTRATE,
    SUBSTRATE_BASE,
    conversation_pages,
    die,
    fetch_to,
    fold,
    graph,
    graph_detail,
    graph_fetch,
    http_full,
    local_download_name,
    quote_segment,
    save_auth,
    teams_headers,
    token,
    trusted_service_link,
)
from .mail import legacy_address
from .models import DriveRef
from .storage import download_graph_content, item_ref, limit_value
from .teams import (
    conv_kind,
    conv_name,
    message_url,
    msg_sender,
    read_messages,
    strip_html,
)


def join_link(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        die("untrusted meeting join url")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        die("untrusted meeting join url")
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or port not in (None, 443) or host not in JOIN_HOSTS):
        die("untrusted meeting join url")
    path = urllib.parse.unquote(parsed.path)
    if "\x00" in path or any(part in (".", "..") for part in path.split("/")):
        die("untrusted meeting join url")
    if not path.startswith(("/l/meetup-join/", "/meet/")):
        die("untrusted meeting join url")
    return url


def ams_link(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        die("untrusted Teams media url")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        die("untrusted Teams media url")
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or port not in (None, 443) or not host.endswith(AMS_SUFFIX)):
        die("untrusted Teams media url")
    path = urllib.parse.unquote(parsed.path)
    if not path.startswith("/v1/objects/") or any(part in (".", "..") for part in path.split("/")):
        die("untrusted Teams media url")
    return url


async def skype_token(a: dict[str, Any]) -> str:
    cached = a.get("tokens", {}).get("skype") or {}
    if cached.get("exp", 0) > time.time() + 60 and isinstance(cached.get("token"), str):
        return str(cached["token"])
    spaces = await token(a, "spaces", SCOPE_SPACES)
    st, _, raw = await http_full("https://authsvc.teams.microsoft.com/v1.0/authz", {
        "Authorization": f"Bearer {spaces}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }, b"{}", "POST")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        die(f"Skype token exchange returned non-json response {st}")
    tokens = body.get("tokens") if isinstance(body, dict) else None
    value = tokens.get("skypeToken") if isinstance(tokens, dict) else None
    if st != 200 or not isinstance(value, str) or not value:
        die(f"Skype token exchange failed: {st}")
    expires = tokens.get("expiresIn", 86400)
    lifetime = int(expires) if isinstance(expires, (int, float)) else 86400
    a.setdefault("tokens", {})["skype"] = {
        "token": value, "exp": time.time() + max(lifetime, 60), "scope": "skypetoken",
    }
    save_auth(a)
    return value


async def meeting_conversations(a: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in await conversation_pages(a) if conv_kind(c) == "meeting"]


def online_join(event: dict[str, Any]) -> str:
    meeting = event.get("onlineMeeting")
    if isinstance(meeting, dict) and isinstance(meeting.get("joinUrl"), str):
        return str(meeting["joinUrl"])
    value = event.get("onlineMeetingUrl")
    return str(value) if isinstance(value, str) else ""


def row_stamp(row: dict[str, Any], key: str = "start") -> str:
    return local_stamp({"dateTime": row.get(key), "timeZone": row.get("timeZone")})


def meeting_row(event: dict[str, Any]) -> dict[str, Any]:
    organizer = legacy_address(event.get("organizer"))
    attendees = event.get("attendees") if isinstance(event.get("attendees"), list) else []
    return {
        "id": event.get("id"),
        "subject": event.get("subject") or "",
        "start": (event.get("start") or {}).get("dateTime"),
        "end": (event.get("end") or {}).get("dateTime"),
        "timeZone": (event.get("start") or {}).get("timeZone"),
        "organizer": organizer,
        "attendeeCount": len(attendees),
        "response": (event.get("responseStatus") or {}).get("response"),
        "joinUrl": online_join(event),
        "threadId": "",
        "iCalUId": event.get("iCalUId"),
        "seriesMasterId": event.get("seriesMasterId"),
        "eventType": event.get("type"),
        "cancelled": bool(event.get("isCancelled")),
        "source": "calendar",
    }


async def meetings(a: dict[str, Any], past: int, days: int,
             limit: int | None = None) -> list[dict[str, Any]]:
    events = [e for e in await event_page(a, None, past, days, None)
              if e.get("isOnlineMeeting") or online_join(e)]
    rows = [meeting_row(e) for e in events]
    conversations = await meeting_conversations(a)
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for conversation in conversations:
        name = conv_name(conversation)
        if name:
            by_subject.setdefault(fold(name), []).append(conversation)
    matched: set[str] = set()
    for row in rows:
        candidates = by_subject.get(fold(str(row.get("subject") or "")), [])
        if len(candidates) == 1:
            cid = str(candidates[0].get("id") or "")
            if cid:
                row["threadId"] = cid
                matched.add(cid)
    for conversation in conversations:
        cid = str(conversation.get("id") or "")
        if cid in matched:
            continue
        last = conversation.get("lastMessage") if isinstance(conversation.get("lastMessage"), dict) else {}
        rows.append({
            "id": cid,
            "subject": conv_name(conversation),
            "start": last.get("originalarrivaltime") or last.get("composetime") or "",
            "end": "",
            "timeZone": "",
            "organizer": {"Name": "", "Address": ""},
            "attendeeCount": len(conversation.get("memberProperties") or {}),
            "response": "",
            "joinUrl": "",
            "threadId": cid,
            "iCalUId": "",
            "seriesMasterId": "",
            "eventType": "meetingChat",
            "cancelled": False,
            "source": "chat",
        })
    rows.sort(key=lambda r: str(r.get("start") or ""))
    return rows[:limit] if limit is not None else rows


def meeting_distance(row: dict[str, Any], now: datetime | None = None) -> float:
    reference = now or datetime.now(UTC)
    try:
        value = datetime.fromisoformat(str(row.get("start") or ""))
    except ValueError:
        return float("inf")
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return abs((value - reference).total_seconds())


async def resolve_meeting(a: dict[str, Any], selector: str,
                    past: int = 365, days: int = 365) -> dict[str, Any]:
    if selector.startswith("19:meeting_") and selector.endswith("@thread.v2"):
        conversations = [c for c in await meeting_conversations(a) if c.get("id") == selector]
        if conversations:
            name = conv_name(conversations[0])
            candidates = [r for r in await meetings(a, past, days)
                          if r.get("threadId") == selector]
            if candidates:
                return min(candidates, key=meeting_distance)
            return {
                "id": selector, "threadId": selector, "subject": name, "start": "", "end": "",
                "joinUrl": "", "source": "chat",
            }
    if MESSAGE_ID_RE.fullmatch(selector):
        st, _, raw = await graph_fetch(a, f"/me/events/{quote_segment(selector)}")
        if st == 200 and isinstance(raw, dict) and (
                raw.get("isOnlineMeeting") or online_join(raw)):
            row = meeting_row(raw)
            matches = [c for c in await meeting_conversations(a)
                       if fold(conv_name(c)) == fold(str(row.get("subject") or ""))]
            if len(matches) == 1:
                row["threadId"] = str(matches[0].get("id") or "")
            return row
        if st not in (200, 400, 404):
            die(f"meeting request failed: {st}{graph_detail(raw)}")
    rows = await meetings(a, past, days)
    exact = [r for r in rows if selector in (str(r.get("id") or ""),
                                              str(r.get("threadId") or ""),
                                              str(r.get("iCalUId") or ""))]
    if exact:
        if len(exact) == 1:
            return exact[0]
        dated = [r for r in exact if str(r.get("id") or "") == selector]
        if len(dated) == 1:
            return dated[0]
        return min(exact, key=meeting_distance)
    hits = [r for r in rows if fold(selector) in fold(str(r.get("subject") or ""))]
    if not hits:
        die(f"meeting not found: {selector}")
    if len(hits) > 1:
        for row in hits:
            start = row_stamp(row)[:16]
            print(f"amb: {row.get('id')}  {start}  {row.get('subject', '')}", file=sys.stderr)
        die("matches multiple meetings, use an event or thread id")
    return hits[0]


async def meeting_detail(a: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    event_id = str(row.get("id") or "")
    if event_id and not event_id.startswith("19:"):
        st, _, raw = await graph_fetch(a, f"/me/events/{quote_segment(event_id)}",
                                       headers=GRAPH_UTC)
        if st == 200 and isinstance(raw, dict):
            detail = meeting_row(raw)
            detail["threadId"] = row.get("threadId") or ""
            detail["event"] = raw
            row = detail
    thread_id = str(row.get("threadId") or "")
    if thread_id:
        recs = await recording_rows(a, thread_id, 200)
        row = {**row, "recordingCount": len(recs),
               "hasTranscript": any(r.get("hasTranscript") for r in recs)}
    else:
        row = {**row, "recordingCount": 0, "hasTranscript": False}
    return row


async def cmd_meetings(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await meetings(a, args.past, args.days, limit_value(args.limit))
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for row in rows:
        start = row_stamp(row)[:16]
        mark = "join" if row.get("joinUrl") else "chat"
        print(f"{start:16}  {mark:4}  {str(row.get('response') or '')[:10]:10}  "
              f"{str(row.get('subject') or '')[:56]}  {row.get('id')}")


async def cmd_meeting(a: dict[str, Any], args: argparse.Namespace) -> None:
    row = await meeting_detail(a, await resolve_meeting(a, args.selector))
    if args.json:
        print(json.dumps(row, indent=1))
        return
    print(f"subject:     {row.get('subject', '')}")
    print(f"start:       {row_stamp(row)}")
    print(f"end:         {row_stamp(row, 'end')}")
    print(f"response:    {row.get('response') or ''}")
    print(f"organizer:   {(row.get('organizer') or {}).get('Name') or ''}")
    print(f"attendees:   {row.get('attendeeCount') or 0}")
    print(f"event id:    {row.get('id') or ''}")
    print(f"thread id:   {row.get('threadId') or ''}")
    print(f"recordings:  {row.get('recordingCount') or 0}")
    print(f"transcript:  {'yes' if row.get('hasTranscript') else 'no'}")
    if row.get("joinUrl"):
        print(f"join:        {row['joinUrl']}")


async def cmd_meeting_chat(a: dict[str, Any], args: argparse.Namespace) -> None:
    row = await resolve_meeting(a, args.selector)
    thread_id = str(row.get("threadId") or "")
    if not thread_id:
        die("meeting has no available chat thread")
    messages = await read_messages(a, thread_id, limit_value(args.limit) or 50)
    if args.json:
        print(json.dumps(messages, indent=1))
        return
    for message in messages:
        timestamp = str(message.get("originalarrivaltime") or message.get("composetime") or "")
        body = strip_html(str(message.get("content") or ""))
        if body:
            print(f"[{timestamp[:16].replace('T', ' ')}] {msg_sender(message)}: {body}")


def xml_items(content: str) -> list[dict[str, str]]:
    decoded = html.unescape(content)
    rows: list[dict[str, str]] = []
    for match in re.finditer(r"<item\b([^>]*)>", decoded, re.IGNORECASE):
        attrs: dict[str, str] = {}
        for key, quoted, single in re.findall(
                r"([\w:-]+)=(?:\"([^\"]*)\"|'([^']*)')", match.group(1)):
            attrs[key.lower()] = html.unescape(quoted or single)
        if attrs:
            rows.append(attrs)
    return rows


def xml_value(content: str, tag: str) -> str:
    match = re.search(fr"<{re.escape(tag)}(?:\s[^>]*)?>(.*?)</{re.escape(tag)}>",
                      html.unescape(content), re.IGNORECASE | re.DOTALL)
    return strip_html(match.group(1)).strip() if match else ""


async def recording_rows(a: dict[str, Any], thread_id: str,
                   limit: int = 200) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for message in await read_messages(a, thread_id, limit):
        if str(message.get("messagetype") or "") != "RichText/Media_CallRecording":
            continue
        content = str(message.get("content") or "")
        items = xml_items(content)
        by_type = {str(item.get("type") or ""): item for item in items}
        one_drive = by_type.get("onedriveForBusinessVideo") or {}
        title = xml_value(content, "Title") or "Meeting recording"
        status = xml_value(content, "RecordingStatus")
        rows.append({
            "id": message.get("id"),
            "threadId": thread_id,
            "title": title,
            "time": message.get("originalarrivaltime") or message.get("composetime") or "",
            "status": status,
            "types": sorted(k for k in by_type if k),
            "hasTranscript": bool(by_type.get("amsTranscript")),
            "downloadable": bool(one_drive.get("driveid") and one_drive.get("driveitemid")
                                 or by_type.get("amsVideo")),
            "webUrl": one_drive.get("uri") or "",
            "_driveId": one_drive.get("driveid") or "",
            "_driveItemId": one_drive.get("driveitemid") or "",
            "_videoUrl": (by_type.get("amsVideo") or {}).get("uri") or "",
            "_transcriptUrl": (by_type.get("amsTranscript") or {}).get("uri") or "",
        })
    return rows


def public_recording(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if not key.startswith("_")}


def resolve_recording(rows: list[dict[str, Any]], selector: str) -> dict[str, Any]:
    exact = [r for r in rows if selector == str(r.get("id") or "")]
    hits = exact or [r for r in rows if fold(selector) in fold(str(r.get("title") or ""))]
    if not hits:
        die(f"recording not found: {selector}")
    if len(hits) > 1 and not exact:
        for row in hits:
            print(f"amb: {row.get('id')}  {row.get('time', '')}  {row.get('title', '')}",
                  file=sys.stderr)
        die("matches multiple recordings, use a recording id")
    return hits[0]


def parse_vtt(raw: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for block in raw.replace("\r", "").split("\n\n"):
        lines = block.splitlines()
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue
        start, end = [part.strip().split()[0] for part in lines[timing].split("-->", 1)]
        body = " ".join(lines[timing + 1:])
        speaker_match = re.search(r"<v\s+([^>]+)>", body, re.IGNORECASE)
        speaker = html.unescape(speaker_match.group(1)).strip() if speaker_match else ""
        text = html.unescape(re.sub(r"<[^>]*>", "", body)).strip()
        if text:
            entries.append({"start": start, "end": end, "speaker": speaker, "text": text})
    return entries


def transcript_json_entries(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, str) or not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        die("meeting transcript contains invalid JSON")
    raw = parsed.get("entries") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        die("meeting transcript has an unexpected entry shape")
    rows: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        rows.append({
            "start": re.sub(r"0{4}$", "", str(entry.get("startOffset") or "")),
            "end": re.sub(r"0{4}$", "", str(entry.get("endOffset") or "")),
            "speaker": str(entry.get("speakerDisplayName") or ""),
            "text": text,
        })
    return rows


async def substrate_transcript(a: dict[str, Any], thread_id: str,
                         meeting_date: str) -> dict[str, Any] | None:
    escaped = thread_id.replace("'", "''")
    date_filter = ""
    if meeting_date:
        try:
            center = datetime.fromisoformat(meeting_date)
            before = center - timedelta(days=1)
            after = center + timedelta(days=1)
            date_filter = (f" AND FileCreatedTime gt {before.astimezone(UTC).isoformat()}"
                           f" AND FileCreatedTime lt {after.astimezone(UTC).isoformat()}")
        except ValueError:
            date_filter = ""
    select = "SharePointItem,Visualization,ItemProperties/Default/MeetingCallId,ItemProperties/Default/DriveId,ItemProperties/Default/RecordingStartDateTime,ItemProperties/Default/RecordingEndDateTime,ItemProperties/Default/TranscriptJson,ItemProperties/Default/DocumentLink"
    query = urllib.parse.urlencode({
        "$filter": f"ItemProperties/Default/MeetingThreadId eq '{escaped}'{date_filter}",
        "$orderby": "FileCreatedTime desc",
        "$select": select,
    })
    url = f"{SUBSTRATE_BASE}/api/beta/me/WorkingSetFiles/?{query}"
    st, _, raw = await http_full(url, {
        "Authorization": f"Bearer {await token(a, 'substrate', SCOPE_SUBSTRATE)}",
        "Accept": "application/json",
        "Prefer": 'substrate.flexibleschema,outlook.data-source="Substrate",exchange.behavior="SubstrateFiles"',
    })
    if st in (400, 403, 404):
        return None
    if st != 200:
        die(f"transcript lookup failed: {st}")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        die("transcript lookup returned non-json data")
    page = body.get("value") if isinstance(body, dict) else None
    if not isinstance(page, list):
        die("transcript lookup returned an unexpected shape")
    for item in page:
        if not isinstance(item, dict):
            continue
        properties = item.get("ItemProperties") or {}
        default = properties.get("Default") if isinstance(properties, dict) else {}
        if not isinstance(default, dict):
            continue
        entries = transcript_json_entries(default.get("TranscriptJson"))
        if entries:
            viz = item.get("Visualization") if isinstance(item.get("Visualization"), dict) else {}
            return {
                "source": "substrate",
                "title": viz.get("Title") or "",
                "start": default.get("RecordingStartDateTime") or "",
                "end": default.get("RecordingEndDateTime") or "",
                "entries": entries,
            }
    return None


async def ams_text(a: dict[str, Any], url: str) -> tuple[int, str]:
    checked = ams_link(url)
    st, _, raw = await http_full(checked, {"Authorization": f"skype_token {await skype_token(a)}"})
    if st != 200:
        return st, ""
    try:
        return st, raw.decode("utf-8")
    except UnicodeDecodeError:
        die("meeting transcript is not UTF-8 text")


async def chat_transcript(a: dict[str, Any], thread_id: str,
                    meeting_date: str) -> dict[str, Any] | None:
    recordings = await recording_rows(a, thread_id, 500)
    if meeting_date:
        day = meeting_date[:10]
        dated = [r for r in recordings if str(r.get("time") or "").startswith(day)]
        if dated:
            recordings = dated
    for recording in recordings:
        url = str(recording.get("_transcriptUrl") or "")
        if not url:
            continue
        status, raw = await ams_text(a, url)
        if status in (403, 404, 410):
            continue
        if status != 200:
            die(f"transcript download failed: {status}")
        entries = parse_vtt(raw)
        if entries:
            return {
                "source": "meeting-chat",
                "title": recording.get("title") or "",
                "start": recording.get("time") or "",
                "end": "",
                "entries": entries,
            }
    return None


async def transcript_result(a: dict[str, Any], meeting: dict[str, Any]) -> dict[str, Any]:
    thread_id = str(meeting.get("threadId") or "")
    if not thread_id:
        die("meeting has no available chat thread")
    date = str(meeting.get("start") or "")
    result = await substrate_transcript(a, thread_id, date)
    if result is None:
        result = await chat_transcript(a, thread_id, date)
    if result is None:
        die("no transcript available for this meeting")
    entries = result["entries"]
    result["threadId"] = thread_id
    result["entryCount"] = len(entries)
    result["speakers"] = sorted({str(e.get("speaker") or "") for e in entries if e.get("speaker")})
    return result


async def cmd_transcript(a: dict[str, Any], args: argparse.Namespace) -> None:
    result = await transcript_result(a, await resolve_meeting(a, args.selector))
    if args.json:
        print(json.dumps(result, indent=1))
        return
    for entry in result["entries"]:
        speaker = f" {entry['speaker']}:" if entry.get("speaker") else ""
        print(f"[{entry.get('start', '')}]{speaker} {entry.get('text', '')}")


async def cmd_recordings(a: dict[str, Any], args: argparse.Namespace) -> None:
    meeting = await resolve_meeting(a, args.selector)
    thread_id = str(meeting.get("threadId") or "")
    if not thread_id:
        die("meeting has no available chat thread")
    rows = [public_recording(r) for r in await recording_rows(a, thread_id, 500)]
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for row in rows:
        timestamp = str(row.get("time") or "")[:16].replace("T", " ")
        mark = "download" if row.get("downloadable") else "metadata"
        print(f"{timestamp:16}  {mark:8}  {str(row.get('status') or '')[:12]:12}  "
              f"{str(row.get('title') or '')[:54]}  {row.get('id')}")


async def stream_ams(a: dict[str, Any], url: str, out: Path) -> tuple[int, int, str]:
    checked = ams_link(url)
    headers = {"Authorization": f"skype_token {await skype_token(a)}"}
    return await fetch_to(checked, out, headers, failure="recording download")


async def cmd_recording_download(a: dict[str, Any], args: argparse.Namespace) -> None:
    meeting = await resolve_meeting(a, args.meeting)
    thread_id = str(meeting.get("threadId") or "")
    if not thread_id:
        die("meeting has no available chat thread")
    recording = resolve_recording(await recording_rows(a, thread_id, 500), args.recording)
    out = Path(args.out) if args.out else Path(local_download_name(
        str(recording.get("title") or "meeting-recording") + ".mp4"))
    drive_id = str(recording.get("_driveId") or "")
    item_id = str(recording.get("_driveItemId") or "")
    if drive_id and item_id:
        raw = await graph(a, f"/drives/{quote_segment(drive_id)}/items/{quote_segment(item_id)}")
        ref = item_ref(raw, drive_id)
        drive = DriveRef(drive_id, "", "", "", "")
        status, count, digest = await download_graph_content(a, drive, ref, out)
    else:
        video = str(recording.get("_videoUrl") or "")
        if not video:
            die("recording has no downloadable content")
        status, count, digest = await stream_ams(a, video, out)
    result = {"file": str(out), "bytes": count, "sha256": digest, "status": status,
              "recordingId": recording.get("id")}
    if args.json:
        print(json.dumps(result, indent=1))
        return
    print(f"{out} ({count} bytes)")


async def optional_messages(a: dict[str, Any], conversation_id: str,
                      limit: int) -> list[dict[str, Any]]:
    base = message_url(a, conversation_id)
    url = f"{base}?view=msnp24Equivalent|supportsMessageProperties&pageSize=50&startTime=1"
    headers = teams_headers(a, await token(a, "ic3", SCOPE_IC3))
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_url: str | None = url
    while next_url and len(rows) < limit:
        if next_url != url:
            next_url = trusted_service_link(next_url, url, "/api/chatsvc/")
        if next_url in seen:
            die("paging loop detected")
        seen.add(next_url)
        st, _, raw = await http_full(next_url, headers)
        if st in (403, 404):
            return rows
        if st != 200:
            die(f"call history request failed: {st}")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            die("call history returned non-json data")
        page = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(page, list):
            die("call history returned an unexpected shape")
        rows.extend(x for x in page if isinstance(x, dict))
        metadata = body.get("_metadata") if isinstance(body.get("_metadata"), dict) else {}
        link = metadata.get("backwardLink")
        next_url = link if isinstance(link, str) and link else None
    return rows[:limit]


def xml_fragment(content: str) -> ET.Element:
    decoded = html.unescape(content)
    decoded = re.sub(r"&(?!#\d+;|#x[0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]+;)",
                     "&amp;", decoded)
    try:
        return ET.fromstring(f"<root>{decoded}</root>")
    except ET.ParseError:
        die("call event contains malformed XML")


def element_text(root: ET.Element, tag: str) -> str:
    element = root.find(f".//{tag}")
    return (element.text or "").strip() if element is not None else ""


def call_event(message: dict[str, Any], conversation: dict[str, Any]) -> dict[str, Any]:
    root = xml_fragment(str(message.get("content") or ""))
    participants: list[str] = []
    for part in root.findall(".//part"):
        name = element_text(part, "displayName") or element_text(part, "name")
        if name and name not in participants:
            participants.append(name)
    start = element_text(root, "startTime") or element_text(root, "conversationStartTime")
    end = element_text(root, "endTime")
    duration = 0
    if start and end:
        try:
            first = datetime.fromisoformat(start)
            last = datetime.fromisoformat(end)
            duration = max(0, int((last - first).total_seconds()))
        except ValueError:
            duration = 0
    call_id = element_text(root, "callId")
    return {
        "id": call_id or message.get("id"),
        "messageId": message.get("id"),
        "conversation": conversation.get("id"),
        "topic": conv_name(conversation),
        "event": element_text(root, "callEventType"),
        "meetingType": element_text(root, "meetingType"),
        "subject": element_text(root, "subject") or conv_name(conversation),
        "start": start or message.get("originalarrivaltime") or message.get("composetime") or "",
        "end": end,
        "duration": duration,
        "participantCount": len(participants),
        "participants": participants,
        "iCalUId": element_text(root, "iCalUid"),
        "ended": root.find(".//ended") is not None or element_text(root, "callEventType") == "callEnded",
    }


def merge_call(target: dict[str, Any], update: dict[str, Any]) -> None:
    if str(update.get("start") or "") and (
            not target.get("start") or str(update["start"]) < str(target["start"])):
        target["start"] = update["start"]
    if str(update.get("end") or "") and (
            not target.get("end") or str(update["end"]) > str(target["end"])):
        target["end"] = update["end"]
    for key in ("subject", "topic", "meetingType", "iCalUId", "conversation"):
        if not target.get(key) and update.get(key):
            target[key] = update[key]
    target["ended"] = bool(target.get("ended") or update.get("ended"))
    target["event"] = update.get("event") or target.get("event")
    participants = list(target.get("participants") or [])
    for participant in update.get("participants") or []:
        if participant not in participants:
            participants.append(participant)
    target["participants"] = participants
    target["participantCount"] = len(participants)
    if target.get("start") and target.get("end"):
        try:
            first = datetime.fromisoformat(str(target["start"]))
            last = datetime.fromisoformat(str(target["end"]))
            target["duration"] = max(0, int((last - first).total_seconds()))
        except ValueError:
            pass


async def calls(a: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for conversation in await conversation_pages(a, 200):
        cid = str(conversation.get("id") or "")
        if not cid or cid.startswith("48:"):
            continue
        for message in await optional_messages(a, cid, 100):
            if str(message.get("messagetype") or message.get("type") or "") != "Event/Call":
                continue
            row = call_event(message, conversation)
            key = str(row.get("id") or f"{cid}:{message.get('id')}")
            if key in merged:
                merge_call(merged[key], row)
            else:
                merged[key] = row
    rows = sorted(merged.values(), key=lambda r: str(r.get("start") or ""), reverse=True)
    return rows[:limit] if limit is not None else rows


async def resolve_call(a: dict[str, Any], selector: str) -> dict[str, Any]:
    rows = await calls(a)
    exact = [r for r in rows if selector in (str(r.get("id") or ""),
                                              str(r.get("messageId") or ""))]
    if exact:
        return exact[0]
    hits = [r for r in rows if any(
        fold(selector) in fold(value) for value in (
            str(r.get("subject") or ""), str(r.get("topic") or ""),
            *(str(p) for p in r.get("participants") or []),
        )
    )]
    if not hits:
        die(f"call not found: {selector}")
    if len(hits) > 1:
        for row in hits:
            print(f"amb: {row.get('id')}  {str(row.get('start') or '')[:16]}  "
                  f"{row.get('subject', '')}", file=sys.stderr)
        die("matches multiple calls, use a call id")
    return hits[0]


async def cmd_calls(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await calls(a, limit_value(args.limit))
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for row in rows:
        start = row_stamp(row)[:16]
        duration = int(row.get("duration") or 0)
        print(f"{start:16}  {duration // 60:>4}m  {str(row.get('event') or '')[:12]:12}  "
              f"{str(row.get('subject') or '')[:52]}  {row.get('id')}")


async def cmd_call(a: dict[str, Any], args: argparse.Namespace) -> None:
    row = await resolve_call(a, args.selector)
    if args.json:
        print(json.dumps(row, indent=1))
        return
    print(f"subject:      {row.get('subject', '')}")
    print(f"start:        {row.get('start', '')}")
    print(f"end:          {row.get('end', '')}")
    print(f"duration:     {row.get('duration', 0)} seconds")
    print(f"event:        {row.get('event', '')}")
    print(f"meeting type: {row.get('meetingType', '')}")
    print(f"participants: {row.get('participantCount', 0)}")
    for participant in row.get("participants") or []:
        print(f"  {participant}")


async def cmd_join(a: dict[str, Any], args: argparse.Namespace) -> None:
    from .native import join_coordinates, launch_call

    meeting = await resolve_meeting(a, args.selector)
    url = join_link(str(meeting.get("joinUrl") or ""))
    request = join_coordinates(
        url,
        str(meeting.get("threadId") or ""),
        not args.audio_only,
    )
    if not request["thread_id"]:
        die("meeting join link has no thread id")
    result = {
        "url": url,
        "eventId": meeting.get("id"),
        "threadId": meeting.get("threadId"),
        "subject": meeting.get("subject"),
        "native": True,
        "video": request["video"],
    }
    if args.dry_run or args.json:
        result["request"] = request
        print(json.dumps(result, indent=1))
        return
    try:
        status = await launch_call(a, request)
    except RuntimeError as error:
        die(str(error))
    if status != 0:
        die(f"native call client exited with status {status}")
