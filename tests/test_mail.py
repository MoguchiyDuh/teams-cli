import base64
import hashlib
import json

import pytest

from teams_cli.mail import (
    cmd_archive_mail,
    cmd_delete_mail,
    cmd_draft,
    cmd_folders,
    cmd_forward_mail,
    cmd_mail,
    cmd_mail_attachments,
    cmd_mail_download,
    cmd_mail_search,
    cmd_mail_thread,
    cmd_mark_mail,
    cmd_move_mail,
    cmd_read,
    cmd_reply_mail,
    cmd_send,
    email_address,
    fetch_message,
    folder_destination,
    legacy_address,
    legacy_folder,
    legacy_message,
    legacy_recipients,
    mail_attachments_payload,
    mail_call,
    mail_folders,
    mail_message_payload,
    mail_recipients,
    resolve_folder,
    resolve_message,
)

ID_A = "A" * 44
ID_B = "B" * 44


def msg(**over):
    row = {
        "id": "msg-1",
        "subject": "Hello",
        "from": {"emailAddress": {"name": "Ada", "address": "ada@example.edu"}},
        "sender": {"emailAddress": {"name": "Ada", "address": "ada@example.edu"}},
        "toRecipients": [{"emailAddress": {"name": "Bob", "address": "bob@example.edu"}}],
        "ccRecipients": [],
        "receivedDateTime": "2026-12-10T09:30:00Z",
        "isRead": True,
        "hasAttachments": False,
        "conversationId": "conv-1",
        "body": {"contentType": "text", "content": "Hi"},
    }
    row.update(over)
    return row


def fld(fid, name, count=0, **over):
    row = {
        "id": fid,
        "displayName": name,
        "parentFolderId": "root",
        "childFolderCount": count,
        "unreadItemCount": 0,
        "totalItemCount": 0,
        "isHidden": False,
    }
    row.update(over)
    return row


def body_of(request):
    return json.loads(request.content)


def test_legacy_address_and_recipients() -> None:
    raw = {"emailAddress": {"name": "Ada", "address": "ada@example.edu"}}

    assert legacy_address(raw) == {"Name": "Ada", "Address": "ada@example.edu"}
    assert legacy_address(None) == {"Name": "", "Address": ""}
    assert legacy_address({"emailAddress": None}) == {"Name": "", "Address": ""}
    assert legacy_address("junk") == {"Name": "", "Address": ""}
    assert legacy_recipients([raw, "junk", None]) == [{"EmailAddress": legacy_address(raw)}]
    assert legacy_recipients(None) == []


def test_legacy_folder_defaults_and_fields() -> None:
    empty = legacy_folder({})

    assert empty == {
        "Id": None,
        "DisplayName": "",
        "ParentFolderId": "",
        "ChildFolderCount": 0,
        "UnreadItemCount": 0,
        "TotalItemCount": 0,
        "IsHidden": False,
        "WellKnownName": "",
        "Path": "",
    }
    row = legacy_folder({
        "id": "f1", "displayName": "Inbox", "parentFolderId": "root",
        "childFolderCount": 2, "unreadItemCount": 3, "totalItemCount": 9,
        "isHidden": 0, "wellKnownName": "inbox", "path": "Inbox",
    })
    assert row["Id"] == "f1"
    assert row["Path"] == "Inbox"
    assert row["WellKnownName"] == "inbox"
    assert row["IsHidden"] is False
    assert row["UnreadItemCount"] == 3
    assert row["TotalItemCount"] == 9


def test_legacy_message_shape() -> None:
    row = legacy_message(msg(
        internetMessageHeaders=[{"name": "X-Test", "value": "v"}],
    ))

    assert row["Id"] == "msg-1"
    assert row["Subject"] == "Hello"
    assert row["From"] == {"EmailAddress": {"Name": "Ada", "Address": "ada@example.edu"}}
    assert row["Sender"]["EmailAddress"]["Address"] == "ada@example.edu"
    assert row["ToRecipients"] == [
        {"EmailAddress": {"Name": "Bob", "Address": "bob@example.edu"}},
    ]
    assert row["CcRecipients"] == []
    assert row["BccRecipients"] == []
    assert row["IsRead"] is True
    assert row["HasAttachments"] is False
    assert row["Body"] == {"ContentType": "text", "Content": "Hi"}
    assert row["InternetMessageHeaders"] == [{"name": "X-Test", "value": "v"}]

    bare = legacy_message({"id": "m"})
    assert bare["From"] is None
    assert bare["Sender"] is None
    assert bare["Body"] == {"ContentType": "", "Content": ""}
    assert "InternetMessageHeaders" not in bare


