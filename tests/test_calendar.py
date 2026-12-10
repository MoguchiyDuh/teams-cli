import io
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from teams_cli.calendar import (
    GRAPH_UTC,
    calendar_window,
    cmd_calendar,
    cmd_calendars,
    cmd_create_event,
    cmd_delete_event,
    cmd_event,
    cmd_respond_event,
    cmd_update_event,
    edge_local,
    event_body_text,
    event_lines,
    event_page,
    event_payload,
    event_scope,
    local_clock,
    local_stamp,
    parse_event_time,
    recurrence_label,
    resolve_calendar,
    resolve_event,
)

EVENT_ID = "A" * 48


@pytest.fixture
def utc_zone(monkeypatch: pytest.MonkeyPatch) -> Any:
    original = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    if original is None:
        monkeypatch.delenv("TZ", raising=False)
    else:
        monkeypatch.setenv("TZ", original)
    time.tzset()


def stamp(date_time: str, zone: str = "UTC") -> dict[str, str]:
    return {"dateTime": date_time, "timeZone": zone}


def make_event(**overrides: Any) -> dict[str, Any]:
    base = {
        "id": EVENT_ID,
        "subject": "Standup",
        "start": stamp("2026-12-10T09:00:00"),
        "end": stamp("2026-12-10T09:30:00"),
    }
    base.update(overrides)
    return base


def event_args(ns: Any, **overrides: Any) -> Any:
    values = {
        "selector": None,
        "calendar": None,
        "subject": None,
        "start": None,
        "end": None,
        "body": None,
        "location": None,
        "timezone": "UTC",
        "attendee": None,
        "all_day": None,
        "online": None,
        "json": False,
    }
    values.update(overrides)
    return ns(**values)


def calendar_args(ns: Any, **overrides: Any) -> Any:
    values = {
        "calendar": None,
        "past": 0,
        "days": 7,
        "limit": 30,
        "detail": False,
        "json": False,
    }
    values.update(overrides)
    return ns(**values)


def test_calendars_request_json_and_text(api, run, auth, ns, capsys) -> None:
    rows = [
        {"id": "cal-default", "name": "Calendar", "isDefaultCalendar": True,
         "canEdit": True, "extra": "kept"},
        {"id": "cal-read", "name": "Holidays", "isDefaultCalendar": False, "canEdit": False},
    ]
    api.route("GET", "/me/calendars", payload={"value": rows})

    run(cmd_calendars(auth, ns(json=True)))

    request = api.last("/me/calendars")
    assert request.method == "GET"
    assert "$top=100" in str(request.url)
    assert "$select=id,name,color,hexColor,isDefaultCalendar,canEdit,owner,changeKey" in str(request.url)
    assert request.headers["Authorization"].startswith("Bearer ")
    assert json.loads(capsys.readouterr().out) == rows

    run(cmd_calendars(auth, ns(json=False)))
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("* cal-default")
    assert lines[0].endswith("edit")
    assert lines[1].startswith("  cal-read")
    assert lines[1].endswith("read")


def test_resolve_calendar_default_exact_id_and_folded_name(api, run, auth) -> None:
    rows = [
        {"id": "cal-default", "name": "Work Calendar", "isDefaultCalendar": True},
        {"id": "work", "name": "Team", "isDefaultCalendar": False},
        {"id": "other", "name": "Café Team", "isDefaultCalendar": False},
    ]
    api.route("GET", "/me/calendars", payload={"value": rows})

    assert run(resolve_calendar(auth, None))["id"] == "cal-default"
    assert run(resolve_calendar(auth, "work"))["id"] == "work"
    assert run(resolve_calendar(auth, "cafe"))["id"] == "other"


def test_resolve_calendar_ambiguous(api, run, auth, capsys) -> None:
    rows = [
        {"id": "cal-a", "name": "Team A"},
        {"id": "cal-b", "name": "Team B"},
    ]
    api.route("GET", "/me/calendars", payload={"value": rows})

    with pytest.raises(SystemExit):
        run(resolve_calendar(auth, "team"))

    err = capsys.readouterr().err
    assert "amb: cal-a" in err
    assert "amb: cal-b" in err
    assert "matches multiple calendars, be specific" in err


