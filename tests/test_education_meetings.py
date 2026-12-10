import json
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import pytest

from teams_cli import education, meetings

AMS = "https://media.asyncgw.teams.microsoft.com"


def work_item(**values: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"id": "a1", "classId": "c1", "displayName": "Final Essay",
                           "dueDateTime": "2026-12-11T23:59:00Z", "status": "assigned"}
    row.update(values)
    return row


def detail_payload(**values: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "a1",
        "displayName": "Final Essay",
        "status": "assigned",
        "dueDateTime": "2026-12-11T23:59:00Z",
        "closeDateTime": "2026-12-12T23:59:00Z",
        "allowLateSubmissions": True,
        "allowStudentsToUndoTurnIn": True,
        "instructions": {"content": "<p>Write the <b>essay</b></p>"},
        "resources": [{
            "id": "r1",
            "status": "published",
            "resource": {"displayName": "prompt.txt", "fileUrl": "https://example.test/prompt",
                         "@odata.type": "#microsoft.education.assignments.api.educationFileResource"},
        }],
        "rubric": {"displayName": "Essay Rubric",
                   "levels": [{"displayName": "Exceeds",
                               "description": {"content": "<p>great</p>"}}]},
        "webUrl": "https://teams.example/assignment/a1",
    }
    row.update(values)
    return row


def submission_payload(**values: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "s1",
        "status": "returned",
        "submittedDateTime": "2026-12-10T10:00:00Z",
        "returnedDateTime": "2026-12-10T12:00:00Z",
        "resourcesFolderUrl": "https://graph.microsoft.com/v1.0/drives/drive1/items/folder1",
        "resources": [{"id": "wr1", "status": "draft",
                       "resource": {"displayName": "draft.docx"}}],
        "submittedResources": [{"id": "sr1", "resource": {"displayName": "final.docx"}}],
        "outcomes": [{"points": 9, "feedback": {"content": "<p>Nice work</p>"}}],
        "webUrl": "https://teams.example/submission/s1",
    }
    row.update(values)
    return row


def install_assignment_api(api: Any, *, class_id: str = "c1", assignment_id: str = "a1",
                           work: list[dict[str, Any]] | None = None,
                           detail: dict[str, Any] | None = None,
                           submission: dict[str, Any] | None = None) -> None:
    base = f"/classes/{class_id}/assignments/{assignment_id}"
    api.route("GET", f"{base}/submissions",
              payload={"value": [submission if submission is not None else submission_payload()]})
    api.route("GET", base, payload=detail if detail is not None else detail_payload())
    api.route("GET", "/me/work", payload={"value": work if work is not None else [
        work_item(id=assignment_id, classId=class_id)]})
    api.route("GET", "/me/classes",
              payload={"value": [{"id": class_id, "name": "Biology", "role": "student"}]})


def event(**values: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "evt-1",
        "subject": "Weekly Sync",
        "start": {"dateTime": "2026-12-10T09:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-12-10T10:00:00", "timeZone": "UTC"},
        "isOnlineMeeting": True,
        "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/abc"},
        "organizer": {"emailAddress": {"name": "Ann", "address": "ann@example.edu"}},
        "attendees": [{"emailAddress": {"address": "bob@example.edu"}},
                      {"emailAddress": {"address": "cara@example.edu"}}],
        "responseStatus": {"response": "accepted"},
        "iCalUId": "ical-1",
        "seriesMasterId": None,
        "type": "singleInstance",
        "isCancelled": False,
    }
    row.update(values)
    return row


def conversation(cid: str, topic: str = "", **values: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"id": cid, "threadProperties": {"topic": topic}}
    row.update(values)
    return row


def recording_content(title: str, *, message_id: str = "m1", time: str = "2026-12-10T09:05:00Z",
                      drive_id: str = "", item_id: str = "", video: str = "",
                      transcript: str = "") -> dict[str, Any]:
    items: list[str] = []
    if drive_id:
        items.append(f'<item type="onedriveForBusinessVideo" driveid="{drive_id}" '
                     f'driveitemid="{item_id}" uri="https://contoso.example/{item_id}"/>')
    if video:
        items.append(f'<item type="amsVideo" uri="{video}"/>')
    if transcript:
        items.append(f'<item type="amsTranscript" uri="{transcript}"/>')
    items.append(f"<Title>{title}</Title><RecordingStatus>Success</RecordingStatus>")
    return {"id": message_id, "messagetype": "RichText/Media_CallRecording",
            "content": "".join(items), "originalarrivaltime": time}


def local_display(raw: str) -> str:
    return datetime.fromisoformat(raw).replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")


def local_zone() -> str:
    return datetime.fromisoformat("2026-12-10T09:00:00").replace(tzinfo=UTC).astimezone().tzname()


def test_edu_page_pages_and_trims(api: Any, run: Any, auth: dict[str, Any]) -> None:
    next_link = "https://assignments.edu.cloud.microsoft/api/v1.0/edu/me/classes2"
    api.route("GET", "/me/classes2", payload={"value": [{"id": "c4"}, {"id": "c5"}]})
    api.route("GET", "/me/classes", payload={"value": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}],
                                             "@odata.nextLink": next_link})

    rows = run(education.edu_page(auth, "/me/classes?$top=100", 4))

    assert [row["id"] for row in rows] == ["c1", "c2", "c3", "c4"]
    first = api.calls("/me/classes")[0]
    assert first.url.path == "/api/v1.0/edu/me/classes"
    assert first.headers["Authorization"].startswith("Bearer ")
    assert api.calls("/me/classes2")