def test_email_address_validation_and_recipients() -> None:
    assert email_address(" ada@example.edu ") == "ada@example.edu"
    assert mail_recipients(None) == []
    assert mail_recipients(["a@b.co"]) == [{"emailAddress": {"address": "a@b.co"}}]

    for bad in ("nobody", "a@b", "a b@c.de", "Name <a@b.de>", "a@b.de,c@d.de", ""):
        with pytest.raises(SystemExit):
            email_address(bad)


def test_mail_attachments_payload_reads_files(tmp_path) -> None:
    note = tmp_path / "note.txt"
    note.write_bytes(b"hello")

    payload = mail_attachments_payload([str(note)])

    assert payload == [{
        "@odata.type": "#microsoft.graph.fileAttachment",
        "name": "note.txt",
        "contentType": "text/plain",
        "contentBytes": base64.b64encode(b"hello").decode(),
    }]
    assert mail_attachments_payload(None) == []
    with pytest.raises(SystemExit):
        mail_attachments_payload([str(tmp_path / "missing.txt")])


def test_mail_message_payload_html_and_optional_fields(ns, tmp_path) -> None:
    args = ns(to="bob@example.edu", subject="Hi", html=True,
              cc=["cc@example.edu"], bcc=None, attach=None)

    payload = mail_message_payload(args, "<p>Body</p>")

    assert payload["subject"] == "Hi"
    assert payload["body"] == {"contentType": "HTML", "content": "<p>Body</p>"}
    assert payload["toRecipients"] == [{"emailAddress": {"address": "bob@example.edu"}}]
    assert payload["ccRecipients"] == [{"emailAddress": {"address": "cc@example.edu"}}]
    assert "bccRecipients" not in payload
    assert "attachments" not in payload

    plain = ns(to="bob@example.edu", subject="Hi", html=False, cc=None, bcc=None, attach=None)
    assert mail_message_payload(plain, "x")["body"]["contentType"] == "Text"


def test_mail_folders_nested_traversal(api, run, auth) -> None:
    api.route("GET", "/childFolders", payload={"value": [fld("sub", "Sub")]})
    api.route("GET", "/me/mailFolders", payload={"value": [
        fld("in", "Inbox", 1),
        fld("ar", "Archive"),
        fld("in", "Inbox duplicate", 1),
    ]})

    rows = run(mail_folders(auth))

    assert [row["path"] for row in rows] == ["Inbox", "Archive", "Inbox/Sub"]
    root = api.calls("/v1.0/me/mailFolders")[0]
    assert root.url.params["includeHiddenFolders"] == "true"
    assert root.url.params["$top"] == "100"
    assert "childFolderCount" in root.url.params["$select"]
    child = api.last("/childFolders")
    assert child.url.path == "/v1.0/me/mailFolders/in/childFolders"
    assert child.url.params["includeHiddenFolders"] == "true"


def test_resolve_folder_well_known_skips_api(api, run, auth) -> None:
    folder = run(resolve_folder(auth, "INBOX"))

    assert folder == {"id": "inbox", "displayName": "INBOX", "path": "INBOX"}
    assert api.requests == []


def test_resolve_folder_exact_id_name_and_substring(api, run, auth) -> None:
    api.route("GET", "/me/mailFolders", payload={"value": [
        fld("f-42", "Projects"),
        fld("f-43", "Projects Old"),
        fld("f-8", "Receipts"),
    ]})

    assert run(resolve_folder(auth, "f-42"))["id"] == "f-42"
    assert run(resolve_folder(auth, "projects"))["id"] == "f-42"
    assert run(resolve_folder(auth, "receip"))["id"] == "f-8"
    assert run(resolve_folder(auth, "projects old"))["id"] == "f-43"