def test_resolve_calendar_missing(api, run, auth, capsys) -> None:
    api.route("GET", "/me/calendars", payload={"value": [{"id": "cal-a", "name": "Team A"}]})

    with pytest.raises(SystemExit):
        run(resolve_calendar(auth, "nope"))

    assert "calendar not found: nope" in capsys.readouterr().err


def test_resolve_calendar_no_calendars(api, run, auth, capsys) -> None:
    api.route("GET", "/me/calendars", payload={"value": []})

    with pytest.raises(SystemExit):
        run(resolve_calendar(auth, None))

    assert "no calendars" in capsys.readouterr().err


def test_calendar_window() -> None:
    window = calendar_window(2, 5)
    start, end = window.split("&")
    assert start.startswith("startDateTime=")
    assert end.startswith("endDateTime=")
    left = datetime.strptime(start.removeprefix("startDateTime="), "%Y-%m-%dT%H:%M:%SZ")
    right = datetime.strptime(end.removeprefix("endDateTime="), "%Y-%m-%dT%H:%M:%SZ")
    assert abs((right - left) - timedelta(days=7)) < timedelta(seconds=2)


def test_event_scope() -> None:
    assert event_scope(None) == "/me"
    assert event_scope({"id": "a/b c"}) == "/me/calendars/a%2Fb%20c"


def test_event_page_sends_utc_header_query_and_limit(api, run, auth) -> None:
    rows = [make_event(id=f"event-{i}", subject=f"Event {i}") for i in range(3)]
    api.route("GET", "/calendarView", payload={"value": rows})

    result = run(event_page(auth, None, 1, 3, 2))

    assert result == rows[:2]
    request = api.last("/calendarView")
    assert request.method == "GET"
    assert request.headers["Prefer"] == GRAPH_UTC["Prefer"]
    assert request.headers["Prefer"] == 'outlook.timezone="UTC"'
    url = str(request.url)
    assert "$top=100" in url
    assert "$orderby=start/dateTime" in url
    assert "$select=id,subject,start,end,isAllDay,location,organizer,attendees" in url
    assert "startDateTime=" in url
    assert "endDateTime=" in url
    assert len(api.calls("/calendarView")) == 1


def test_resolve_event_by_id(api, run, auth) -> None:
    event = make_event(subject="Detailed")
    api.route("GET", f"/me/events/{EVENT_ID}", payload=event)

    result = run(resolve_event(auth, EVENT_ID))

    assert result == event
    assert api.calls("/calendarView") == []
    assert api.last(f"/me/events/{EVENT_ID}").headers["Prefer"] == GRAPH_UTC["Prefer"]


def test_resolve_event_id_404_falls_back_to_subject(api, run, auth) -> None:
    subject = f"{EVENT_ID} sync"
    api.route("GET", f"/me/events/{EVENT_ID}", status=404,
              payload={"error": {"code": "notFound", "message": "gone"}})
    api.route("GET", "/calendarView", payload={"value": [make_event(subject=subject)]})

    result = run(resolve_event(auth, EVENT_ID))

    assert result["subject"] == subject
    assert len(api.calls("/calendarView")) == 1


def test_resolve_event_id_server_error_and_not_found(api, run, auth, capsys) -> None:
    api.route("GET", f"/me/events/{EVENT_ID}", status=500,
              payload={"error": {"code": "boom", "message": "exploded"}})
    api.route("GET", "/calendarView", payload={"value": []})

    with pytest.raises(SystemExit):
        run(resolve_event(auth, EVENT_ID))
    assert "calendar request failed: 500 boom: exploded" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        run(resolve_event(auth, "missing"))
    assert "event not found: missing" in capsys.readouterr().err