def test_edu_page_detects_paging_loop(api: Any, run: Any, auth: dict[str, Any], capsys: Any) -> None:
    same = "https://assignments.edu.cloud.microsoft/api/v1.0/edu/me/classes?$top=100"
    api.route("GET", "/me/classes", payload={"value": [{"id": "c1"}], "@odata.nextLink": same})

    with pytest.raises(SystemExit):
        run(education.edu_page(auth, "/me/classes?$top=100"))

    assert "paging loop detected" in capsys.readouterr().err


def test_edu_get_and_edu_call(api: Any, run: Any, auth: dict[str, Any], capsys: Any) -> None:
    api.route("GET", "/classes/c1/assignments/a1", payload={"id": "a1"})
    api.route("POST", "/classes/c1/assignments/a1/submissions/s1/submit", status=202,
              payload={"status": "submitted"})
    api.route("POST", "/me/work", status=403,
              payload={"error": {"code": "Forbidden", "message": "denied"}})
    api.route("POST", "/broken", status=500, text="oops")

    detail = run(education.edu_get(auth, "/classes/c1/assignments/a1"))
    assert detail == {"id": "a1"}
    st, parsed = run(education.edu_call(
        auth, "/classes/c1/assignments/a1/submissions/s1/submit", "POST", {"x": 1}, ok=(202,)))
    assert (st, parsed) == (202, {"status": "submitted"})
    posted = api.last("/submissions/s1/submit")
    assert posted.content == b'{"x": 1}'
    assert posted.headers["Content-Type"] == "application/json"

    with pytest.raises(SystemExit):
        run(education.edu_call(auth, "/me/work", "POST", {"x": 1}))
    assert "education request failed: 403 Forbidden: denied" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        run(education.edu_call(auth, "/broken", "POST"))
    assert "education request failed: 500" in capsys.readouterr().err


def test_class_names_falls_back_to_display_name(api: Any, run: Any, auth: dict[str, Any]) -> None:
    api.route("GET", "/me/classes", payload={"value": [
        {"id": "c1", "name": "Biology"},
        {"id": "c2", "displayName": "Chemistry"},
        {"id": "c3"},
    ]})

    names = run(education.class_names(auth))

    assert names == {"c1": "Biology", "c2": "Chemistry", "c3": ""}
    assert "$top=100" in str(api.last("/me/classes").url)


def test_resolve_assignment_by_id_and_name(api: Any, run: Any, auth: dict[str, Any]) -> None:
    rows = [work_item(), work_item(id="a2", displayName="Reading Log"),
            work_item(id="a3", displayName="Essay Draft")]
    api.route("GET", "/me/work", payload={"value": rows})

    assert run(education.resolve_assignment(auth, "a2"))["id"] == "a2"
    assert run(education.resolve_assignment(auth, "reading log"))["id"] == "a2"
    request = api.last("/me/work")
    assert "$expand=submissions" in str(request.url)


def test_resolve_assignment_ambiguous_and_missing(api: Any, run: Any, auth: dict[str, Any],
                                                  capsys: Any) -> None:
    api.route("GET", "/me/work", payload={"value": [
        work_item(id="a1", displayName="Essay Draft"),
        work_item(id="a2", displayName="Essay Final"),
    ]})

    with pytest.raises(SystemExit):
        run(education.resolve_assignment(auth, "essay"))
    err = capsys.readouterr().err
    assert "amb: a1" in err
    assert "amb: a2" in err
    assert "matches multiple assignments" in err

    with pytest.raises(SystemExit):
        run(education.resolve_assignment(auth, "nothing"))
    assert "assignment not found: nothing" in capsys.readouterr().err


def test_own_submission_expand_and_left_class(api: Any, run: Any, auth: dict[str, Any],
                                             capsys: Any) -> None:
    api.route("GET", "/classes/c9/assignments/a9/submissions", status=403,
              payload={"error": {"code": "Forbidden", "message": "left"}})
    api.route("GET", "/submissions", payload={"value": [submission_payload()]})

    submission = run(education.own_submission(auth, "c1", "a1"))
    assert submission["id"] == "s1"
    request = api.last("/submissions")
    assert request.url.path == "/api/v1.0/edu/classes/c1/assignments/a1/submissions"
    assert "$expand=resources" in str(request.url)
    assert "outcomes" in str(request.url)

    with pytest.raises(SystemExit):
        run(education.own_submission(auth, "c9", "a9"))
    assert "left class or no access: class c9 assignment a9 (403)" in capsys.readouterr().err


def test_assignment_detail_expand_path(api: Any, run: Any, auth: dict[str, Any]) -> None:
    api.route("GET", "/classes/c1/assignments/a1", payload=detail_payload())

    detail = run(education.assignment_detail(auth, "c1", "a1"))

    assert detail["displayName"] == "Final Essay"
    request = api.last("/classes/c1/assignments/a1")
    assert request.url.path == "/api/v1.0/edu/classes/c1/assignments/a1"
    query = str(request.url)
    assert "$expand=resources,categories,rubric" in query.replace("%2C", ",")


def test_outcome_lines_and_resource_rows() -> None:
    submission = {"outcomes": [
        {"points": 9, "feedback": {"content": "<p>Nice work</p>"}},
        {"publishedPoints": 7},
        {"points": None, "publishedFeedback": {"feedback": {"content": "<b>Bravo</b>"}}},
        "junk",
    ]}
    assert education.outcome_lines(submission) == ["Nice work", "points: 9", "points: 7", "Bravo"]
    assert education.outcome_lines({}) == []

    work = {"resources": [
        {"id": "r1", "status": "returned",
         "resource": {"displayName": "a.docx", "fileUrl": "https://example.test/a",
                      "@odata.type": "#kind"}},
        {"resource": {"id": "r2", "displayName": "b.txt"}},
        "junk",
    ]}
    assert education.resource_rows(work) == [
        {"id": "r1", "name": "a.docx", "fileUrl": "https://example.test/a",
         "type": "#kind", "status": "returned"},
        {"id": "r2", "name": "b.txt", "fileUrl": "", "type": "", "status": ""},
    ]
    assert education.resource_rows({"submittedResources": work["resources"]}, "submittedResources")


