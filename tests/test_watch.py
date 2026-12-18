import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from teams_cli import digest, grades, watch

TEAM = "team-1"
CHANNEL = "19:ch1@thread.tacv2"
NOW = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
STUDENT = "20231234"

CONFIG = f"""
student_id = "{STUDENT}"
subjects = ["linear"]
[telegram]
chat_id = "42"
[llm]
model = ""
[mail]
exclude_senders = ["noreply@email.teams.microsoft.com"]
"""


def make_pdf(lines: list[str]) -> bytes:
    body = " ".join(f"({line}) Tj T*" for line in lines)
    content = f"BT /F1 10 Tf 50 750 Td 14 TL {body} ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>"),
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return out


GRADES_PDF = make_pdf([
    "Midterm results",
    "ID Name Q1 Q2 Total",
    "20230001 Petrov 5 6 11",
    f"{STUDENT} Me 7 8 15",
    "20239999 Sidorova 9 9 18",
])


def ms(stamp: datetime) -> int:
    return int(stamp.timestamp() * 1000)


def message(offset_min: int, text: str, **values: Any) -> dict[str, Any]:
    mid = ms(NOW - timedelta(hours=2)) + offset_min * 60_000
    row: dict[str, Any] = {"id": str(mid), "messagetype": "RichText/Html",
                           "content": f"<p>{text}</p>", "imdisplayname": "Prof X",
                           "properties": {}}
    row.update(values)
    return row


def assignment(aid: str, name: str, due: str, **values: Any) -> dict[str, Any]:
    row = {"id": aid, "classId": TEAM, "displayName": name, "dueDateTime": due,
           "status": "assigned", "instructions": {"content": "<p>Solve 1-10</p>"},
           "grading": {"maxPoints": 10}, "resources": [],
           "webUrl": f"https://teams.example/{aid}"}
    row.update(values)
    return row


def event(eid: str, subject: str, start: str, join: str = "", created: str = "") -> dict[str, Any]:
    return {"id": eid, "subject": subject,
            "start": {"dateTime": start, "timeZone": "UTC"},
            "end": {"dateTime": start, "timeZone": "UTC"},
            "location": {"displayName": "Room 1"}, "isCancelled": False,
            "onlineMeeting": {"joinUrl": join} if join else None,
            "createdDateTime": created or "2026-01-01T00:00:00Z"}


def mail(mid: str, subject: str, address: str, received: str) -> dict[str, Any]:
    return {"id": mid, "subject": subject, "receivedDateTime": received,
            "from": {"emailAddress": {"name": address.split("@")[0], "address": address}},
            "body": {"contentType": "text", "content": f"Body of {subject}"},
            "isRead": False, "hasAttachments": False}


def install(api: Any, phase: int) -> None:
    api.routes.clear()
    api.route("GET", "/me/joinedTeams", payload={"value": [
        {"id": TEAM, "displayName": "Linear Algebra"}, {"id": "t2", "displayName": "Biology"}]})
    api.route("GET", "/me/classes", payload={"value": [{"id": TEAM, "name": "Linear Algebra"}]})
    api.route("GET", f"/teams/{TEAM}/channels", payload={"value": [
        {"id": CHANNEL, "displayName": "General"}]})
    root = message(0, "Welcome", properties={"subject": "Intro"})
    if phase == 1:
        msgs = [message(10, "Old text"), message(20, "Will vanish"), root]
        work_sub = {"id": "s1", "status": "working"}
        assignments = [assignment("a1", "HW1", "2026-12-20T23:59:00Z")]
        events = [event("e1", "Lecture", "2026-12-19T09:00:00.0000000",
                        "https://teams.microsoft.com/l/meetup-join/19%3ach1%40thread.tacv2/1")]
        mails = [mail("m1", "Hello", "dean@uni.edu", "2026-12-17T10:00:00Z")]
    else:
        files = json.dumps([{"fileName": "grades.pdf",
                             "objectUrl": "https://contoso.sharepoint.com/sites/la/grades.pdf"}])
        msgs = [
            message(40, "Reply here", conversationLink=f"x/{CHANNEL};messageid={root['id']}"),
            message(30, "Midterm grades attached", properties={"files": files}),
            message(10, "New text", properties={"edittime": "1"}),
            message(5, "", messagetype="ThreadActivity/AddMember"),
            root,
        ]
        work_sub = {"id": "s1", "status": "returned", "returnedDateTime": "2026-12-18T08:00:00Z"}
        assignments = [assignment("a1", "HW1", "2026-12-22T23:59:00Z"),
                       assignment("a2", "HW2", "2026-12-29T23:59:00Z")]
        events = [
            event("e1", "Lecture", "2026-12-19T11:00:00.0000000",
                  "https://teams.microsoft.com/l/meetup-join/19%3ach1%40thread.tacv2/1"),
            event("e2", "Linear Algebra consultation", "2026-12-21T09:00:00.0000000",
                  created="2026-12-18T07:00:00Z"),
            event("e3", "Old unrelated", "2026-12-22T09:00:00.0000000"),
        ]
        mails = [mail("m2", "Exam room", "dean@uni.edu", "2026-12-18T09:00:00Z"),
                 mail("m3", "Teams ping", "noreply@email.teams.microsoft.com",
                      "2026-12-18T09:00:00Z"),
                 mail("m1", "Hello", "dean@uni.edu", "2026-12-17T10:00:00Z")]
    api.route("GET", "/mailFolders/inbox/messages", payload={"value": mails})
    api.route("GET", "/conversations/", payload={"messages": msgs, "_metadata": {}})
    api.route("GET", "/me/work", payload={"value": [{"id": "a1", "classId": TEAM,
                                                     "submissions": [work_sub]}]})
    api.route("GET", f"/classes/{TEAM}/assignments/a1/submissions", payload={"value": [{
        "id": "s1", "status": "returned",
        "outcomes": [{"publishedPoints": {"points": 9}},
                     {"publishedFeedback": {"text": {"content": "<p>Good job</p>"}}}]}]})
    api.route("GET", f"/classes/{TEAM}/assignments", payload={"value": assignments})
    api.route("GET", "/me/calendarView", payload={"value": events})
    api.route("GET", "/shares/u!", text=GRADES_PDF.decode())


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    path = tmp_path / "watch.toml"
    path.write_text(CONFIG)
    monkeypatch.setenv(watch.CONFIG_ENV, str(path))
    monkeypatch.setenv(watch.TOKEN_ENV, "TOKEN")
    return watch.load_config()