def test_resolve_event_recurring_series_deduped(api, run, auth) -> None:
    rows = [
        make_event(id="instance-1", seriesMasterId="series-1", subject="Weekly"),
        make_event(id="instance-2", seriesMasterId="series-1", subject="Weekly"),
    ]
    api.route("GET", "/calendarView", payload={"value": rows})

    result = run(resolve_event(auth, "weekly"))

    assert result["id"] == "instance-1"


def test_resolve_event_series_ambiguity(api, run, auth, capsys) -> None:
    rows = [
        make_event(id="series-a-instance", seriesMasterId="series-a", subject="Weekly",
                   start=stamp("2026-12-10T09:00:00")),
        make_event(id="series-b-instance", seriesMasterId="series-b", subject="Weekly",
                   start=stamp("2026-12-11T09:00:00")),
    ]
    api.route("GET", "/calendarView", payload={"value": rows})

    with pytest.raises(SystemExit):
        run(resolve_event(auth, "weekly"))

    err = capsys.readouterr().err
    assert "amb: series-a-instance" in err
    assert "amb: series-b-instance" in err
    assert "matches multiple events, be specific" in err


def test_resolve_event_substring_ambiguity(api, run, auth, capsys) -> None:
    rows = [
        make_event(id="event-a", subject="Planning A"),
        make_event(id="event-b", subject="Planning B"),
    ]
    api.route("GET", "/calendarView", payload={"value": rows})

    with pytest.raises(SystemExit):
        run(resolve_event(auth, "planning"))

    err = capsys.readouterr().err
    assert "amb: event-a" in err
    assert "amb: event-b" in err
    assert "matches multiple events, be specific" in err


def test_recurrence_label() -> None:
    weekly = {
        "pattern": {"type": "weekly", "interval": 2,
                    "daysOfWeek": ["monday", "wednesday"]},
        "range": {"type": "endDate", "endDate": "2026-12-31"},
    }
    assert recurrence_label(weekly) == (
        "weekly every 2 monday,wednesday endDate until 2026-12-31"
    )
    numbered = {"pattern": {"type": "daily"},
                "range": {"type": "numbered", "numberOfOccurrences": 5}}
    assert recurrence_label(numbered) == "daily numbered x5"
    assert recurrence_label(None) == ""
    assert recurrence_label({}) == ""
    assert recurrence_label("daily") == ""


def test_edge_local_variants() -> None:
    offset = edge_local(stamp("2026-12-10T09:00:00+02:00", "Europe/Berlin"))
    assert offset == datetime(2026, 12, 10, 7, tzinfo=UTC)
    implicit = edge_local({"dateTime": "2026-12-10T09:00:00"})
    assert implicit == datetime(2026, 12, 10, 9, tzinfo=UTC)
    naive = edge_local(stamp("2026-12-10T09:30:00", "Europe/Berlin"))
    assert naive == datetime(2026, 12, 10, 9, 30)
    assert naive.tzinfo is None
    assert edge_local({}) is None
    assert edge_local({"dateTime": "not-a-time"}) is None


def test_local_stamp_and_clock_utc(utc_zone) -> None:
    edge = stamp("2026-12-10T09:00:00+02:00", "Europe/Berlin")
    assert local_stamp(edge) == "2026-12-10 07:00 UTC"
    assert local_clock(edge) == "07:00"
    assert local_clock(edge, full=True) == "2026-12-10 07:00"
    assert local_clock({"dateTime": "2026-12-10T09:00:00"}, full=True) == "2026-12-10 09:00"
    assert local_stamp({}) == ""
    assert local_clock({}) == ""
    assert local_clock({}, full=True) == ""


def test_local_clock_naive_non_utc() -> None:
    edge = stamp("2026-12-10T09:30:00", "Europe/Berlin")
    assert local_clock(edge) == "09:30"
    assert local_clock(edge, full=True) == "2026-12-10 09:30"


def test_local_stamp_naive_non_utc() -> None:
    assert local_stamp({
        "dateTime": "2026-12-10T09:30:00",
        "timeZone": "Europe/Berlin",
    }) == "2026-12-10 09:30"