def test_edu_folder_ref(api: Any, auth: dict[str, Any], capsys: Any) -> None:
    assert education.edu_folder_ref("https://graph.microsoft.com/v1.0/drives/drive1/items/folder1") == (
        "drive1", "folder1")
    assert education.edu_folder_ref(
        "https://graph.microsoft.com/v1.0/drives/drive%201/items/folder%202") == (
        "drive 1", "folder 2")

    untrusted = [
        "http://graph.microsoft.com/v1.0/drives/d/items/f",
        "https://evil.example/v1.0/drives/d/items/f",
        "https://graph.microsoft.com/v1.0/drives/d/items/f?x=1",
        "https://graph.microsoft.com/v1.0/drives/d",
        "https://graph.microsoft.com/v1.0/drives/../items/f",
        "https://graph.microsoft.com/v1.0/drives/d/items/f#x",
    ]
    for url in untrusted:
        with pytest.raises(SystemExit):
            education.edu_folder_ref(url)
    assert "untrusted assignment folder link" in capsys.readouterr().err


def test_upload_into_folder_small(api: Any, run: Any, auth: dict[str, Any],
                                  tmp_path: Any) -> None:
    local = tmp_path / "notes.txt"
    local.write_bytes(b"hello")
    api.route("PUT", "/items/folder1:/notes.txt", payload={"id": "item1"})

    item = run(education.upload_into_folder(auth, "drive1", "folder1", "notes.txt",
                                            local, "fail"))

    assert item == {"id": "item1"}
    request = api.last("/items/folder1:/notes.txt")
    assert request.content == b"hello"
    assert request.headers["Content-Type"] == "application/octet-stream"
    assert "@microsoft.graph.conflictBehavior=fail" in str(request.url)


def test_upload_into_folder_large_session(api: Any, run: Any, auth: dict[str, Any],
                                          tmp_path: Any, capsys: Any) -> None:
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (education.SMALL_UPLOAD_LIMIT + 1))
    api.route("POST", "/items/folder1:/big.bin:/createUploadSession",
              payload={"uploadUrl": "https://contoso.sharepoint.com/session1"})
    api.route("PUT", "/session1", status=200, payload={"id": "big1"})

    item = run(education.upload_into_folder(auth, "drive1", "folder1", "big.bin", big, "rename"))
    assert item == {"id": "big1"}
    session = json.loads(api.last("/createUploadSession").content)
    assert session["item"] == {"name": "big.bin",
                               "@microsoft.graph.conflictBehavior": "rename"}
    chunk = api.last("/session1")
    total = education.SMALL_UPLOAD_LIMIT + 1
    assert chunk.headers["Content-Range"] == f"bytes 0-{total - 1}/{total}"

    api.route("POST", "/items/folder2:/big.bin:/createUploadSession", payload={})
    with pytest.raises(SystemExit):
        run(education.upload_into_folder(auth, "drive1", "folder2", "big.bin", big, "fail"))
    assert "upload session returned no url" in capsys.readouterr().err

    api.route("POST", "/items/folder3:/big.bin:/createUploadSession",
              payload={"uploadUrl": "https://contoso.sharepoint.com/session3"})
    api.route("PUT", "/session3", status=400, payload={"error": {"message": "bad"}})
    with pytest.raises(SystemExit):
        run(education.upload_into_folder(auth, "drive1", "folder3", "big.bin", big, "fail"))
    assert "upload failed: 400" in capsys.readouterr().err
    assert any(request.method == "DELETE" for request in api.calls("/session3"))