def test_resolve_folder_unknown_and_ambiguous(api, run, auth, capsys) -> None:
    api.route("GET", "/me/mailFolders", payload={"value": [fld("f1", "Inbox")]})

    with pytest.raises(SystemExit):
        run(resolve_folder(auth, "nowhere"))
    err = capsys.readouterr().err
    assert "folder not found: nowhere" in err
    assert "known: Inbox" in err

    api.routes.clear()
    api.route("GET", "/me/mailFolders", payload={"value": [
        fld("old-1", "Old mail"),
        fld("old-2", "Inbox/Old stuff"),
    ]})
    with pytest.raises(SystemExit):
        run(resolve_folder(auth, "old"))
    err = capsys.readouterr().err
    assert "amb: old-1" in err
    assert "amb: old-2" in err
    assert "matches multiple folders, be specific" in err


def test_folder_destination_well_known_and_custom(api, run, auth) -> None:
    api.route("GET", "/me/mailFolders/archive", payload={
        "id": "arch-real", "displayName": "Archive", "parentFolderId": "root",
    })

    folder = run(folder_destination(auth, "archive"))

    assert folder["id"] == "arch-real"
    assert folder["path"] == "archive"
    assert api.last("/me/mailFolders/archive").url.params["$select"] == (
        "id,displayName,parentFolderId"
    )

    api.routes.clear()
    api.requests.clear()
    api.route("GET", "/me/mailFolders", payload={"value": [fld("f-proj", "Projects")]})

    custom = run(folder_destination(auth, "projects"))

    assert custom["id"] == "f-proj"
    assert custom["path"] == "Projects"
    assert len(api.requests) == 1


def test_fetch_message_status_handling(api, run, auth, capsys) -> None:
    assert run(fetch_message(auth, "gone-id")) is None

    api.route("GET", "/me/messages/boom-id", status=500,
              payload={"error": {"code": "Boom", "message": "kaboom"}})
    with pytest.raises(SystemExit):
        run(fetch_message(auth, "boom-id"))
    assert "mail request failed: 500 Boom: kaboom" in capsys.readouterr().err


def test_resolve_message_by_id_and_subject(api, run, auth) -> None:
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))
    api.route("GET", "/me/mailFolders/f-1/messages", payload={"value": [
        msg(id="m1", subject="Budget Review"),
        msg(id="m2", subject="Lunch"),
    ]})
    api.route("GET", "/me/messages", payload={"value": [msg(id="m3", subject="Lunch menu")]})

    by_id = run(resolve_message(auth, ID_A))
    assert by_id["id"] == ID_A
    assert "subject" in api.last(f"/me/messages/{ID_A}").url.params["$select"]

    scoped = run(resolve_message(auth, "budget", {"id": "f-1"}))
    assert scoped["id"] == "m1"
    request = api.last("/me/mailFolders/f-1/messages")
    assert request.url.params["$top"] == "100"
    assert request.url.params["$orderby"] == "receivedDateTime desc"

    anywhere = run(resolve_message(auth, "lunch menu"))
    assert anywhere["id"] == "m3"
    assert api.last("/me/messages").url.path == "/v1.0/me/messages"


def test_resolve_message_ambiguous(api, run, auth, capsys) -> None:
    api.route("GET", "/me/messages", payload={"value": [
        msg(id="r1", subject="Report one"),
        msg(id="r2", subject="Report two"),
    ]})

    with pytest.raises(SystemExit):
        run(resolve_message(auth, "report"))
    err = capsys.readouterr().err
    assert "amb: r1" in err
    assert "amb: r2" in err
    assert "matches multiple messages, be specific" in err


def test_mail_call_accepts_and_rejects(api, run, auth, capsys) -> None:
    api.route("POST", "/me/sendMail", status=202)
    api.route("GET", "/me/messages/bad", status=400,
              payload={"error": {"code": "Bad", "message": "nope"}})

    status, _, _ = run(mail_call(auth, "/me/sendMail", "POST", {}, ok=(200, 202)))
    assert status == 202

    with pytest.raises(SystemExit):
        run(mail_call(auth, "/me/messages/bad"))
    assert "mail request failed: 400 Bad: nope" in capsys.readouterr().err


