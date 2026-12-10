import json
import urllib.parse

import pytest

from teams_cli import core, teams

CID = "19:chat@unq.gbl.spaces"
TARGET = "33333333-3333-3333-3333-333333333333"


def chatsvc(path: str) -> str:
    return f"{core.TEAMS_BASE}/api/chatsvc/emea/v1{path}"


def query(request) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(str(request.url)).query)


def body(request) -> dict:
    return json.loads(request.content)


def last_call(api, needle: str, method: str):
    return [request for request in api.calls(needle) if request.method == method][-1]


def test_strip_html_removes_markup_and_entities() -> None:
    raw = "<p>Hello <b>world</b></p><p>a &amp; b<br/>c</p>"
    assert teams.strip_html(raw) == "Hello world\na & b\nc"
    assert teams.strip_html("<style>x{}</style><script>bad()</script><!-- c -->ok") == "ok"
    assert teams.strip_html("a&nbsp;&lt;b&gt;&quot;c&quot;") == 'a <b>"c"'


def test_msg_sender_variants() -> None:
    assert teams.msg_sender({"from": {"user": {"displayName": "Ada"}}}) == "Ada"
    assert teams.msg_sender({"from": {"user": {"id": "0123456789abcdef"}}}) == "0123456789ab"
    assert teams.msg_sender({"from": {"user": {}}}) == "?"
    assert teams.msg_sender({"imdisplayname": "Grace"}) == "Grace"
    assert teams.msg_sender({}) == "[system]"


def test_message_page_filters_and_rejects_bad_shape() -> None:
    rows = teams.message_page({"messages": [{"id": "1"}, "skip", {"id": "2"}]})
    assert rows == [{"id": "1"}, {"id": "2"}]
    with pytest.raises(SystemExit):
        teams.message_page({"messages": {}})
    with pytest.raises(SystemExit):
        teams.message_page({})


def test_conv_name_and_kind() -> None:
    assert teams.conv_name({"threadProperties": {"topic": "  Team  "}}) == "Team"
    assert teams.conv_name({"id": core.NOTIFICATIONS_ID}) == "Activity"
    assert teams.conv_name({"id": "48:notes"}) == "Personal notes (You)"
    assert teams.conv_name({"lastMessage": {"imdisplayname": "Ada"}}) == "Ada"
    assert teams.conv_name({}) == "Unnamed chat"
    assert teams.conv_kind({"id": "19:x@thread.tacv2"}) == "channel"
    assert teams.conv_kind({"id": "19:meeting_x@thread.v2"}) == "meeting"
    assert teams.conv_kind({"id": "19:x@unq.gbl.spaces"}) == "chat"
    assert teams.conv_kind({"id": "19:x@thread.v2"}) == "group"
    assert teams.conv_kind({"id": "48:notes"}) == "conversation"


def test_message_html_and_location_id() -> None:
    assert teams.message_html('a & <b> "c"\r\nd') == '<p>a &amp; &lt;b&gt; &quot;c&quot;<br>d</p>'
    location = ("https://teams.cloud.microsoft/api/chatsvc/emea/v1/users/ME/conversations/"
                "19%3Aabc%40unq.gbl.spaces/messages/1700000000000")
    assert teams.message_id_from_location(location) == "1700000000000"
    assert teams.message_id_from_location("") == ""
    assert teams.message_id_from_location("https://x/a/") == "a"


def test_one_on_one_id_sorted_and_requires_oid(auth) -> None:
    assert teams.one_on_one_id(auth, "11111111-1111-1111-1111-111111111111") == (
        "19:11111111-1111-1111-1111-111111111111_"
        "22222222-2222-2222-2222-222222222222@unq.gbl.spaces"
    )
    with pytest.raises(SystemExit):
        teams.one_on_one_id({}, TARGET)