def test_cmd_classes_text_and_json(api: Any, run: Any, auth: dict[str, Any],
                                   ns: Any, capsys: Any) -> None:
    api.route("GET", "/me/classes", payload={"value": [
        {"id": "c1", "name": "Biology", "role": "student", "status": "active", "isTeams": True},
    ]})

    run(education.cmd_classes(auth, ns(json=False)))
    out = capsys.readouterr().out
    assert "c1" in out
    assert "Biology" in out
    assert "student" in out

    run(education.cmd_classes(auth, ns(json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert rows[0] == {"id": "c1", "name": "Biology", "role": "student",
                       "status": "active", "isTeams": True}


def test_cmd_assignments_left_class(api: Any, run: Any, auth: dict[str, Any],
                                    ns: Any, capsys: Any) -> None:
    api.route("GET", "/me/work", payload={"value": [
        work_item(id="a1", displayName="Essay", isCompleted=True),
        work_item(id="a2", displayName="Old work", classId="c9"),
    ]})
    api.route("GET", "/me/classes", payload={"value": [{"id": "c1", "name": "Biology"}]})

    run(education.cmd_assignments(auth, ns(limit=2, classes=True, json=False)))
    out = capsys.readouterr().out
    assert "[Biology]" in out
    assert "[left class]" in out
    assert "*" in out
    request = api.last("/me/work")
    assert "%24top=2" in str(request.url)
    assert "orderby=dueDateTime+desc" in str(request.url)

    run(education.cmd_assignments(auth, ns(limit=2, classes=True, json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["_class"] == "Biology"
    assert rows[1]["_class"] == "left class"


def test_cmd_assignment_and_submission(api: Any, run: Any, auth: dict[str, Any],
                                       ns: Any, capsys: Any) -> None:
    install_assignment_api(api)

    run(education.cmd_assignment(auth, ns(selector="a1", json=True)))
    detail = json.loads(capsys.readouterr().out)
    assert detail["class"] == "Biology"
    assert detail["instructions"] == "Write the essay"
    assert detail["resources"][0]["name"] == "prompt.txt"
    assert detail["submission"]["submittedResources"][0]["name"] == "final.docx"
    assert detail["rubric"]["displayName"] == "Essay Rubric"

    run(education.cmd_assignment(auth, ns(selector="a1", json=False)))
    out = capsys.readouterr().out
    assert "class:      Biology" in out
    assert "turned in:" in out
    assert "final.docx" in out
    assert "feedback:" in out
    assert "points: 9" in out
    assert "web:" in out

    run(education.cmd_submission(auth, ns(selector="a1", json=True)))
    submission = json.loads(capsys.readouterr().out)
    assert submission["assignmentId"] == "a1"
    assert submission["resources"][0]["name"] == "draft.docx"
    assert submission["outcomes"][0]["points"] == 9

    run(education.cmd_submission(auth, ns(selector="a1", json=False)))
    out = capsys.readouterr().out
    assert "working:" in out
    assert "turned in:" in out
    assert "draft.docx" in out
    assert "feedback:   Nice work" in out


def test_cmd_turn_in_undo_and_missing_submission(api: Any, run: Any, auth: dict[str, Any],
                                                ns: Any, capsys: Any) -> None:
    api.route("GET", "/classes/c9/assignments/a9/submissions",
              payload={"value": [submission_payload(id="")]})
    install_assignment_api(api, work=[
        work_item(),
        work_item(id="a9", classId="c9", displayName="Empty Submission"),
    ])
    api.route("POST", "/submissions/s1/submit", status=202, payload={"status": "submitted"})
    api.route("POST", "/submissions/s1/unsubmit", status=204)

    run(education.cmd_turn_in(auth, ns(selector="a1", json=True)))
    turned = json.loads(capsys.readouterr().out)
    assert turned == {"status": 202, "assignmentId": "a1", "submissionId": "s1",
                      "state": "submitted"}
    assert api.last("/submissions/s1/submit").method == "POST"

    run(education.cmd_undo_turn_in(auth, ns(selector="a1", json=False)))
    out = capsys.readouterr().out
    assert "undid turn-in for Final Essay" in out
    assert api.last("/submissions/s1/unsubmit").method == "POST"

    with pytest.raises(SystemExit):
        run(education.cmd_turn_in(auth, ns(selector="a9", json=False)))
    assert "no submission for this assignment" in capsys.readouterr().err


def test_cmd_attach_work(api: Any, run: Any, auth: dict[str, Any], ns: Any,
                         tmp_path: Any, capsys: Any) -> None:
    install_assignment_api(api)
    local = tmp_path / "work.txt"
    local.write_bytes(b"draft")
    api.route("PUT", "/items/folder1:/work.txt", payload={"id": "item42"})
    api.route("POST", "/submissions/s1/resources", status=201, payload={"id": "res9"})

    run(education.cmd_attach_work(auth, ns(selector="a1", file=str(local), name=None,
                                           conflict="rename", json=True)))
    result = json.loads(capsys.readouterr().out)
    assert result["resourceId"] == "res9"
    assert result["name"] == "work.txt"
    assert result["bytes"] == 5
    assert "@microsoft.graph.conflictBehavior=rename" in str(api.last("/items/folder1:/work.txt").url)

    posted = json.loads(api.last("/submissions/s1/resources").content)
    assert posted["resource"]["displayName"] == "work.txt"
    assert posted["resource"]["fileUrl"] == (
        "https://graph.microsoft.com/v1.0/drives/drive1/items/item42")

    api.route("PUT", "/items/folder1:/renamed.txt", payload={"id": "item43"})
    run(education.cmd_attach_work(auth, ns(selector="a1", file=str(local), name="renamed.txt",
                                           conflict="fail", json=False)))
    assert "attached renamed.txt to Final Essay" in capsys.readouterr().out


def test_cmd_remove_work(api: Any, run: Any, auth: dict[str, Any], ns: Any,
                         capsys: Any) -> None:
    api.route("GET", "/classes/c2/assignments/a2/submissions", payload={"value": [
        submission_payload(id="s2", resources=[
            {"id": "wr1", "resource": {"displayName": "Draft One"}},
            {"id": "wr2", "resource": {"displayName": "Draft Two"}},
        ]),
    ]})
    install_assignment_api(api, work=[
        work_item(),
        work_item(id="a2", classId="c2", displayName="Second Work"),
    ])
    api.route("DELETE", "/submissions/s1/resources/wr1", status=204)

    run(education.cmd_remove_work(auth, ns(selector="a1", resource="draft", json=False)))
    assert "removed draft.docx from Final Essay" in capsys.readouterr().out
    assert api.last("/resources/wr1").method == "DELETE"

    with pytest.raises(SystemExit):
        run(education.cmd_remove_work(auth, ns(selector="a2", resource="draft", json=False)))
    err = capsys.readouterr().err
    assert "amb: wr1" in err
    assert "amb: wr2" in err
    assert "matches multiple submission resources" in err

    with pytest.raises(SystemExit):
        run(education.cmd_remove_work(auth, ns(selector="a2", resource="absent", json=False)))
    assert "submission resource not found: absent" in capsys.readouterr().err


def test_join_and_ams_links(capsys: Any) -> None:
    good_join = [
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0?context=x",
        "https://teams.cloud.microsoft/meet/12345",
    ]
    for url in good_join:
        assert meetings.join_link(url) == url
    bad_join = [
        "http://teams.microsoft.com/l/meetup-join/x",
        "https://evil.example/l/meetup-join/x",
        "https://teams.microsoft.com/other/x",
        "https://teams.microsoft.com:8443/l/meetup-join/x",
        "https://user@teams.microsoft.com/l/meetup-join/x",
        "https://teams.microsoft.com/l/meetup-join/..",
        "https://teams.microsoft.com/l/meetup-join/x%00y",
    ]
    for url in bad_join:
        with pytest.raises(SystemExit):
            meetings.join_link(url)
    assert "untrusted meeting join url" in capsys.readouterr().err

    good_media = f"{AMS}/v1/objects/abc"
    assert meetings.ams_link(good_media) == good_media
    for url in ("http://media.asyncgw.teams.microsoft.com/v1/objects/abc",
                "https://media.example/v1/objects/abc",
                f"{AMS}/other/abc",
                f"{AMS}/v1/objects/.."):
        with pytest.raises(SystemExit):
            meetings.ams_link(url)
    assert "untrusted Teams media url" in capsys.readouterr().err


def test_meeting_conversations_and_online_join(api: Any, run: Any,
                                               auth: dict[str, Any]) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        conversation("19:meeting_abc@thread.v2", "Weekly Sync"),
        conversation("19:chat_abc@thread.v2", "Coffee"),
        conversation("19:meeting_def@thread.v2", "Standup"),
    ]})

    rows = run(meetings.meeting_conversations(auth))
    assert [row["id"] for row in rows] == ["19:meeting_abc@thread.v2", "19:meeting_def@thread.v2"]

    assert meetings.online_join({"onlineMeeting": {"joinUrl": "https://join/1"}}) == (
        "https://join/1")
    assert meetings.online_join({"onlineMeetingUrl": "https://join/2"}) == "https://join/2"
    assert meetings.online_join({"onlineMeeting": {"joinUrl": 5},
                                 "onlineMeetingUrl": "https://join/3"}) == "https://join/3"
    assert meetings.online_join({}) == ""


def test_meeting_row_and_row_stamp() -> None:
    raw = event(isCancelled=True)
    row = meetings.meeting_row(raw)

    assert row["id"] == "evt-1"
    assert row["subject"] == "Weekly Sync"
    assert row["start"] == "2026-12-10T09:00:00"
    assert row["end"] == "2026-12-10T10:00:00"
    assert row["timeZone"] == "UTC"
    assert row["organizer"] == {"Name": "Ann", "Address": "ann@example.edu"}
    assert row["attendeeCount"] == 2
    assert row["response"] == "accepted"
    assert row["joinUrl"] == "https://teams.microsoft.com/l/meetup-join/abc"
    assert row["eventType"] == "singleInstance"
    assert row["cancelled"] is True
    assert row["source"] == "calendar"

    assert meetings.row_stamp(row) == f"{local_display('2026-12-10T09:00:00')} {local_zone()}"
    assert meetings.row_stamp(row, "end") == f"{local_display('2026-12-10T10:00:00')} {local_zone()}"


def test_meetings_merges_calendar_and_chat(api: Any, run: Any, auth: dict[str, Any]) -> None:
    api.route("GET", "/calendarView", payload={"value": [event()]})
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        conversation("19:meeting_abc@thread.v2", "Weekly Sync"),
        conversation("19:meeting_def@thread.v2", "Standup",
                     lastMessage={"originalarrivaltime": "2026-12-10T08:00:00Z"}),
    ]})

    rows = run(meetings.meetings(auth, 0, 7))

    assert len(rows) == 2
    assert rows[0]["source"] == "chat"
    assert rows[0]["subject"] == "Standup"
    assert rows[0]["eventType"] == "meetingChat"
    assert rows[0]["threadId"] == "19:meeting_def@thread.v2"
    assert rows[1]["source"] == "calendar"
    assert rows[1]["threadId"] == "19:meeting_abc@thread.v2"
    assert [row["subject"] for row in rows] == ["Standup", "Weekly Sync"]

    assert len(run(meetings.meetings(auth, 0, 7, 1))) == 1