def test_cmd_folders_json(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/childFolders", payload={"value": [fld("sub", "Sub", 0, unreadItemCount=2)]})
    api.route("GET", "/me/mailFolders", payload={"value": [
        fld("in", "Inbox", 1, unreadItemCount=4, totalItemCount=10, wellKnownName="inbox"),
        fld("ar", "Archive", 0, isHidden=True),
    ]})

    run(cmd_folders(auth, ns(json=True)))

    rows = json.loads(capsys.readouterr().out)
    assert [row["Path"] for row in rows] == ["Inbox", "Archive", "Inbox/Sub"]
    assert rows[0]["WellKnownName"] == "inbox"
    assert rows[0]["UnreadItemCount"] == 4
    assert rows[1]["IsHidden"] is True
    assert rows[2]["ParentFolderId"] == "root"


def test_cmd_mail_text_and_unread_filter(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/me/mailFolders/inbox/messages", payload={"value": [
        msg(id="m1", subject="Unread thing", isRead=False),
        msg(id="m2", subject="Read thing"),
    ]})
    api.route("GET", "/me/mailFolders/junkemail/messages", payload={"value": []})

    run(cmd_mail(auth, ns(folder="inbox", limit=15, unread=False, json=False)))
    out = capsys.readouterr().out
    assert "* 2026-12-10 09:30  Ada" in out
    assert "Unread thing" in out
    assert "Read thing" in out
    assert api.last("/me/mailFolders/inbox/messages").url.params["$orderby"] == (
        "receivedDateTime desc"
    )

    run(cmd_mail(auth, ns(folder="junkemail", limit=15, unread=True, json=False)))
    assert capsys.readouterr().out.strip() == "(junkemail: no messages)"
    junk = api.last("/me/mailFolders/junkemail/messages")
    assert junk.url.params["$filter"] == "isRead eq false"
    assert "$orderby" not in junk.url.params


def test_cmd_read_by_index_headers_and_id(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/me/mailFolders/inbox/messages", payload={"value": [
        msg(subject="First", body={"contentType": "html", "content": "<p>Hi</p>"},
            internetMessageHeaders=[{"name": "X-Test", "value": "v"}]),
        msg(id="msg-2", subject="Second",
            body={"contentType": "html", "content": "<p>Line one</p>"},
            internetMessageHeaders=[{"name": "X-Test", "value": "v"}]),
    ]})
    args = ns(index=2, folder="inbox", id=None, headers=True, json=False)

    run(cmd_read(auth, args))
    out = capsys.readouterr().out
    request = api.last("/me/mailFolders/inbox/messages")
    assert request.url.params["$top"] == "2"
    assert "internetMessageHeaders" in request.url.params["$select"]
    assert "From: Ada <ada@example.edu>" in out
    assert "Date: 2026-12-10 09:30" in out
    assert "X-Test: v" in out
    assert out.rstrip().endswith("Line one")

    with pytest.raises(SystemExit):
        run(cmd_read(auth, ns(index=0, folder="inbox", id=None, headers=False, json=False)))

    with pytest.raises(SystemExit):
        run(cmd_read(auth, ns(index=1, folder="inbox", id="missing-id", headers=False, json=False)))
    assert "message not found: missing-id" in capsys.readouterr().err


def test_cmd_mail_search_query_limit_and_scope(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/me/messages", payload={"value": [
        msg(id="s1", subject="Budget 2026"),
        msg(id="s2", subject="Budget followup"),
    ]})
    api.route("GET", "/me/mailFolders/archive/messages", payload={"value": [
        msg(id="s3", subject="Archived budget"),
    ]})

    run(cmd_mail_search(auth, ns(query=' "budget 2026" ', folder=None, limit=1, json=True)))
    request = api.last("/me/messages")
    assert request.url.params["$search"] == '"budget 2026"'
    assert request.url.params["$top"] == "100"
    assert [row["Id"] for row in json.loads(capsys.readouterr().out)] == ["s1"]

    run(cmd_mail_search(auth, ns(query="budget", folder="archive", limit=5, json=True)))
    assert api.last("/me/mailFolders/archive/messages").url.params["$search"] == '"budget"'
    assert [row["Id"] for row in json.loads(capsys.readouterr().out)] == ["s3"]

    with pytest.raises(SystemExit):
        run(cmd_mail_search(auth, ns(query='  "" ', folder=None, limit=5, json=False)))
    assert "search query required" in capsys.readouterr().err