def test_event_lines_full_and_minimal(utc_zone) -> None:
    event = make_event(
        isAllDay=True,
        location={"displayName": "Room 1"},
        organizer={"emailAddress": {"name": "Alice", "address": "alice@example.com"}},
        responseStatus={"response": "accepted"},
        type="seriesMaster",
        recurrence={"pattern": {"type": "daily"},
                    "range": {"type": "endDate", "endDate": "2026-12-31"}},
        onlineMeeting={"joinUrl": "https://teams.example/join"},
        attendees=[
            {"emailAddress": {"name": "Bob", "address": "bob@example.com"},
             "status": {"response": "accepted"}},
            "bogus",
        ],
        body={"contentType": "html", "content": "<p>Agenda &amp; notes</p>"},
        webLink="https://outlook.example/event",
    )

    lines = event_lines(event)

    assert "subject:   Standup" in lines
    assert "start:     2026-12-10 09:00 UTC" in lines
    assert "end:       2026-12-10 09:30 UTC" in lines
    assert "all-day:   yes" in lines
    assert "location:  Room 1" in lines
    assert "organizer: Alice <alice@example.com>" in lines
    assert "response:  accepted" in lines
    assert "type:      seriesMaster" in lines
    assert "recurring: daily endDate until 2026-12-31" in lines
    assert "join:      https://teams.example/join" in lines
    assert "  attendee: Bob <bob@example.com> accepted" in lines
    assert "Agenda & notes" in lines
    assert "web:       https://outlook.example/event" in lines

    assert event_lines({"subject": "Solo"}) == [
        "subject:   Solo",
        "start:     ",
        "end:       ",
    ]


def test_cmd_calendar_text_detail(api, run, auth, ns, capsys, utc_zone) -> None:
    rows = [make_event(
        location={"displayName": "Room 1"},
        responseStatus={"response": "accepted"},
        onlineMeeting={"joinUrl": "https://teams.example/j"},
        recurrence={"pattern": {"type": "daily"},
                    "range": {"type": "endDate", "endDate": "2026-12-31"}},
    )]
    api.route("GET", "/calendarView", payload={"value": rows})

    run(cmd_calendar(auth, calendar_args(ns, detail=True)))

    out = capsys.readouterr().out
    assert "2026-12-10 09:00 - 09:30  Standup  @Room 1" in out
    assert "    accepted  online  daily endDate until 2026-12-31" in out
    assert api.last("/calendarView").headers["Prefer"] == GRAPH_UTC["Prefer"]


def test_cmd_calendar_json(api, run, auth, ns, capsys) -> None:
    rows = [make_event(
        onlineMeeting={"joinUrl": "https://teams.example/j"},
        isOnlineMeeting=True,
        responseStatus={"response": "accepted"},
        seriesMasterId="series-1",
        isCancelled=False,
    )]
    api.route("GET", "/calendarView", payload={"value": rows})

    run(cmd_calendar(auth, calendar_args(ns, json=True)))

    out = json.loads(capsys.readouterr().out)
    assert out == rows
    assert out[0]["onlineMeeting"]["joinUrl"] == "https://teams.example/j"
    assert out[0]["seriesMasterId"] == "series-1"


def test_cmd_event_json_with_attachments(api, run, auth, ns, capsys) -> None:
    detail = make_event(subject="With files", hasAttachments=True)
    api.route("GET", f"/me/events/{EVENT_ID}/attachments", payload={"value": [
        {"id": "att-1", "name": "notes.txt", "contentType": "text/plain",
         "size": 12, "isInline": False},
    ]})
    api.route("GET", f"/me/events/{EVENT_ID}", payload=detail)

    run(cmd_event(auth, ns(selector=EVENT_ID, calendar=None, json=True)))

    out = json.loads(capsys.readouterr().out)
    assert out["event"]["id"] == EVENT_ID
    assert out["event"]["subject"] == "With files"
    assert out["attachments"] == [
        {"id": "att-1", "name": "notes.txt", "contentType": "text/plain",
         "size": 12, "isInline": False},
    ]
    assert "$select=id,name,contentType,size,isInline" in str(api.last("/attachments").url)
    detail_calls = [r for r in api.requests
                    if r.url.path.endswith(f"/me/events/{EVENT_ID}")]
    assert detail_calls
    assert all(r.headers["Prefer"] == GRAPH_UTC["Prefer"] for r in detail_calls)