def test_meeting_distance_and_thread_resolution(api: Any, run: Any,
                                                auth: dict[str, Any]) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    assert meetings.meeting_distance({"start": "2026-12-10T11:00:00+00:00"}, now) == 3600
    assert meetings.meeting_distance({"start": "2026-12-10T11:00:00"}, now) == 3600
    assert meetings.meeting_distance({"start": ""}, now) == float("inf")
    assert meetings.meeting_distance({"start": "not a date"}, now) == float("inf")

    thread = "19:meeting_abc@thread.v2"
    api.route("GET", "/calendarView", payload={"value": [
        event(id="old", start={"dateTime": "2000-01-01T09:00:00", "timeZone": "UTC"}),
        event(id="new", start={"dateTime": "2100-01-01T09:00:00", "timeZone": "UTC"}),
    ]})
    api.route("GET", "/users/ME/conversations",
              payload={"conversations": [conversation(thread, "Weekly Sync")]})

    row = run(meetings.resolve_meeting(auth, thread))

    assert row["id"] == "old"
    assert row["threadId"] == thread
    assert row["source"] == "calendar"


def test_resolve_meeting_event_id_and_ambiguity(api: Any, run: Any, auth: dict[str, Any],
                                                capsys: Any) -> None:
    message_id = "A" * 44
    api.route("GET", f"/me/events/{message_id}", payload=event(id=message_id))
    api.route("GET", "/users/ME/conversations",
              payload={"conversations": [conversation("19:meeting_abc@thread.v2", "Weekly Sync")]})

    row = run(meetings.resolve_meeting(auth, message_id))
    assert row["id"] == message_id
    assert row["threadId"] == "19:meeting_abc@thread.v2"
    assert api.last(f"/me/events/{message_id}").method == "GET"

    api.route("GET", "/calendarView", payload={"value": [
        event(id="e1", subject="Sync A"),
        event(id="e2", subject="Sync B"),
    ]})
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})

    with pytest.raises(SystemExit):
        run(meetings.resolve_meeting(auth, "sync"))
    err = capsys.readouterr().err
    assert "amb: e1" in err
    assert "amb: e2" in err
    assert "matches multiple meetings" in err

    with pytest.raises(SystemExit):
        run(meetings.resolve_meeting(auth, "absent"))
    assert "meeting not found: absent" in capsys.readouterr().err