def test_activity_fields_read_flag_and_fallbacks() -> None:
    marked = {
        "id": "1",
        "properties": {
            "isread": "FALSE",
            "activity": {
                "activitySubtype": "chatMessage",
                "sourceUserImDisplayName": "Ada",
                "messagePreview": "<p>hi &amp; bye</p>",
                "activityTimestamp": "2026-12-10T08:00:00Z",
                "sourceThreadId": CID,
            },
        },
    }
    fields = teams.activity_fields(marked)
    assert fields["read"] is False
    assert fields["type"] == "chatMessage"
    assert fields["sender"] == "Ada"
    assert fields["preview"] == "hi & bye"
    assert fields["time"] == "2026-12-10T08:00:00Z"
    assert fields["conversation"] == CID
    plain = teams.activity_fields({
        "id": "2",
        "properties": {"isread": True},
        "messagetype": "Text",
        "imdisplayname": "Bob",
        "content": "<b>x</b>",
        "composetime": "t2",
    })
    assert plain["read"] is True
    assert plain["type"] == "Text"
    assert plain["sender"] == "Bob"
    assert plain["preview"] == "x"
    assert plain["time"] == "t2"
    assert plain["conversation"] is None


def test_read_conversation_returns_empty_without_link(api, run, auth) -> None:
    api.route("GET", "/conversations/", payload={})

    assert run(teams.read_conversation(auth, CID, 10)) == []
    request = api.last("/conversations/")
    assert query(request)["view"] == ["msnp24Equivalent"]


def test_read_conversation_pages_and_respects_limit(api, run, auth) -> None:
    page_one = chatsvc("/page-one")
    page_two = chatsvc("/page-two")
    api.route("GET", "/conversations/", payload={"messages": page_one})
    api.route("GET", "/page-one", payload={
        "messages": [{"id": "1"}, {"id": "2"}],
        "_metadata": {"backwardLink": page_two},
    })
    api.route("GET", "/page-two", payload={"messages": [{"id": "3"}]})

    rows = run(teams.read_conversation(auth, CID, 10))
    assert [row["id"] for row in rows] == ["1", "2", "3"]
    limited = run(teams.read_conversation(auth, CID, 2))
    assert [row["id"] for row in limited] == ["1", "2"]
    assert len(api.calls("/page-two")) == 1


def test_read_messages_builds_url_and_pages(api, run, auth) -> None:
    page_two = chatsvc("/page-two")
    api.route("GET", "/messages", payload={
        "messages": [{"id": "10"}, {"id": "9"}],
        "_metadata": {"backwardLink": page_two},
    })
    api.route("GET", "/page-two", payload={"messages": [{"id": "8"}]})

    rows = run(teams.read_messages(auth, CID, 10))
    assert [row["id"] for row in rows] == ["10", "9", "8"]
    first = api.calls("/messages")[0]
    params = query(first)
    assert params["view"] == ["msnp24Equivalent|supportsMessageProperties"]
    assert params["pageSize"] == ["50"]
    assert params["startTime"] == ["1"]
    assert CID in urllib.parse.unquote(str(first.url))

    limited = run(teams.read_messages(auth, CID, 1, thread_id="1700"))
    assert [row["id"] for row in limited] == ["10"]
    threaded = urllib.parse.unquote(str(api.last("/messages").url))
    assert "messageid=1700" in threaded


def test_read_messages_detects_paging_loop(api, run, auth, capsys) -> None:
    base = (f"{core.TEAMS_BASE}/api/chatsvc/emea/v1/users/ME/conversations/"
            f"{urllib.parse.quote(CID, safe='')}/messages")
    first_url = f"{base}?view=msnp24Equivalent|supportsMessageProperties&pageSize=50&startTime=1"
    api.route("GET", "/messages", payload={
        "messages": [{"id": "1"}],
        "_metadata": {"backwardLink": first_url},
    })

    with pytest.raises(SystemExit):
        run(teams.read_messages(auth, CID, 10))
    assert "paging loop detected" in capsys.readouterr().err


def test_resolve_conversation_exact_id(api, run, auth) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": CID, "threadProperties": {"topic": "Direct chat"}},
        {"id": "19:other@unq.gbl.spaces", "threadProperties": {"topic": "Other"}},
    ]})

    conv = run(teams.resolve_conversation(auth, CID))
    assert conv["id"] == CID
    assert not api.calls("/me/joinedTeams")
    assert query(api.last("/users/ME/conversations"))["pageSize"] == ["200"]


def test_resolve_conversation_by_name(api, run, auth) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": CID, "threadProperties": {"topic": "Project Alpha"}},
        {"id": "19:other@unq.gbl.spaces", "threadProperties": {"topic": "Random"}},
    ]})
    api.route("GET", "/me/joinedTeams", payload={"value": []})

    assert run(teams.resolve_conversation(auth, "alpha"))["id"] == CID