def test_cmd_mail_thread_conversation_selector_and_escaping(api, run, auth, ns, capsys) -> None:
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A, conversationId="conv-2"))
    api.route("GET", "/me/messages", payload={"value": [
        msg(id="t2", subject="Second", receivedDateTime="2026-12-10T12:00:00Z"),
        msg(id="t1", subject="First", receivedDateTime="2026-12-10T08:00:00Z"),
    ]})

    run(cmd_mail_thread(auth, ns(selector="", conversation="conv'9", limit=50, json=True)))
    request = api.last("/me/messages")
    assert request.url.params["$filter"] == "conversationId eq 'conv''9'"
    assert [row["Id"] for row in json.loads(capsys.readouterr().out)] == ["t1", "t2"]

    run(cmd_mail_thread(auth, ns(selector=ID_A, conversation=None, limit=10, json=False)))
    out = capsys.readouterr().out
    assert "First" in out and "Second" in out
    assert api.last("/me/messages").url.params["$filter"] == "conversationId eq 'conv-2'"

    with pytest.raises(SystemExit):
        run(cmd_mail_thread(auth, ns(selector="", conversation=None, limit=10, json=False)))
    assert "message selector or --conversation required" in capsys.readouterr().err


def test_cmd_mail_attachments_kinds(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/attachments/att-ref", payload={
        "id": "att-ref", "sourceUrl": "https://contoso.example/doc",
    })
    api.route("GET", "/attachments/att-src", payload={
        "id": "att-src", "sourceUrl": "https://contoso.example/remote",
    })
    api.route("GET", "/attachments/att-item", payload={
        "id": "att-item",
        "item": {"@odata.type": "#microsoft.graph.message", "subject": "Inner"},
    })
    api.route("GET", "/attachments", payload={"value": [
        {"id": "att-file", "name": "a.txt", "size": 3,
         "@odata.type": "#microsoft.graph.fileAttachment"},
        {"id": "att-item", "name": "inner.eml", "size": 10,
         "@odata.type": "#microsoft.graph.itemAttachment"},
        {"id": "att-ref", "name": "link.pdf", "size": 1,
         "@odata.type": "#microsoft.graph.referenceAttachment"},
        {"id": "att-src", "name": "remote.docx", "size": 0,
         "sourceUrl": "https://contoso.example/remote"},
        {"id": "att-x", "name": "blob"},
    ]})
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))

    run(cmd_mail_attachments(auth, ns(message=ID_A, json=True)))

    output = json.loads(capsys.readouterr().out)
    assert output["messageId"] == ID_A
    rows = {row["id"]: row for row in output["attachments"]}
    assert rows["att-file"]["type"] == "fileAttachment"
    assert rows["att-item"]["type"] == "itemAttachment"
    assert rows["att-item"]["item"] == {"type": "message", "subject": "Inner"}
    assert rows["att-ref"]["type"] == "referenceAttachment"
    assert rows["att-ref"]["sourceUrl"] == "https://contoso.example/doc"
    assert rows["att-src"]["type"] == "referenceAttachment"
    assert rows["att-src"]["sourceUrl"] == "https://contoso.example/remote"
    assert rows["att-x"]["type"] == "unknown"
    assert api.calls("/attachments/att-file") == []
    assert api.calls("/attachments/att-x") == []
    assert api.last("/attachments/att-item").url.params["$expand"] == (
        "microsoft.graph.itemattachment/item"
    )
    listing = [r for r in api.calls("/attachments") if r.url.path.endswith("/attachments")]
    assert "isInline" in listing[0].url.params["$select"]