def test_parse_event_time() -> None:
    payload, parsed = parse_event_time("2026-12-10T09:00:00+02:00", "Europe/Berlin")
    assert payload == {"dateTime": "2026-12-10T07:00:00", "timeZone": "UTC"}
    assert parsed.utcoffset() == timedelta(hours=2)

    payload, parsed = parse_event_time("2026-12-10T09:00:00", "Europe/Berlin")
    assert payload == {"dateTime": "2026-12-10T09:00:00", "timeZone": "Europe/Berlin"}
    assert parsed.tzinfo is None

    with pytest.raises(SystemExit):
        parse_event_time("not-a-time", "UTC")


def test_event_body_text(monkeypatch, ns) -> None:
    assert event_body_text(ns(body="explicit"), True) == "explicit"
    assert event_body_text(ns(body=None), False) is None

    monkeypatch.setattr(sys, "stdin", io.StringIO("  hello\n"))
    assert event_body_text(ns(body=None), True) == "  hello\n"

    monkeypatch.setattr(sys, "stdin", io.StringIO("   \n"))
    assert event_body_text(ns(body=None), True) is None

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Tty("piped"))
    assert event_body_text(ns(body=None), True) is None


def test_event_payload(ns) -> None:
    args = event_args(
        ns,
        subject="Sync",
        start="2026-12-10T09:00:00",
        end="2026-12-10T10:00:00",
        body="agenda",
        location="Room 1",
        timezone="Europe/Berlin",
        all_day=False,
        online=True,
        attendee=["a@example.com"],
    )

    payload = event_payload(args)

    assert payload["subject"] == "Sync"
    assert payload["start"] == {"dateTime": "2026-12-10T09:00:00", "timeZone": "Europe/Berlin"}
    assert payload["end"] == {"dateTime": "2026-12-10T10:00:00", "timeZone": "Europe/Berlin"}
    assert payload["body"] == {"contentType": "Text", "content": "agenda"}
    assert payload["location"] == {"displayName": "Room 1"}
    assert payload["isAllDay"] is False
    assert payload["isOnlineMeeting"] is True
    assert payload["onlineMeetingProvider"] == "teamsForBusiness"
    assert payload["attendees"] == [
        {"emailAddress": {"address": "a@example.com"}, "type": "required"},
    ]

    assert event_payload(event_args(ns), False) == {}
    assert event_payload(event_args(ns, online=False), False) == {"isOnlineMeeting": False}


def test_event_payload_validation(ns) -> None:
    with pytest.raises(SystemExit):
        event_payload(event_args(
            ns,
            start="2026-12-10T09:00:00+02:00",
            end="2026-12-10T10:00:00",
        ), False)

    with pytest.raises(SystemExit):
        event_payload(event_args(
            ns,
            start="2026-12-10T10:00:00",
            end="2026-12-10T10:00:00",
        ), False)

    with pytest.raises(SystemExit):
        event_payload(event_args(ns, subject="Sync", attendee=["bad"]), False)