def test_resolve_conversation_channel_match(api, run, auth) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})
    api.route("GET", "/me/joinedTeams", payload={"value": [
        {"id": "t1", "displayName": "Class A"},
    ]})
    api.route("GET", "/teams/t1/channels", payload={"value": [
        {"id": "19:general@thread.tacv2", "displayName": "General"},
    ]})

    conv = run(teams.resolve_conversation(auth, "general"))
    assert conv["id"] == "19:general@thread.tacv2"
    assert conv["_team"] == "Class A"
    assert conv["threadProperties"]["topic"] == "General"


def test_resolve_conversation_ambiguous(api, run, auth, capsys) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": "19:a@unq.gbl.spaces", "threadProperties": {"topic": "Design sync"}},
        {"id": "19:b@unq.gbl.spaces", "threadProperties": {"topic": "Design sync"}},
    ]})
    api.route("GET", "/me/joinedTeams", payload={"value": []})

    with pytest.raises(SystemExit):
        run(teams.resolve_conversation(auth, "design"))
    err = capsys.readouterr().err
    assert err.count("amb:") == 2
    assert "19:a@unq.gbl.spaces" in err
    assert "19:b@unq.gbl.spaces" in err


def test_resolve_conversation_missing_and_raw_fallback(api, run, auth, capsys) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})
    api.route("GET", "/me/joinedTeams", payload={"value": []})

    with pytest.raises(SystemExit):
        run(teams.resolve_conversation(auth, "nonexistent"))
    assert "conversation not found" in capsys.readouterr().err
    raw = run(teams.resolve_conversation(auth, "19:raw@thread.v2"))
    assert raw == {"id": "19:raw@thread.v2", "threadProperties": {"topic": ""}}


def test_resolve_channel_by_name(api, run, auth) -> None:
    api.route("GET", "/teams/t1/channels", payload={"value": [
        {"id": "19:general@thread.tacv2", "displayName": "General"},
        {"id": "19:random@thread.tacv2", "displayName": "Random"},
    ]})

    assert run(teams.resolve_channel(auth, "t1", "19:general@thread.tacv2"))["id"] == (
        "19:general@thread.tacv2"
    )
    assert run(teams.resolve_channel(auth, "t1", "rand"))["id"] == "19:random@thread.tacv2"


def test_resolve_channel_ambiguous(api, run, auth, capsys) -> None:
    api.route("GET", "/teams/t1/channels", payload={"value": [
        {"id": "19:a@thread.tacv2", "displayName": "General Chat"},
        {"id": "19:b@thread.tacv2", "displayName": "General Talk"},
    ]})

    with pytest.raises(SystemExit):
        run(teams.resolve_channel(auth, "t1", "general"))
    err = capsys.readouterr().err
    assert err.count("amb:") == 2
    assert "19:a@thread.tacv2" in err


def test_resolve_channel_missing(api, run, auth) -> None:
    api.route("GET", "/teams/t1/channels", payload={"value": [
        {"id": "19:random@thread.tacv2", "displayName": "Random"},
    ]})

    with pytest.raises(SystemExit):
        run(teams.resolve_channel(auth, "t1", "general"))


def test_graph_people_sanitizes_query_and_parses(api, run, auth) -> None:
    api.route("GET", "/v1.0/users", payload={"value": [
        {"id": "u1", "displayName": "Ada Lovelace"},
        "skip",
    ]})

    rows = run(teams.graph_people(auth, 'Ada "Lovelace"', 5))
    assert rows == [{"id": "u1", "displayName": "Ada Lovelace"}]
    request = api.last("/v1.0/users")
    params = query(request)
    assert params["$search"] == ['"displayName:Ada Lovelace"']
    assert params["$top"] == ["5"]
    assert "displayName" in params["$select"][0]
    assert request.headers["ConsistencyLevel"] == "eventual"