def test_cmd_mail_download_file_out_dir_and_safe_name(
    api, run, auth, ns, capsys, tmp_path, monkeypatch,
) -> None:
    api.route("GET", "/$value", text="payload")
    api.route("GET", "/attachments", payload={"value": [
        {"id": "att-1", "name": "notes.txt", "size": 7,
         "@odata.type": "#microsoft.graph.fileAttachment"},
        {"id": "att-2", "name": "../../evil.txt", "size": 7,
         "@odata.type": "#microsoft.graph.fileAttachment"},
    ]})
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))

    run(cmd_mail_download(auth, ns(message=ID_A, attachment="notes.txt",
                                   out=str(tmp_path), json=True)))

    result = json.loads(capsys.readouterr().out)
    digest = hashlib.sha256(b"payload").hexdigest()
    assert result["file"] == str(tmp_path / "notes.txt")
    assert result["bytes"] == 7
    assert result["sha256"] == digest
    assert result["type"] == "fileAttachment"
    assert result["status"] == 200
    assert (tmp_path / "notes.txt").read_bytes() == b"payload"
    download = api.last("/$value")
    assert download.headers["Authorization"].startswith("Bearer ")

    monkeypatch.chdir(tmp_path)
    run(cmd_mail_download(auth, ns(message=ID_A, attachment="../../evil.txt",
                                   out=None, json=True)))
    result = json.loads(capsys.readouterr().out)
    assert result["file"] == "evil.txt"
    assert (tmp_path / "evil.txt").read_bytes() == b"payload"
    assert not (tmp_path.parent / "evil.txt").exists()


def test_cmd_mail_download_reference_and_unknown_die(
    api, run, auth, ns, capsys, tmp_path,
) -> None:
    api.route("GET", "/attachments/att-ref", payload={
        "id": "att-ref", "sourceUrl": "https://contoso.example/launch",
    })
    api.route("GET", "/attachments", payload={"value": [
        {"id": "att-ref", "name": "link.pdf",
         "@odata.type": "#microsoft.graph.referenceAttachment"},
    ]})
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))

    with pytest.raises(SystemExit):
        run(cmd_mail_download(auth, ns(message=ID_A, attachment="link.pdf",
                                       out=None, json=False)))
    err = capsys.readouterr().err
    assert "reference attachment has no downloadable content" in err
    assert "https://contoso.example/launch" in err
    assert api.calls("/$value") == []

    api.routes.clear()
    api.route("GET", "/attachments", payload={"value": [
        {"id": "att-x", "name": "blob"},
    ]})
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))

    with pytest.raises(SystemExit):
        run(cmd_mail_download(auth, ns(message=ID_A, attachment="blob",
                                       out=None, json=False)))
    assert "unsupported attachment type: unknown" in capsys.readouterr().err


def test_cmd_mail_download_rejects_untrusted_redirect(
    api, run, auth, ns, capsys, tmp_path,
) -> None:
    api.route("GET", "/$value", status=302,
              headers={"location": "https://evil.example.com/tool.exe"})
    api.route("GET", "/attachments", payload={"value": [
        {"id": "att-1", "name": "tool.exe", "size": 3,
         "@odata.type": "#microsoft.graph.fileAttachment"},
    ]})
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))
    out = tmp_path / "tool.exe"

    with pytest.raises(SystemExit):
        run(cmd_mail_download(auth, ns(message=ID_A, attachment="tool.exe",
                                       out=str(out), json=False)))
    assert "untrusted transfer host: evil.example.com" in capsys.readouterr().err
    assert not out.exists()


def test_cmd_send_payload_and_json(api, run, auth, ns, capsys) -> None:
    api.route("POST", "/me/sendMail", status=202)
    args = ns(to="bob@example.edu", subject="Hello", body="Hi there",
              cc=["cc@example.edu"], bcc=None, attach=None, html=True, json=True)

    run(cmd_send(auth, args))

    request = api.last("/me/sendMail")
    assert request.method == "POST"
    assert request.url.path == "/v1.0/me/sendMail"
    body = body_of(request)
    assert body["saveToSentItems"] is True
    message = body["message"]
    assert message["subject"] == "Hello"
    assert message["body"] == {"contentType": "HTML", "content": "Hi there"}
    assert message["toRecipients"] == [{"emailAddress": {"address": "bob@example.edu"}}]
    assert message["ccRecipients"] == [{"emailAddress": {"address": "cc@example.edu"}}]
    assert "bccRecipients" not in message
    assert json.loads(capsys.readouterr().out) == {
        "status": 202, "to": ["bob@example.edu"],
    }


