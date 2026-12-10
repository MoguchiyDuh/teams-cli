import argparse
import json
import sys
import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import Any

from .core import (
    MESSAGE_ID_RE,
    die,
    fold,
    graph_detail,
    graph_fetch,
    graph_page,
    limit_value,
    quote_segment,
)
from .mail import email_address, legacy_address
from .teams import strip_html

CALENDAR_SELECT = ("id,name,color,hexColor,isDefaultCalendar,canEdit,owner,changeKey")
EVENT_LIST_SELECT = ("id,subject,start,end,isAllDay,location,organizer,attendees,responseStatus,"
                     "recurrence,onlineMeeting,onlineMeetingUrl,seriesMasterId,type,webLink,"
                     "bodyPreview,iCalUId,isOnlineMeeting,isCancelled")
GRAPH_UTC = {"Prefer": 'outlook.timezone="UTC"'}

async def calendars(a: dict[str, Any]) -> list[dict[str, Any]]:
    return await graph_page(a, f"/me/calendars?$top=100&$select={CALENDAR_SELECT}")


async def resolve_calendar(a: dict[str, Any], sel: str | None) -> dict[str, Any]:
    rows = await calendars(a)
    if not rows:
        die("no calendars")
    if not sel:
        for c in rows:
            if c.get("isDefaultCalendar"):
                return c
        return rows[0]
    exact = [c for c in rows if sel == str(c.get("id") or "")]
    if exact:
        return exact[0]
    hits = [c for c in rows if fold(sel) in fold(str(c.get("name") or ""))]
    if not hits:
        die(f"calendar not found: {sel}")
    if len(hits) > 1:
        for c in hits:
            print(f"amb: {c.get('id')}  {c.get('name', '')}", file=sys.stderr)
        die("matches multiple calendars, be specific")
    return hits[0]


def calendar_window(past: int, days: int) -> str:
    now = datetime.now(UTC)
    fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (f"startDateTime={fmt(now - timedelta(days=past))}"
            f"&endDateTime={fmt(now + timedelta(days=days))}")


def event_scope(calendar: dict[str, Any] | None) -> str:
    return f"/me/calendars/{quote_segment(str(calendar['id']))}" if calendar else "/me"


async def event_page(a: dict[str, Any], calendar: dict[str, Any] | None, past: int, days: int,
               limit: int | None) -> list[dict[str, Any]]:
    qs = (f"{calendar_window(past, days)}&$top=100&$orderby=start/dateTime"
          f"&$select={urllib.parse.quote(EVENT_LIST_SELECT, safe=',')}")
    return await graph_page(a, f"{event_scope(calendar)}/calendarView?{qs}", limit,
                            headers=GRAPH_UTC)


async def resolve_event(a: dict[str, Any], sel: str,
                  calendar: dict[str, Any] | None = None) -> dict[str, Any]:
    if MESSAGE_ID_RE.fullmatch(sel):
        st, _, raw = await graph_fetch(a, f"/me/events/{quote_segment(sel)}", headers=GRAPH_UTC)
        if st == 200 and isinstance(raw, dict):
            return raw
        if st not in (400, 404):
            die(f"calendar request failed: {st}{graph_detail(raw)}")
    rows = await event_page(a, calendar, 30, 365, 500)
    exact = [e for e in rows if fold(sel) == fold(str(e.get("subject") or ""))]
    if exact:
        series: dict[str, dict[str, Any]] = {}
        for e in exact:
            series.setdefault(str(e.get("seriesMasterId") or e.get("id") or ""), e)
        if len(series) > 1:
            for e in series.values():
                start = local_stamp(e.get("start") or {})
                print(f"amb: {e.get('id')}  {start}  {e.get('subject', '')}", file=sys.stderr)
            die("matches multiple events, be specific")
        return next(iter(series.values()))
    hits = [e for e in rows if fold(sel) in fold(str(e.get("subject") or ""))]
    if not hits:
        die(f"event not found: {sel}")
    if len(hits) > 1:
        for e in hits:
            start = local_stamp(e.get("start") or {})
            print(f"amb: {e.get('id')}  {start}  {e.get('subject', '')}", file=sys.stderr)
        die("matches multiple events, be specific")
    return hits[0]