def test_resolve_person_paths(api, run, auth, capsys) -> None:
    guid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    api.route("GET", "/v1.0/users/aaaaaaaa", payload={"id": guid, "displayName": "Guid User"})
    api.route("GET", "/v1.0/users/student@example.edu", payload={
        "id": "u-email", "displayName": "Student",
    })
    api.route("GET", "/v1.0/users", payload={"value": [
        {"id": "u1", "displayName": "Alice Smith"},
        {"id": "u2", "displayName": "Alice Jones"},
    ]})

    assert run(teams.resolve_person(auth, guid))["id"] == guid
    assert run(teams.resolve_person(auth, "student@example.edu"))["id"] == "u-email"
    assert run(teams.resolve_person(auth, "alice smith"))["id"] == "u1"
    with pytest.raises(SystemExit):
        run(teams.resolve_person(auth, "alice"))
    assert capsys.readouterr().err.count("amb:") == 2


def test_dm_conversation_reuses_existing(api, run, auth) -> None:
    want = teams.one_on_one_id(auth, TARGET)
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": want, "threadProperties": {"topic": "DM"}},
    ]})

    assert run(teams.dm_conversation(auth, TARGET)) == want
    assert not [request for request in api.requests if request.method == "POST"]


def test_dm_conversation_creates_thread(api, run, auth) -> None:
    want = teams.one_on_one_id(auth, TARGET)
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})
    api.route("POST", "/threads", status=201, headers={
        "location": f"{chatsvc('/threads')}/{urllib.parse.quote(want, safe='')}",
    })

    assert run(teams.dm_conversation(auth, TARGET)) == want
    sent = body(api.last("/threads"))
    assert sent["members"] == [
        {"id": f"8:orgid:{auth['oid']}", "role": "Admin"},
        {"id": f"8:orgid:{TARGET}", "role": "Admin"},
    ]
    assert sent["properties"] == {
        "threadType": "chat", "fixedRoster": True, "uniquerosterthread": True,
    }


def test_dm_conversation_accepts_same_host_location(api, run, auth) -> None:
    want = teams.one_on_one_id(auth, TARGET)
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})
    api.route("POST", "/threads", status=201, headers={
        "location": (f"{core.TEAMS_BASE}/api/chatsvc/emea/v1/threads/"
                     f"{urllib.parse.quote(want, safe='')}"),
    })

    assert run(teams.dm_conversation(auth, TARGET)) == want


def test_dm_conversation_rejects_foreign_host_location(api, run, auth, capsys) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})
    api.route("POST", "/threads", status=201, headers={
        "location": "https://attacker.example/api/chatsvc/threads/19:evil@unq.gbl.spaces",
    })

    with pytest.raises(SystemExit):
        run(teams.dm_conversation(auth, TARGET))
    err = capsys.readouterr().err
    assert "attacker.example" in err
    assert "19:evil" not in err


def test_dm_conversation_rejects_empty_location(api, run, auth, capsys) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": []})
    api.route("POST", "/threads", status=201, headers={"location": ""})

    with pytest.raises(SystemExit):
        run(teams.dm_conversation(auth, TARGET))
    assert "no location" in capsys.readouterr().err


def test_send_message_payload_and_reply(api, run, auth) -> None:
    location = (f"{core.TEAMS_BASE}/api/chatsvc/emea/v1/users/ME/conversations/"
                f"{urllib.parse.quote(CID, safe='')}/messages/1700000000001")
    api.route("POST", "/messages", status=201, headers={"location": location})

    msg_id, status = run(teams.send_message(auth, CID, "hello & bye"))
    assert (msg_id, status) == ("1700000000001", 201)
    sent = body(api.last("/messages"))
    assert sent["content"] == "<p>hello &amp; bye</p>"
    assert sent["messagetype"] == "RichText/Html"
    assert sent["contenttype"] == "text"
    assert sent["clientmessageid"].isdigit()
    assert sent["properties"] == {"importance": ""}
    assert "replyChainId" not in sent
    assert CID in urllib.parse.unquote(str(api.last("/messages").url))

    reply_id, reply_status = run(teams.send_message(auth, CID, "answer", thread_id="1699"))
    assert (reply_id, reply_status) == ("1700000000001", 201)
    reply = body(api.last("/messages"))
    assert reply["replyChainId"] == "1699"
    assert "messageid=1699" in urllib.parse.unquote(str(api.last("/messages").url))