def test_collect_baseline_then_diff(api, run, auth, cfg) -> None:
    install(api, 1)
    state, changes, errors = run(watch.collect(auth, cfg, None, NOW))
    assert errors == []
    assert changes == []
    assert watch.state_counts(state)["posts"] == 3

    install(api, 2)
    state2, changes, errors = run(watch.collect(auth, cfg, state, LATER))
    assert errors == []
    kinds = sorted(c["kind"] for c in changes)
    assert kinds == sorted([
        "reply_new", "post_new", "post_edited", "post_deleted",
        "assignment_changed", "assignment_new", "grade",
        "meeting_changed", "meeting_new", "mail_new",
    ])
    by_kind = {c["kind"]: c for c in changes}
    assert by_kind["post_edited"]["old"] == "Old text"
    assert by_kind["post_edited"]["text"] == "New text"
    assert by_kind["post_deleted"]["old"] == "Will vanish"
    assert by_kind["reply_new"]["replyTo"] == "Intro"
    assert by_kind["grade"]["points"] == 9
    assert by_kind["grade"]["feedback"] == "Good job"
    assert "due" in by_kind["assignment_changed"]["fields"]
    assert by_kind["meeting_new"]["name"] == "Linear Algebra consultation"
    assert by_kind["mail_new"]["name"] == "Exam room"
    pdf = by_kind["post_new"]["files"][0]["pdf"]
    assert pdf["status"] == "found"
    flat = json.dumps(pdf)
    assert STUDENT in flat and "Petrov" not in flat and "Sidorova" not in flat
    assert "url" not in by_kind["post_new"]["files"][0]

    _, again, _ = run(watch.collect(auth, cfg, state2, LATER + timedelta(hours=1)))
    assert again == []


def test_failed_channel_keeps_previous_state(api, run, auth, cfg) -> None:
    install(api, 1)
    state, _, _ = run(watch.collect(auth, cfg, None, NOW))
    install(api, 2)
    api.routes.insert(0, ("GET", "/conversations/", 500, {"error": {"code": "boom"}}, None, {}))
    state2, changes, errors = run(watch.collect(auth, cfg, state, LATER))
    assert any("General" in e for e in errors)
    assert not any(c["kind"].startswith(("post", "reply")) for c in changes)
    assert state2["subjects"][TEAM]["channels"] == state["subjects"][TEAM]["channels"]


def test_run_sends_telegram_and_commits(api, run, auth, cfg, ns) -> None:
    install(api, 1)
    run(watch.cmd_watch_init(auth, ns()))
    assert watch.state_path().exists()
    assert stat.S_IMODE(os.stat(watch.state_path()).st_mode) == 0o600

    install(api, 2)
    api.route("POST", "/botTOKEN/sendMessage", payload={"ok": True})
    run(watch.cmd_watch_run(auth, ns(dry_run=False, no_llm=False, print=False, json=False)))
    sent = [json.loads(r.content) for r in api.calls("/sendMessage")]
    assert sent and sent[0]["chat_id"] == "42" and sent[0]["parse_mode"] == "HTML"
    text = "\n".join(s["text"] for s in sent)
    assert "Linear Algebra" in text and "Exam room" in text and STUDENT in text
    before = len(sent)
    run(watch.cmd_watch_run(auth, ns(dry_run=False, no_llm=False, print=False, json=False)))
    assert len(api.calls("/sendMessage")) == before


def test_run_does_not_commit_when_send_fails(api, run, auth, cfg, ns) -> None:
    install(api, 1)
    run(watch.cmd_watch_init(auth, ns()))
    saved = watch.state_path().read_text()
    install(api, 2)
    api.route("POST", "/sendMessage", status=403, payload={"ok": False, "description": "blocked"})
    with pytest.raises(SystemExit):
        run(watch.cmd_watch_run(auth, ns(dry_run=False, no_llm=True, print=False, json=False)))
    assert watch.state_path().read_text() == saved