def test_cmd_send_attachment_payload(api, run, auth, ns, tmp_path, capsys) -> None:
    api.route("POST", "/me/sendMail", status=202)
    note = tmp_path / "note.txt"
    note.write_bytes(b"abc")
    args = ns(to="bob@example.edu", subject="Files", body="see attached",
              cc=None, bcc=["secret@example.edu"], attach=[str(note)],
              html=False, json=False)

    run(cmd_send(auth, args))

    message = body_of(api.last("/me/sendMail"))["message"]
    assert message["body"]["contentType"] == "Text"
    assert message["bccRecipients"] == [{"emailAddress": {"address": "secret@example.edu"}}]
    assert message["attachments"] == [{
        "@odata.type": "#microsoft.graph.fileAttachment",
        "name": "note.txt",
        "contentType": "text/plain",
        "contentBytes": base64.b64encode(b"abc").decode(),
    }]
    assert capsys.readouterr().out.strip() == "sent to bob@example.edu"


def test_cmd_send_preflight_limits(api, run, auth, ns, tmp_path, capsys) -> None:
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (3 * 1024 * 1024))
    args = ns(to="bob@example.edu", subject="Big", body="x",
              cc=None, bcc=None, attach=[str(big)], html=False, json=True)

    with pytest.raises(SystemExit):
        run(cmd_send(auth, args))
    assert "attachment too large for a single request" in capsys.readouterr().err

    first = tmp_path / "one.bin"
    second = tmp_path / "two.bin"
    chunk = b"x" * int(2.9 * 1024 * 1024)
    first.write_bytes(chunk)
    second.write_bytes(chunk)
    args = ns(to="bob@example.edu", subject="Big", body="x",
              cc=None, bcc=None, attach=[str(first), str(second)],
              html=False, json=True)

    with pytest.raises(SystemExit):
        run(cmd_send(auth, args))
    assert "sendMail request too large" in capsys.readouterr().err
    assert api.calls("/me/sendMail") == []


def test_cmd_send_invalid_recipient(api, run, auth, ns, capsys) -> None:
    args = ns(to="not-an-email", subject="Hi", body="x",
              cc=None, bcc=None, attach=None, html=False, json=False)

    with pytest.raises(SystemExit):
        run(cmd_send(auth, args))
    assert "invalid email address: not-an-email" in capsys.readouterr().err
    assert api.requests == []


def test_cmd_draft_creates_and_requires_id(api, run, auth, ns, capsys) -> None:
    api.route("POST", "/me/messages", status=201,
              payload={"id": "draft-1", "webLink": "https://outlook.office.com/draft"})
    args = ns(to="bob@example.edu", subject="Draft", body="draft body",
              cc=None, bcc=None, attach=None, html=False, json=True)

    run(cmd_draft(auth, args))

    request = api.last("/me/messages")
    assert request.method == "POST"
    assert body_of(request)["subject"] == "Draft"
    assert json.loads(capsys.readouterr().out) == {
        "status": 201, "id": "draft-1", "webLink": "https://outlook.office.com/draft",
    }

    api.routes.clear()
    api.route("POST", "/me/messages", status=201, payload={})
    with pytest.raises(SystemExit):
        run(cmd_draft(auth, args))
    assert "draft creation returned no id" in capsys.readouterr().err


def test_cmd_reply_mail_and_reply_all(api, run, auth, ns, capsys) -> None:
    api.route("POST", f"/me/messages/{ID_A}/replyAll", status=202)
    api.route("POST", f"/me/messages/{ID_A}/reply", status=202)
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A, subject="Question"))

    run(cmd_reply_mail(auth, ns(message=ID_A, body="Thanks all", all=True, json=True)))

    assert json.loads(capsys.readouterr().out) == {
        "status": 202, "messageId": ID_A, "action": "replyAll",
    }
    assert body_of(api.last("/replyAll")) == {"comment": "Thanks all"}

    run(cmd_reply_mail(auth, ns(message=ID_A, body="Thanks", all=False, json=False)))
    assert capsys.readouterr().out.strip() == "replied to Question"
    assert body_of(api.last("/reply")) == {"comment": "Thanks"}


def test_cmd_forward_mail_payload_and_validation(api, run, auth, ns, capsys) -> None:
    api.route("POST", f"/me/messages/{ID_A}/forward", status=202)
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))

    run(cmd_forward_mail(auth, ns(message=ID_A, to="carol@example.edu",
                                  body="FYI", json=True)))

    request = api.last("/forward")
    assert body_of(request) == {
        "comment": "FYI",
        "toRecipients": [{"emailAddress": {"address": "carol@example.edu"}}],
    }
    assert json.loads(capsys.readouterr().out) == {
        "status": 202, "messageId": ID_A, "to": "carol@example.edu",
    }

    before = len(api.requests)
    with pytest.raises(SystemExit):
        run(cmd_forward_mail(auth, ns(message=ID_A, to="bad", body="FYI", json=False)))
    assert len(api.requests) == before
    assert "invalid email address: bad" in capsys.readouterr().err