def test_latest_message_id(api, run, auth) -> None:
    api.route("GET", "zzz", payload={"messages": [{"id": "abc"}]})
    api.route("GET", "/messages", payload={"messages": [
        {"id": "100"}, {"id": "99"}, {"id": "abc"}, {"id": "77"},
    ]})

    assert run(teams.latest_message_id(auth, CID)) == "100"
    fallback = run(teams.latest_message_id(auth, "19:zzz@unq.gbl.spaces"))
    assert fallback.isdigit()
    assert int(fallback) > 10**12


def test_activity_rows_dedupes_and_limits(api, run, auth) -> None:
    sync_link = (f"{core.TEAMS_BASE}/api/chatsvc/emea/v1/users/ME/conversations/"
                 "48:notifications/messages?syncState=tok")
    api.route("GET", "notifications", payload={
        "messages": [{"id": "1"}, {"id": "1"}, {"id": "2"}],
        "_metadata": {"syncState": sync_link},
    })

    assert [row["id"] for row in run(teams.activity_rows(auth, 1))] == ["1"]
    assert len(api.calls("notifications")) == 1
    rows = run(teams.activity_rows(auth, 10))
    assert [row["id"] for row in rows] == ["1", "2"]
    assert len(api.calls("notifications")) == 3
    assert query(api.calls("notifications")[-1])["syncState"] == ["tok"]


def test_search_rows_builds_payload_and_maps(api, run, auth) -> None:
    api.route("POST", "/searchservice/api/v2/query", payload={"EntitySets": [{
        "ResultSets": [{"Results": [
            {"Source": {
                "Id": "m1",
                "ConversationId": {"Id": CID},
                "ClientThreadId": "1700",
                "ConversationTopic": "Budget",
                "TeamName": "Finance",
                "Sender": {"EmailAddress": {"Name": "Ada"}},
                "DateTimeSent": "2026-12-10T06:00:00Z",
                "Preview": "<b>numbers</b> &amp; charts",
            }},
            "skip",
        ]}],
    }]})

    rows = run(teams.search_rows(auth, "budget", 3))
    assert rows == [{
        "id": "m1",
        "conversation": CID,
        "thread": "1700",
        "topic": "Budget",
        "team": "Finance",
        "sender": "Ada",
        "time": "2026-12-10T06:00:00Z",
        "preview": "numbers & charts",
    }]
    sent = body(api.last("/searchservice/api/v2/query"))
    entity = sent["entityRequests"][0]
    assert entity["query"] == {
        "queryString": "budget AND NOT (isClientSoftDeleted:TRUE)",
        "displayQueryString": "budget",
    }
    assert entity["size"] == 3
    assert entity["topResultsCount"] == 3


def test_cmd_posts_text_and_json(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/me/joinedTeams", payload={"value": [
        {"id": "t1", "displayName": "Class A"},
    ]})
    api.route("GET", "/teams/t1/channels", payload={"value": [
        {"id": "19:general@thread.tacv2", "displayName": "General"},
    ]})
    api.route("GET", "/conversations/", payload={"messages": chatsvc("/posts-page")})
    api.route("GET", "/posts-page", payload={"messages": [
        {
            "content": "<p>Hello</p>",
            "originalarrivaltime": "2026-12-10T10:00:00Z",
            "from": {"user": {"displayName": "Ada"}},
        },
        {"content": "<addmember>sys</addmember>", "id": "sys"},
    ]})

    args = ns(team="class a", channel="general", limit=10, json=False)
    run(teams.cmd_posts(auth, args))
    out = capsys.readouterr().out
    assert "[2026-12-10 10:00] Ada: Hello" in out
    assert "addmember" not in out

    args.json = True
    run(teams.cmd_posts(auth, args))
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 2