def test_init_writes_template(tmp_path: Path, monkeypatch, run, auth, ns) -> None:
    path = tmp_path / "cfg" / "watch.toml"
    monkeypatch.setenv(watch.CONFIG_ENV, str(path))
    run(watch.cmd_watch_init(auth, ns()))
    assert path.exists()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert watch.normalize_config(__import__("tomllib").loads(path.read_text()))["subjects"]


def test_filter_pages_tables_keep_only_own_rows() -> None:
    pages = [
        {"text": "Results", "tables": [[["ID", "Name", "Total"],
                                        ["20230001", "Petrov", "11"],
                                        [STUDENT, "Me", "15"]]]},
        {"text": "", "tables": [[["20239999", "Sidorova", "18"],
                                 [STUDENT, "Me", "retake"]]]},
    ]
    out = grades.filter_pages(pages, [STUDENT])
    assert out["status"] == "found"
    assert out["tables"][0]["header"] == ["ID", "Name", "Total"]
    assert out["tables"][0]["rows"] == [[STUDENT, "Me", "15"]]
    assert out["tables"][1]["header"] == ["ID", "Name", "Total"]
    assert "Petrov" not in json.dumps(out) and "Sidorova" not in json.dumps(out)


def test_extract_pdf_text_fallback() -> None:
    out = grades.extract_pdf(GRADES_PDF, [STUDENT])
    assert out["status"] == "found"
    assert out["lines"][0]["line"].startswith(STUDENT)
    assert out["lines"][0]["header"] == "ID Name Q1 Q2 Total"
    assert grades.extract_pdf(GRADES_PDF, ["99999999"])["status"] == "not_found"
    assert grades.extract_pdf(GRADES_PDF, [])["status"] == "no_student_id"


def test_id_must_match_whole_token() -> None:
    pages = [{"text": f"{STUDENT}9 Other 1\n1{STUDENT} Other 2", "tables": []}]
    assert grades.filter_pages(pages, [STUDENT])["status"] == "not_found"


def test_split_message_respects_limit() -> None:
    text = "\n".join("x" * 50 for _ in range(200))
    chunks = digest.split_message(text, 1000)
    assert all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


def test_send_telegram_falls_back_to_plain_text(api, run) -> None:
    api.route("POST", "/sendMessage", status=400, payload={"ok": False,
                                                          "description": "can't parse"})
    calls: list[dict[str, Any]] = []

    async def fake(token: str, method: str, payload: dict[str, Any]) -> tuple[int, dict]:
        calls.append(payload)
        if "parse_mode" in payload:
            return 400, {"ok": False, "description": "can't parse entities"}
        return 200, {"ok": True}

    original = digest.tg_post
    digest.tg_post = fake
    try:
        run(digest.send_telegram("T", "1", "<b>hi</b> &amp; <bad"))
    finally:
        digest.tg_post = original
    assert calls[1].get("parse_mode") is None
    assert "<b>" not in calls[1]["text"]


def test_summarize_uses_opencode_json_output(tmp_path: Path, run) -> None:
    script = tmp_path / "fake-opencode"
    log = tmp_path / "argv.json"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"open({str(log)!r}, 'w').write(json.dumps({{'argv': sys.argv, 'cwd': os.getcwd(),"
        " 'agent': open('.opencode/agents/teams-digest.md').read()}))\n"
        "print(json.dumps({'type': 'step_start'}))\n"
        "print(json.dumps({'type': 'text', 'part': {'type': 'text', 'text': '<b>Digest</b>'}}))\n")
    script.chmod(0o755)
    llm = {"model": "anthropic/claude-haiku-4-5", "command": [str(script), "run"], "timeout": 30}
    text = run(digest.summarize([{"kind": "post_new", "subject": "LA", "text": "hi"}], "T", llm))
    assert text == "<b>Digest</b>"
    seen = json.loads(log.read_text())
    assert seen["argv"][1] == "run"
    assert "--agent" in seen["argv"] and "teams-digest" in seen["argv"]
    assert "effect: deny" in seen["agent"]
    assert not Path(seen["cwd"]).exists()


def test_render_plain_escapes_html() -> None:
    text = digest.render_plain([{"kind": "post_new", "subject": "A<b>", "channel": "General",
                                 "author": "X", "text": "1 < 2 & 3"}], "Title")
    assert "A&lt;b&gt;" in text and "1 &lt; 2 &amp; 3" in text


def test_test_report_sends_sample(api, run, cfg, ns) -> None:
    api.route("POST", "/botTOKEN/sendMessage", payload={"ok": True})
    run(watch.cmd_watch_test_report({}, ns(no_llm=True, dry_run=False)))
    text = "\n".join(json.loads(r.content)["text"] for r in api.calls("/sendMessage"))
    assert "TEST REPORT" in text and STUDENT in text and "Exam schedule" in text
    assert not watch.state_path().exists()