def test_meeting_detail_counts_recordings(api: Any, run: Any, auth: dict[str, Any]) -> None:
    api.route("GET", "/me/events/evt-1", payload=event())
    api.route("GET", "/messages", payload={"messages": [
        recording_content("Weekly Sync", drive_id="d1", item_id="i1"),
    ]})

    row = run(meetings.meeting_detail(auth, {"id": "evt-1",
                                             "threadId": "19:meeting_abc@thread.v2"}))

    assert row["recordingCount"] == 1
    assert row["hasTranscript"] is False
    assert row["event"]["id"] == "evt-1"
    assert row["threadId"] == "19:meeting_abc@thread.v2"
    assert api.last("/me/events/evt-1").headers["Prefer"] == 'outlook.timezone="UTC"'

    chat_row = run(meetings.meeting_detail(auth, {"id": "19:meeting_abc@thread.v2",
                                                  "threadId": ""}))
    assert chat_row["recordingCount"] == 0
    assert chat_row["hasTranscript"] is False


def test_xml_items_and_xml_value() -> None:
    content = ('&lt;item type="amsTranscript" uri="https://x/a?b=1&amp;c=2"/&gt;'
               "<item type='amsVideo' uri='https://x/v'/><Title>Weekly &amp; Sync</Title>")

    items = meetings.xml_items(content)
    assert items == [{"type": "amsTranscript", "uri": "https://x/a?b=1&c=2"},
                     {"type": "amsVideo", "uri": "https://x/v"}]
    assert meetings.xml_value(content, "Title") == "Weekly & Sync"
    assert meetings.xml_value("<p>plain</p>", "Title") == ""
    assert meetings.xml_value(content, "Missing") == ""


def test_recording_rows_public_and_resolve(api: Any, run: Any, auth: dict[str, Any]) -> None:
    api.route("GET", "/messages", payload={"messages": [
        recording_content("Weekly Sync", drive_id="d1", item_id="i1",
                          transcript=f"{AMS}/v1/objects/t1"),
        recording_content("Room Video", message_id="m2", time="2026-12-10T09:30:00Z",
                          video=f"{AMS}/v1/objects/v1"),
        {"id": "m3", "messagetype": "RichText/Html", "content": "<p>chat</p>"},
    ]})

    rows = run(meetings.recording_rows(auth, "19:meeting_abc@thread.v2"))

    assert len(rows) == 2
    first = rows[0]
    assert first["title"] == "Weekly Sync"
    assert first["status"] == "Success"
    assert first["types"] == ["amsTranscript", "onedriveForBusinessVideo"]
    assert first["hasTranscript"] is True
    assert first["downloadable"] is True
    assert first["webUrl"] == "https://contoso.example/i1"
    assert first["_driveId"] == "d1"
    assert first["_driveItemId"] == "i1"
    assert first["_transcriptUrl"] == f"{AMS}/v1/objects/t1"
    assert rows[1]["hasTranscript"] is False
    assert rows[1]["downloadable"] is True
    assert rows[1]["_videoUrl"] == f"{AMS}/v1/objects/v1"

    public = meetings.public_recording(first)
    assert "_driveId" not in public
    assert "_transcriptUrl" not in public
    assert public["title"] == "Weekly Sync"

    assert meetings.resolve_recording(rows, "m2")["title"] == "Room Video"
    assert meetings.resolve_recording(rows, "weekly")["id"] == "m1"
    with pytest.raises(SystemExit):
        meetings.resolve_recording(rows, "absent")
    with pytest.raises(SystemExit):
        meetings.resolve_recording(rows, "recording")


def test_parse_vtt_and_transcript_json(capsys: Any) -> None:
    raw = ("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Alice>Hello &amp; welcome</v>\n\n"
           "00:00:04.000 --> 00:00:06.000\n<b>Bob</b> plain text\n")
    assert meetings.parse_vtt(raw) == [
        {"start": "00:00:01.000", "end": "00:00:03.000", "speaker": "Alice",
         "text": "Hello & welcome"},
        {"start": "00:00:04.000", "end": "00:00:06.000", "speaker": "",
         "text": "Bob plain text"},
    ]
    assert meetings.parse_vtt("WEBVTT\n\nno timing here") == []

    value = json.dumps({"entries": [
        {"startOffset": "10000000", "endOffset": "20000000", "speakerDisplayName": "Ann",
         "text": " hi "},
        {"startOffset": "30000000", "endOffset": "40000000", "text": "   "},
        "junk",
    ]})
    assert meetings.transcript_json_entries(value) == [
        {"start": "1000", "end": "2000", "speaker": "Ann", "text": "hi"},
    ]
    assert meetings.transcript_json_entries("") == []
    assert meetings.transcript_json_entries('{"entries": []}') == []

    with pytest.raises(SystemExit):
        meetings.transcript_json_entries("{broken")
    assert "invalid JSON" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        meetings.transcript_json_entries('{"other": []}')
    assert "unexpected entry shape" in capsys.readouterr().err