def test_cmd_chats_messages_unread(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/messages", payload={"messages": [{
        "id": "1",
        "content": "<p>Hi</p>",
        "originalarrivaltime": "2026-12-10T09:00:00Z",
        "from": {"user": {"displayName": "Ada"}},
    }]})
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {
            "id": CID,
            "threadProperties": {"topic": "Direct chat"},
            "lastMessage": {
                "imdisplayname": "Ada",
                "originalarrivaltime": "2026-12-10T09:00:00Z",
                "content": "<p>hey</p>",
            },
        },
        {"id": "19:grp@thread.v2", "threadProperties": {"topic": "Group"}},
        {"id": "19:meeting_abc@thread.v2", "threadProperties": {"topic": "Meeting"}},
        {"id": "19:news@thread.tacv2", "threadProperties": {"topic": "News"}},
        {"id": "48:notes"},
    ]})
    api.route("GET", "/api/csa/", payload={
        "chats": [
            {"id": "c1", "isRead": False, "title": "Unread chat",
             "lastMessage": {"composetime": "2026-12-10T07:00:00Z"}},
            {"id": "c2", "isRead": True, "title": "Read chat"},
        ],
        "teams": [{"displayName": "Class", "channels": [
            {"id": "ch1", "isMessageRead": False, "displayName": "General"},
            {"id": "ch2", "isMessageRead": False, "displayName": "Empty",
             "isEmptyConversation": True},
            {"id": "ch3", "isMessageRead": True, "displayName": "Read"},
        ]}],
    })

    run(teams.cmd_chats(auth, ns(limit=10, json=False)))
    out = capsys.readouterr().out
    assert "Direct chat" in out
    assert "News" not in out
    assert "meeting" in out

    run(teams.cmd_chats(auth, ns(limit=10, json=True)))
    chatted = json.loads(capsys.readouterr().out)
    assert {row["id"] for row in chatted} == {
        CID, "19:grp@thread.v2", "19:meeting_abc@thread.v2",
    }

    run(teams.cmd_messages(auth, ns(conversation=CID, limit=5, thread=None, json=True)))
    messages = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in messages] == ["1"]

    run(teams.cmd_unread(auth, ns(json=True)))
    unread = json.loads(capsys.readouterr().out)
    assert unread == [
        {"kind": "chat", "id": "c1", "name": "Unread chat", "parent": "",
         "time": "2026-12-10T07:00:00Z"},
        {"kind": "channel", "id": "ch1", "name": "General", "parent": "Class", "time": ""},
    ]


def test_cmd_activity_search_people(api, run, auth, ns, capsys) -> None:
    api.route("GET", "notifications", payload={"messages": [{
        "id": "a1",
        "properties": {
            "isread": "false",
            "activity": {
                "activitySubtype": "chatMessage",
                "sourceUserImDisplayName": "Ada",
                "messagePreview": "<b>hi there</b>",
                "activityTimestamp": "2026-12-10T08:00:00Z",
                "sourceThreadId": CID,
            },
        },
    }]})
    api.route("POST", "/searchservice/api/v2/query", payload={"EntitySets": [{
        "ResultSets": [{"Results": [{"Source": {
            "Id": "m1",
            "ConversationTopic": "Budget",
            "Sender": {"EmailAddress": {"Name": "Ada"}},
            "DateTimeSent": "2026-12-10T06:00:00Z",
            "Preview": "<b>numbers</b>",
        }}]}],
    }]})
    api.route("GET", "/v1.0/users", payload={"value": [
        {"id": "u1", "displayName": "Ada Lovelace", "mail": "ada@example.edu"},
    ]})

    run(teams.cmd_activity(auth, ns(limit=5, json=False)))
    out = capsys.readouterr().out
    assert "*[" in out
    assert "chatMessage" in out
    assert "hi there" in out

    run(teams.cmd_activity(auth, ns(limit=5, json=True)))
    assert len(json.loads(capsys.readouterr().out)) == 1

    run(teams.cmd_search(auth, ns(query="budget", limit=2, json=True)))
    searched = json.loads(capsys.readouterr().out)
    assert searched[0]["id"] == "m1"
    assert searched[0]["preview"] == "numbers"

    run(teams.cmd_people(auth, ns(query="ada", limit=2, json=True)))
    people = json.loads(capsys.readouterr().out)
    assert people[0]["mail"] == "ada@example.edu"