def test_cmd_create_event(api, run, auth, ns, capsys, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    created = {
        "id": EVENT_ID,
        "webLink": "https://outlook.example/created",
        "start": stamp("2026-12-10T09:00:00"),
        "end": stamp("2026-12-10T10:00:00"),
    }
    api.route("POST", "/me/events", status=201, payload=created)
    api.route("GET", "/me/calendars", payload={"value": [
        {"id": "cal-1", "name": "Work"},
        {"id": "cal-2", "name": "Empty"},
    ]})
    api.route("POST", "/me/calendars/cal-2/events", payload={"webLink": "no id"})
    api.route("POST", "/me/calendars/", payload={"id": "cal-event"})

    args = event_args(
        ns,
        subject="Sync",
        start="2026-12-10T09:00:00",
        end="2026-12-10T10:00:00",
        json=True,
    )
    run(cmd_create_event(auth, args))

    request = api.last("/me/events")
    assert request.method == "POST"
    assert json.loads(request.content) == {
        "subject": "Sync",
        "start": {"dateTime": "2026-12-10T09:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-12-10T10:00:00", "timeZone": "UTC"},
    }
    assert json.loads(capsys.readouterr().out) == {
        "status": 201,
        "id": EVENT_ID,
        "webLink": "https://outlook.example/created",
        "start": created["start"],
        "end": created["end"],
    }

    run(cmd_create_event(auth, event_args(
        ns,
        subject="Sync",
        start="2026-12-10T09:00:00",
        end="2026-12-10T10:00:00",
        calendar="cal-1",
    )))
    assert api.last("/me/calendars/").method == "POST"
    assert api.last("/me/calendars/").url.path.endswith("/me/calendars/cal-1/events")
    assert "created cal-event" in capsys.readouterr().out

    with pytest.raises(SystemExit):
        run(cmd_create_event(auth, event_args(ns)))
    assert "--subject, --start, and --end are required" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        run(cmd_create_event(auth, event_args(
            ns,
            subject="Sync",
            start="2026-12-10T09:00:00",
            end="2026-12-10T10:00:00",
            calendar="cal-2",
        )))
    assert "event creation returned no id" in capsys.readouterr().err


def test_cmd_update_event(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/calendarView", payload={"value": [make_event(subject="Standup")]})
    api.route("PATCH", f"/me/events/{EVENT_ID}",
              payload={"id": EVENT_ID, "webLink": "https://outlook.example/updated"})

    run(cmd_update_event(auth, event_args(ns, selector="Standup", subject="Renamed", json=True)))

    request = api.last("/me/events/")
    assert request.method == "PATCH"
    assert json.loads(request.content) == {"subject": "Renamed"}
    assert json.loads(capsys.readouterr().out) == {
        "status": 200,
        "id": EVENT_ID,
        "webLink": "https://outlook.example/updated",
    }

    with pytest.raises(SystemExit):
        run(cmd_update_event(auth, event_args(ns, selector="Standup")))
    assert "nothing to update" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        run(cmd_update_event(auth, event_args(
            ns,
            selector="Standup",
            start="2026-12-10T09:00:00",
        )))
    assert "--start and --end must be updated together" in capsys.readouterr().err


def test_cmd_delete_event(api, run, auth, ns, capsys) -> None:
    api.route("GET", f"/me/events/{EVENT_ID}", payload=make_event(subject="Standup"))
    api.route("DELETE", f"/me/events/{EVENT_ID}", status=204)

    run(cmd_delete_event(auth, ns(selector=EVENT_ID, calendar=None, json=False)))

    assert api.last(f"/me/events/{EVENT_ID}").method == "DELETE"
    assert "deleted Standup" in capsys.readouterr().out


def test_cmd_respond_event(api, run, auth, ns, capsys) -> None:
    api.route("GET", f"/me/events/{EVENT_ID}", payload=make_event(subject="Standup"))
    actions = {
        "accept": "accept",
        "tentative": "tentativelyAccept",
        "decline": "decline",
    }
    for action in actions.values():
        api.route("POST", f"/{action}", status=204)

    for response, action in actions.items():
        run(cmd_respond_event(auth, ns(
            selector=EVENT_ID,
            response=response,
            body="ok",
            calendar=None,
            json=False,
        )))
        request = api.last(f"/{action}")
        assert request.method == "POST"
        assert request.url.path.endswith(f"/me/events/{EVENT_ID}/{action}")
        assert json.loads(request.content) == {"comment": "ok", "sendResponse": True}

    out = capsys.readouterr().out
    assert "responded accept" in out
    assert "responded tentative" in out
    assert "responded decline" in out

    with pytest.raises(SystemExit):
        run(cmd_respond_event(auth, ns(
            selector=EVENT_ID,
            response="maybe",
            body=None,
            calendar=None,
            json=False,
        )))
    assert "response must be accept, tentative, or decline" in capsys.readouterr().err