def recurrence_label(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    pattern = raw.get("pattern") or {}
    span = raw.get("range") or {}
    parts = [str(pattern.get("type") or "")]
    interval = pattern.get("interval")
    if isinstance(interval, int) and interval > 1:
        parts.append(f"every {interval}")
    days = pattern.get("daysOfWeek") or []
    if isinstance(days, list) and days:
        parts.append(",".join(str(d) for d in days))
    if span.get("type"):
        parts.append(str(span["type"]))
    if span.get("endDate"):
        parts.append(f"until {span['endDate']}")
    if span.get("numberOfOccurrences"):
        parts.append(f"x{span['numberOfOccurrences']}")
    return " ".join(p for p in parts if p)


def edge_local(edge: dict[str, Any]) -> datetime | None:
    raw = str(edge.get("dateTime") or "")
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if value.tzinfo is None:
        zone = str(edge.get("timeZone") or "")
        if zone.upper() in ("", "UTC"):
            value = value.replace(tzinfo=UTC)
        else:
            return value
    return value.astimezone()


def local_stamp(edge: dict[str, Any]) -> str:
    value = edge_local(edge)
    if value is None:
        return str(edge.get("dateTime") or "")[:16].replace("T", " ")
    text = f"{value:%Y-%m-%d %H:%M}"
    zone = value.tzname()
    return f"{text} {zone}" if zone else text


def local_clock(edge: dict[str, Any], full: bool = False) -> str:
    value = edge_local(edge)
    if value is None:
        raw = str(edge.get("dateTime") or "")
        return raw[:16].replace("T", " ") if full else raw[11:16]
    return f"{value:%Y-%m-%d %H:%M}" if full else f"{value:%H:%M}"


def event_lines(event: dict[str, Any]) -> list[str]:
    start = event.get("start") or {}
    end = event.get("end") or {}
    lines = [
        f"subject:   {event.get('subject', '')}",
        f"start:     {local_stamp(start)}",
        f"end:       {local_stamp(end)}",
    ]
    if event.get("isAllDay"):
        lines.append("all-day:   yes")
    if (event.get("location") or {}).get("displayName"):
        lines.append(f"location:  {event['location']['displayName']}")
    organizer = legacy_address(event.get("organizer"))
    if organizer.get("Address") or organizer.get("Name"):
        lines.append(f"organizer: {organizer.get('Name') or '?'} <{organizer.get('Address') or '?'}>")
    response = str((event.get("responseStatus") or {}).get("response") or "")
    if response:
        lines.append(f"response:  {response}")
    if event.get("type"):
        lines.append(f"type:      {event['type']}")
    recurrence = recurrence_label(event.get("recurrence"))
    if recurrence:
        lines.append(f"recurring: {recurrence}")
    join_url = str((event.get("onlineMeeting") or {}).get("joinUrl") or "")
    if join_url:
        lines.append(f"join:      {join_url}")
    for attendee in event.get("attendees") or []:
        if not isinstance(attendee, dict):
            continue
        who = legacy_address(attendee)
        status = str((attendee.get("status") or {}).get("response") or "")
        label = who.get("Name") or who.get("Address") or "?"
        lines.append(f"  attendee: {label} <{who.get('Address') or '?'}> {status}".rstrip())
    body = strip_html(str((event.get("body") or {}).get("content") or ""))
    if body:
        lines.append("")
        lines.append(body)
    if event.get("webLink"):
        lines.append("")
        lines.append(f"web:       {event['webLink']}")
    return lines


async def cmd_calendars(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await calendars(a)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for c in rows:
        mark = "*" if c.get("isDefaultCalendar") else " "
        edit = "edit" if c.get("canEdit") else "read"
        print(f"{mark} {c.get('id')!s:44}  {c.get('name') or ''!s:32}  {edit}")


async def cmd_calendar(a: dict[str, Any], args: argparse.Namespace) -> None:
    calendar = await resolve_calendar(a, args.calendar) if args.calendar else None
    rows = await graph_page(a, f"{event_scope(calendar)}/calendarView?{calendar_window(args.past, args.days)}"
                         f"&$top=100&$orderby=start/dateTime", limit_value(args.limit),
                         headers=GRAPH_UTC)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for e in rows:
        start = local_clock(e.get("start") or {}, full=True)
        end = local_clock(e.get("end") or {})
        loc = (e.get("location") or {}).get("displayName", "")
        extra = f"  @{loc}" if loc else ""
        print(f"{start} - {end}  {str(e.get('subject', ''))[:62]}{extra}")
        if args.detail:
            response = str((e.get("responseStatus") or {}).get("response") or "")
            join_url = str((e.get("onlineMeeting") or {}).get("joinUrl") or "")
            recurrence = recurrence_label(e.get("recurrence"))
            bits = [b for b in (response, "online" if join_url else "",
                                recurrence) if b]
            if bits:
                print(f"    {'  '.join(bits)}")


async def cmd_event(a: dict[str, Any], args: argparse.Namespace) -> None:
    calendar = await resolve_calendar(a, args.calendar) if args.calendar else None
    event = await resolve_event(a, args.selector, calendar)
    event_id = str(event.get("id") or "")
    st, _, detail = await graph_fetch(a, f"/me/events/{quote_segment(event_id)}", headers=GRAPH_UTC)
    if st == 200 and isinstance(detail, dict):
        event = detail
    attachments: list[dict[str, Any]] = []
    if event.get("hasAttachments"):
        attachments = await graph_page(a, f"/me/events/{quote_segment(event_id)}/attachments"
                                    "?$top=100&$select=id,name,contentType,size,isInline")
    if args.json:
        print(json.dumps({"event": event, "attachments": attachments}, indent=1))
        return
    print("\n".join(event_lines(event)))
    if attachments:
        print()
        print("attachments:")
        for r in attachments:
            print(f"  {r.get('size') or 0!s:>9}  {r.get('contentType') or ''!s:24}  "
                  f"{r.get('name') or ''!s}  {r.get('id') or ''!s}")


def parse_event_time(value: str, tz: str) -> tuple[dict[str, str], datetime]:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        die(f"invalid date-time: {value}")
    if parsed.tzinfo is not None:
        return ({"dateTime": parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
                 "timeZone": "UTC"}, parsed)
    return ({"dateTime": parsed.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}, parsed)


def event_body_text(args: argparse.Namespace, allow_stdin: bool) -> str | None:
    if args.body is not None:
        return args.body
    if not allow_stdin or sys.stdin.isatty():
        return None
    text = sys.stdin.read()
    return text if text.strip() else None


def event_payload(args: argparse.Namespace, allow_stdin: bool = False) -> dict[str, Any]:
    tz = args.timezone or "UTC"
    payload: dict[str, Any] = {}
    if args.subject is not None:
        payload["subject"] = args.subject
    if args.start is not None:
        payload["start"], start = parse_event_time(args.start, tz)
    else:
        start = None
    if args.end is not None:
        payload["end"], end = parse_event_time(args.end, tz)
    else:
        end = None
    if start is not None and end is not None:
        if (start.tzinfo is None) != (end.tzinfo is None):
            die("start and end must both include or both omit a time zone")
        if end <= start:
            die("end must be after start")
    body_text = event_body_text(args, allow_stdin)
    if body_text is not None:
        payload["body"] = {"contentType": "Text", "content": body_text}
    if args.location is not None:
        payload["location"] = {"displayName": args.location}
    if args.all_day is not None:
        payload["isAllDay"] = args.all_day
    if args.online is not None:
        payload["isOnlineMeeting"] = args.online
        if args.online:
            payload["onlineMeetingProvider"] = "teamsForBusiness"
    if args.attendee:
        payload["attendees"] = [{"emailAddress": {"address": email_address(v)},
                                 "type": "required"} for v in args.attendee]
    return payload


async def cmd_create_event(a: dict[str, Any], args: argparse.Namespace) -> None:
    if not args.subject or args.start is None or args.end is None:
        die("--subject, --start, and --end are required")
    payload = event_payload(args, True)
    path = "/me/events"
    if args.calendar:
        calendar = await resolve_calendar(a, args.calendar)
        path = f"/me/calendars/{quote_segment(str(calendar['id']))}/events"
    st, _, raw = await graph_fetch(a, path, "POST", payload)
    if st not in (200, 201):
        die(f"calendar request failed: {st}{graph_detail(raw)}")
    event = raw if isinstance(raw, dict) else {}
    if not event.get("id"):
        die("event creation returned no id")
    if args.json:
        print(json.dumps({"status": st, "id": event.get("id"),
                          "webLink": event.get("webLink"), "start": event.get("start"),
                          "end": event.get("end")}, indent=1))
        return
    print(f"created {event.get('id', '')}")


async def cmd_update_event(a: dict[str, Any], args: argparse.Namespace) -> None:
    calendar = await resolve_calendar(a, args.calendar) if args.calendar else None
    event = await resolve_event(a, args.selector, calendar)
    payload = event_payload(args)
    if not payload:
        die("nothing to update")
    if ("start" in payload) != ("end" in payload):
        die("--start and --end must be updated together")
    st, _, raw = await graph_fetch(a, f"/me/events/{quote_segment(str(event.get('id')))}",
                             "PATCH", payload)
    if st not in (200, 201):
        die(f"calendar request failed: {st}{graph_detail(raw)}")
    updated = raw if isinstance(raw, dict) else {}
    if args.json:
        print(json.dumps({"status": st, "id": updated.get("id") or event.get("id"),
                          "webLink": updated.get("webLink")}, indent=1))
        return
    print(f"updated {updated.get('id') or event.get('id')}")


async def cmd_delete_event(a: dict[str, Any], args: argparse.Namespace) -> None:
    calendar = await resolve_calendar(a, args.calendar) if args.calendar else None
    event = await resolve_event(a, args.selector, calendar)
    st, _, _ = await graph_fetch(a, f"/me/events/{quote_segment(str(event.get('id')))}", "DELETE")
    if st not in (200, 204):
        die(f"calendar request failed: {st}")
    if args.json:
        print(json.dumps({"status": st, "id": event.get("id")}, indent=1))
        return
    print(f"deleted {str(event.get('subject') or '')[:60]}")


async def cmd_respond_event(a: dict[str, Any], args: argparse.Namespace) -> None:
    actions = {"accept": "accept", "tentative": "tentativelyAccept", "decline": "decline"}
    if args.response not in actions:
        die("response must be accept, tentative, or decline")
    calendar = await resolve_calendar(a, args.calendar) if args.calendar else None
    event = await resolve_event(a, args.selector, calendar)
    payload = {"comment": args.body or "", "sendResponse": True}
    st, _, _ = await graph_fetch(a, f"/me/events/{quote_segment(str(event.get('id')))}/"
                              f"{actions[args.response]}", "POST", payload)
    if st not in (200, 202, 204):
        die(f"calendar request failed: {st}")
    if args.json:
        print(json.dumps({"status": st, "id": event.get("id"),
                          "response": args.response}, indent=1))
        return
    print(f"responded {args.response} to {str(event.get('subject') or '')[:60]}")