def test_cmd_post_reply_dm(api, run, auth, ns, capsys) -> None:
    dm_id = teams.one_on_one_id(auth, TARGET)
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": CID, "threadProperties": {"topic": "Project"}},
        {"id": dm_id, "threadProperties": {"topic": "DM with Bob"}},
    ]})
    api.route("GET", "/me/joinedTeams", payload={"value": []})
    api.route("POST", "/messages", status=201, headers={
        "location": chatsvc("/users/ME/conversations/x/messages/1700000000002"),
    })
    api.route("GET", "/v1.0/users/bob@example.edu", payload={
        "id": TARGET, "displayName": "Bob",
    })

    run(teams.cmd_post(auth, ns(conversation=CID, body="hi", json=True)))
    posted = json.loads(capsys.readouterr().out)
    assert posted == {"conversation": CID, "messageId": "1700000000002", "status": 201}
    assert body(api.last("/messages"))["content"] == "<p>hi</p>"

    run(teams.cmd_reply(auth, ns(conversation="project", message="1700",
                                 body="answer", json=True)))
    replied = json.loads(capsys.readouterr().out)
    assert replied["root"] == "1700"
    assert replied["conversation"] == CID
    assert body(api.last("/messages"))["replyChainId"] == "1700"

    run(teams.cmd_dm(auth, ns(person="bob@example.edu", body="yo", json=True)))
    direct = json.loads(capsys.readouterr().out)
    assert direct["conversation"] == dm_id
    assert direct["to"] == "Bob"
    assert direct["status"] == 201
    assert dm_id in urllib.parse.unquote(str(api.last("/messages").url))


def test_cmd_post_http_error(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": CID, "threadProperties": {"topic": "Project"}},
    ]})
    api.route("POST", "/messages", status=400, payload={
        "error": {"code": "BadRequest", "message": "nope"},
    })

    with pytest.raises(SystemExit):
        run(teams.cmd_post(auth, ns(conversation=CID, body="hi", json=True)))
    err = capsys.readouterr().err
    assert "ic3 request failed: 400" in err
    assert "BadRequest" in err


def test_cmd_edit_and_delete_message(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": CID, "threadProperties": {"topic": "Project"}},
    ]})
    api.route("PUT", "/messages/1700", payload={})
    api.route("DELETE", "/messages/1700", status=204)

    run(teams.cmd_edit_message(auth, ns(conversation=CID, message="1700",
                                        body="new text", json=True)))
    edited = json.loads(capsys.readouterr().out)
    assert edited == {"conversation": CID, "messageId": "1700", "status": 200}
    put = last_call(api, "/messages/1700", "PUT")
    assert body(put) == {
        "content": "<p>new text</p>",
        "messagetype": "RichText/Html",
        "contenttype": "text",
    }

    run(teams.cmd_delete_message(auth, ns(conversation=CID, message="1700", json=True)))
    deleted = json.loads(capsys.readouterr().out)
    assert deleted["status"] == 204
    delete = last_call(api, "/messages/1700", "DELETE")
    assert "behavior=softDelete" in str(delete.url)


def test_cmd_reactions_and_mark_read(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/messages", payload={"messages": [{"id": "100"}, {"id": "90"}]})
    api.route("GET", "/users/ME/conversations", payload={"conversations": [
        {"id": CID, "threadProperties": {"topic": "Project"}},
    ]})
    api.route("PUT", "/properties", status=204)
    api.route("DELETE", "/properties", status=204)

    run(teams.cmd_react(auth, ns(conversation=CID, message="100", emoji="like", json=True)))
    reacted = json.loads(capsys.readouterr().out)
    assert reacted["emoji"] == "like"
    assert reacted["status"] == 204
    put_react = last_call(api, "/properties", "PUT")
    emotions = body(put_react)["emotions"]
    assert emotions["key"] == "like"
    assert isinstance(emotions["value"], int)
    assert query(put_react)["name"] == ["emotions"]

    run(teams.cmd_unreact(auth, ns(conversation=CID, message="100", emoji="like", json=True)))
    assert json.loads(capsys.readouterr().out)["status"] == 204
    delete = last_call(api, "/properties", "DELETE")
    assert body(delete) == {"emotions": {"key": "like"}}

    run(teams.cmd_mark_read(auth, ns(conversation=CID, json=True)))
    marked = json.loads(capsys.readouterr().out)
    assert marked["messageId"] == "100"
    assert marked["status"] == 204
    put_read = [request for request in api.calls("/properties")
                if request.method == "PUT"][-1]
    horizon = body(put_read)["consumptionhorizon"].split(";")
    assert len(horizon) == 3
    assert horizon[0] == horizon[1]
    assert horizon[0].isdigit()
    assert horizon[2] == "100"
    assert query(put_read)["name"] == ["consumptionhorizon"]