def test_cmd_mark_mail_read_unread_and_state(api, run, auth, ns, capsys) -> None:
    api.route("PATCH", f"/me/messages/{ID_A}", payload=msg(id=ID_A))
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A, subject="Notice"))

    run(cmd_mark_mail(auth, ns(message=ID_A, state="read", json=True)))

    assert body_of(api.last(f"/me/messages/{ID_A}")) == {"isRead": True}
    assert json.loads(capsys.readouterr().out) == {
        "status": 200, "messageId": ID_A, "isRead": True,
    }

    run(cmd_mark_mail(auth, ns(message=ID_A, state="unread", json=False)))
    assert capsys.readouterr().out.strip() == "marked unread: Notice"
    assert body_of(api.last(f"/me/messages/{ID_A}")) == {"isRead": False}

    api.requests.clear()
    with pytest.raises(SystemExit):
        run(cmd_mark_mail(auth, ns(message=ID_A, state="seen", json=False)))
    assert "state must be read or unread" in capsys.readouterr().err
    assert api.requests == []


def test_cmd_move_mail_custom_and_well_known(api, run, auth, ns, capsys) -> None:
    api.route("POST", f"/me/messages/{ID_A}/move", payload={"id": "moved-1"})
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A))
    api.route("GET", "/me/mailFolders", payload={"value": [fld("f-proj", "Projects")]})

    run(cmd_move_mail(auth, ns(message=ID_A, folder="projects", json=True)))

    assert body_of(api.last("/move")) == {"destinationId": "f-proj"}
    assert json.loads(capsys.readouterr().out) == {
        "status": 200, "messageId": ID_A, "folderId": "f-proj", "id": "moved-1",
    }

    api.routes.clear()
    api.requests.clear()
    api.route("POST", f"/me/messages/{ID_B}/move", payload={"id": "moved-2"})
    api.route("GET", f"/me/messages/{ID_B}", payload=msg(id=ID_B))
    api.route("GET", "/me/mailFolders/archive", payload={
        "id": "arch-real", "displayName": "Archive", "parentFolderId": "root",
    })

    run(cmd_move_mail(auth, ns(message=ID_B, folder="archive", json=False)))

    assert body_of(api.last("/move")) == {"destinationId": "arch-real"}
    assert capsys.readouterr().out.strip() == "moved to archive"


def test_cmd_archive_mail_already_and_move(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/me/mailFolders/archive", payload={
        "id": "arch-1", "displayName": "Archive", "parentFolderId": "root",
    })
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A, parentFolderId="arch-1"))

    run(cmd_archive_mail(auth, ns(message=ID_A, json=True)))

    assert json.loads(capsys.readouterr().out) == {
        "status": 200, "messageId": ID_A, "folderId": "arch-1", "archived": True,
    }
    assert api.calls("/move") == []

    api.route("POST", f"/me/messages/{ID_B}/move", payload={"id": "moved-3"})
    api.route("GET", f"/me/messages/{ID_B}", payload=msg(id=ID_B, parentFolderId="inbox"))

    run(cmd_archive_mail(auth, ns(message=ID_B, json=False)))

    assert capsys.readouterr().out.strip() == "archived"
    assert body_of(api.last("/move")) == {"destinationId": "arch-1"}


def test_cmd_delete_mail(api, run, auth, ns, capsys) -> None:
    api.route("DELETE", f"/me/messages/{ID_A}", status=204)
    api.route("GET", f"/me/messages/{ID_A}", payload=msg(id=ID_A, subject="Remove me"))

    run(cmd_delete_mail(auth, ns(message=ID_A, json=True)))

    assert api.last(f"/me/messages/{ID_A}").method == "DELETE"
    assert json.loads(capsys.readouterr().out) == {"status": 204, "messageId": ID_A}

    run(cmd_delete_mail(auth, ns(message=ID_A, json=False)))
    assert capsys.readouterr().out.strip() == "deleted Remove me"