def test_substrate_transcript(api: Any, run: Any, auth: dict[str, Any]) -> None:
    transcript = json.dumps({"entries": [
        {"startOffset": "10000000", "endOffset": "20000000", "speakerDisplayName": "Ann",
         "text": "hello"},
    ]})
    api.route("GET", "/WorkingSetFiles", payload={"value": [{
        "Visualization": {"Title": "Weekly Sync"},
        "ItemProperties": {"Default": {
            "TranscriptJson": transcript,
            "RecordingStartDateTime": "2026-12-10T09:00:00Z",
            "RecordingEndDateTime": "2026-12-10T10:00:00Z",
        }},
    }]})

    result = run(meetings.substrate_transcript(auth, "19:meeting_abc@thread.v2",
                                               "2026-12-10T09:00:00Z"))

    assert result is not None
    assert result["source"] == "substrate"
    assert result["title"] == "Weekly Sync"
    assert result["entries"][0]["text"] == "hello"
    request = api.last("/WorkingSetFiles")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(str(request.url)).query)
    assert query["$orderby"] == ["FileCreatedTime desc"]
    assert "TranscriptJson" in query["$select"][0]
    assert query["$filter"][0].startswith(
        "ItemProperties/Default/MeetingThreadId eq '19:meeting_abc@thread.v2'")
    assert "FileCreatedTime gt" in query["$filter"][0]

    run(meetings.substrate_transcript(auth, "thread", "not-a-date"))
    query = urllib.parse.parse_qs(
        urllib.parse.urlsplit(str(api.last("/WorkingSetFiles").url)).query)
    assert query["$filter"] == ["ItemProperties/Default/MeetingThreadId eq 'thread'"]
    assert request.headers["Authorization"].startswith("Bearer ")


def test_chat_transcript_and_transcript_result(api: Any, run: Any, auth: dict[str, Any],
                                               ns: Any, capsys: Any) -> None:
    auth["tokens"]["skype"] = {"token": "skype-token", "exp": 2**31, "scope": "skypetoken"}
    thread = "19:meeting_abc@thread.v2"
    vtt = ("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Alice>Hello</v>\n\n"
           "00:00:04.000 --> 00:00:06.000\n<v Bob>Bye</v>\n")
    api.route("GET", "/calendarView", payload={"value": [event()]})
    api.route("GET", "/messages", payload={"messages": [
        recording_content("Old Sync", transcript=f"{AMS}/v1/objects/old",
                          time="2026-12-09T09:00:00Z"),
        recording_content("Weekly Sync", transcript=f"{AMS}/v1/objects/denied"),
        recording_content("Weekly Sync", message_id="m2", transcript=f"{AMS}/v1/objects/good"),
    ]})
    api.route("GET", "/users/ME/conversations",
              payload={"conversations": [conversation(thread, "Weekly Sync")]})
    api.route("GET", "/WorkingSetFiles", status=403, payload={"error": {"code": "Forbidden"}})
    api.route("GET", "/v1/objects/denied", status=403, payload={"error": {"code": "Forbidden"}})
    api.route("GET", "/v1/objects/good", text=vtt)

    result = run(meetings.transcript_result(auth, {"threadId": thread,
                                                   "start": "2026-12-10T09:00:00"}))

    assert result["source"] == "meeting-chat"
    assert result["threadId"] == thread
    assert result["entryCount"] == 2
    assert result["speakers"] == ["Alice", "Bob"]
    assert result["title"] == "Weekly Sync"

    run(meetings.cmd_transcript(auth, ns(selector="evt-1", json=True)))
    printed = json.loads(capsys.readouterr().out)
    assert printed["entryCount"] == 2
    assert printed["source"] == "meeting-chat"

    run(meetings.cmd_transcript(auth, ns(selector="evt-1", json=False)))
    out = capsys.readouterr().out
    assert "[00:00:01.000] Alice: Hello" in out
    assert "[00:00:04.000] Bob: Bye" in out

    with pytest.raises(SystemExit):
        run(meetings.transcript_result(auth, {"threadId": ""}))
    assert "meeting has no available chat thread" in capsys.readouterr().err


def test_cmd_meetings_and_meeting(api: Any, run: Any, auth: dict[str, Any],
                                  ns: Any, capsys: Any) -> None:
    api.route("GET", "/calendarView", payload={"value": [event()]})
    api.route("GET", "/messages", payload={"messages": []})
    api.route("GET", "/users/ME/conversations",
              payload={"conversations": [conversation("19:meeting_abc@thread.v2", "Weekly Sync")]})
    api.route("GET", "/me/events/evt-1", payload=event())

    run(meetings.cmd_meetings(auth, ns(days=7, past=0, limit=50, json=False)))
    out = capsys.readouterr().out
    assert "join" in out
    assert "Weekly Sync" in out
    assert "evt-1" in out

    run(meetings.cmd_meetings(auth, ns(days=7, past=0, limit=50, json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["threadId"] == "19:meeting_abc@thread.v2"

    run(meetings.cmd_meeting(auth, ns(selector="evt-1", json=False)))
    out = capsys.readouterr().out
    assert "subject:     Weekly Sync" in out
    assert "event id:    evt-1" in out
    assert "thread id:   19:meeting_abc@thread.v2" in out
    assert "recordings:  0" in out
    assert "transcript:  no" in out
    assert "join:        https://teams.microsoft.com/l/meetup-join/abc" in out

    run(meetings.cmd_meeting(auth, ns(selector="evt-1", json=True)))
    row = json.loads(capsys.readouterr().out)
    assert row["recordingCount"] == 0
    assert row["event"]["subject"] == "Weekly Sync"


def test_cmd_meeting_chat(api: Any, run: Any, auth: dict[str, Any],
                          ns: Any, capsys: Any) -> None:
    thread = "19:meeting_abc@thread.v2"
    api.route("GET", "/calendarView", payload={"value": []})
    api.route("GET", "/messages", payload={"messages": [
        {"id": "m1", "originalarrivaltime": "2026-12-10T09:10:00Z",
         "content": "<p>hi there</p>",
         "from": {"user": {"displayName": "Ann"}}},
        {"id": "m2", "originalarrivaltime": "2026-12-10T09:11:00Z",
         "content": "<p></p>", "from": {"user": {"displayName": "Bob"}}},
    ]})
    api.route("GET", "/users/ME/conversations",
              payload={"conversations": [conversation(thread, "Weekly Sync")]})

    run(meetings.cmd_meeting_chat(auth, ns(selector=thread, limit=50, json=False)))
    out = capsys.readouterr().out
    assert "[2026-12-10 09:10] Ann: hi there" in out
    assert "Bob" not in out

    run(meetings.cmd_meeting_chat(auth, ns(selector=thread, limit=50, json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in rows] == ["m1", "m2"]


def test_cmd_recordings_and_download(api: Any, run: Any, auth: dict[str, Any],
                                     ns: Any, tmp_path: Any, capsys: Any) -> None:
    auth["tokens"]["skype"] = {"token": "skype-token", "exp": 2**31, "scope": "skypetoken"}
    thread = "19:meeting_abc@thread.v2"
    api.route("GET", "/calendarView", payload={"value": []})
    api.route("GET", "/messages", payload={"messages": [
        recording_content("Weekly Sync.mp4", drive_id="d1", item_id="i1"),
        recording_content("Room Video", message_id="m2", video=f"{AMS}/v1/objects/v1"),
    ]})
    api.route("GET", "/users/ME/conversations",
              payload={"conversations": [conversation(thread, "Weekly Sync")]})

    run(meetings.cmd_recordings(auth, ns(selector=thread, json=False)))
    out = capsys.readouterr().out
    assert "download" in out
    assert "Weekly Sync.mp4" in out
    assert "Room Video" in out

    run(meetings.cmd_recordings(auth, ns(selector=thread, json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 2
    assert all(not any(key.startswith("_") for key in row) for row in rows)

    api.route("GET", "/drives/d1/items/i1/content", text="REC")
    api.route("GET", "/drives/d1/items/i1", payload={"id": "i1", "name": "Weekly Sync.mp4",
                                                     "size": 3})
    graph_out = tmp_path / "graph.mp4"
    run(meetings.cmd_recording_download(
        auth, ns(meeting=thread, recording="Weekly Sync", out=str(graph_out), json=True)))
    result = json.loads(capsys.readouterr().out)
    assert result["bytes"] == 3
    assert result["recordingId"] == "m1"
    assert graph_out.read_bytes() == b"REC"

    api.route("GET", "/v1/objects/v1", text="VID")
    ams_out = tmp_path / "ams.mp4"
    run(meetings.cmd_recording_download(
        auth, ns(meeting=thread, recording="Room Video", out=str(ams_out), json=False)))
    assert f"{ams_out} (3 bytes)" in capsys.readouterr().out
    assert ams_out.read_bytes() == b"VID"


def test_cmd_calls_and_call(api: Any, run: Any, auth: dict[str, Any],
                            ns: Any, capsys: Any) -> None:
    def call_message(message_id: str, participant: str, start: str, end: str) -> dict[str, Any]:
        content = (f"<callEvent><callEventType>callEnded</callEventType>"
                   f"<callId>call1</callId><startTime>{start}</startTime>"
                   f"<endTime>{end}</endTime><meetingType>groupCall</meetingType>"
                   f"<subject>Standup</subject><iCalUid>ical-1</iCalUid>"
                   f"<part><displayName>{participant}</displayName></part></callEvent>")
        return {"id": message_id, "messagetype": "Event/Call", "content": content}

    api.route("GET", "/conversations/convA/messages", payload={"messages": [
        call_message("mA1", "Ann", "2026-12-10T09:00:00", "2026-12-10T09:20:00"),
        {"id": "plain", "messagetype": "RichText/Html", "content": "<p>hi</p>"},
    ]})
    api.route("GET", "/conversations/convB/messages", payload={"messages": [
        call_message("mB1", "Bob", "2026-12-10T08:55:00", "2026-12-10T09:30:00"),
    ]})
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        conversation("convA", "Team chat"),
        conversation("convB", "Other chat"),
        conversation("48:notifications", "Activity"),
    ]})

    run(meetings.cmd_calls(auth, ns(limit=50, json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "call1"
    assert row["subject"] == "Standup"
    assert row["start"] == "2026-12-10T08:55:00"
    assert row["end"] == "2026-12-10T09:30:00"
    assert row["duration"] == 2100
    assert row["participants"] == ["Ann", "Bob"]
    assert row["participantCount"] == 2
    assert row["ended"] is True
    assert row["meetingType"] == "groupCall"
    assert row["iCalUId"] == "ical-1"
    assert not api.calls("/48%3Anotifications")

    run(meetings.cmd_calls(auth, ns(limit=50, json=False)))
    out = capsys.readouterr().out
    assert " 35m" in out
    assert "Standup" in out

    run(meetings.cmd_call(auth, ns(selector="standup", json=False)))
    out = capsys.readouterr().out
    assert "subject:      Standup" in out
    assert "duration:     2100 seconds" in out
    assert "participants: 2" in out
    assert "  Ann" in out
    assert "  Bob" in out

    with pytest.raises(SystemExit):
        run(meetings.cmd_call(auth, ns(selector="absent", json=False)))
    assert "call not found: absent" in capsys.readouterr().err
