import asyncio
import base64
import json
import stat
import uuid
from typing import Any

import httpx
import pytest

from teams_cli import core
from teams_cli import transport as transport_module
from teams_cli.client import TeamsClient
from teams_cli.transport import Transport, close_transport, use_transport


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _jwt(claims: dict[str, Any]) -> str:
    payload = json.dumps(claims).encode()
    return f"{_b64(b'{}')}.{_b64(payload)}.{_b64(b'signature')}"


async def _no_sleep(_delay: float) -> None:
    return None


def test_fold_normalizes_unicode() -> None:
    assert core.fold("Café ÉCOLE") == "cafe ecole"
    assert core.fold("ÄÖÜ") == "aou"
    assert core.fold("plain") == "plain"


def test_limit_value_validation() -> None:
    assert core.limit_value(None) is None
    assert core.limit_value(5) == 5
    with pytest.raises(SystemExit):
        core.limit_value(0)
    with pytest.raises(SystemExit):
        core.limit_value(-3)


def test_local_download_name_and_quote_segment() -> None:
    assert core.local_download_name("dir/file.txt") == "file.txt"
    assert core.local_download_name("..\\..\\etc\\passwd") == ".._.._etc_passwd"
    assert core.local_download_name("..") == "download"
    assert core.local_download_name("a/..") == "download"
    assert core.local_download_name("") == "download"
    assert core.quote_segment("a b/c!d?e#f") == "a%20b%2Fc!d%3Fe%23f"


def test_jwt_claims_decodes_and_rejects_malformed(auth) -> None:
    assert core.jwt_claims(_jwt({"tid": "abc"})) == {"tid": "abc"}
    assert core.jwt_claims(auth["tokens"]["graph"]["token"])["tid"] == auth["tenant"]

    with pytest.raises(ValueError):
        core.jwt_claims("a.b")
    not_json = f"{_b64(b'{}')}.{_b64(b'not json')}.{_b64(b'sig')}"
    with pytest.raises(ValueError):
        core.jwt_claims(not_json)
    not_object = f"{_b64(b'{}')}.{_b64(b'[]')}.{_b64(b'sig')}"
    with pytest.raises(TypeError):
        core.jwt_claims(not_object)


def test_save_load_auth_roundtrip(auth) -> None:
    with pytest.raises(SystemExit):
        core.load_auth()

    core.save_auth(auth)

    text = core.AUTH_FILE.read_text()
    assert auth["tokens"]["graph"]["token"] not in text
    assert json.loads(text)["tokens"] == {}
    assert stat.S_IMODE(core.AUTH_FILE.stat().st_mode) == 0o600

    loaded = core.load_auth()
    assert loaded["tenant"] == auth["tenant"]
    assert loaded["user"] == auth["user"]
    assert loaded["tokens"] == {}


def test_save_auth_restricts_existing_mode() -> None:
    core.AUTH_FILE.write_text("{}")
    core.AUTH_FILE.chmod(0o644)

    core.save_auth({"tenant": "acme"})

    assert stat.S_IMODE(core.AUTH_FILE.stat().st_mode) == 0o600
    assert json.loads(core.AUTH_FILE.read_text()) == {"tenant": "acme", "tokens": {}}


def test_store_login_uses_tenant_claim(auth) -> None:
    state: dict[str, Any] = {"tokens": {}}
    token = {"refresh_token": "rt-login", "access_token": auth["tokens"]["graph"]["token"]}

    core.store_login(state, token)

    assert state["tenant"] == auth["tenant"]
    assert state["user"] == auth["user"]
    assert state["oid"] == auth["oid"]
    assert state["rt"] == "rt-login"
    assert state["rt_client"] == core.LOGIN_CLIENT
    assert state["tokens"]["graph"]["scope"] == core.SCOPE_GRAPH
    uuid.UUID(state["xms"]["session_id"])
    saved = json.loads(core.AUTH_FILE.read_text())
    assert saved["tokens"] == {}
    assert saved["tenant"] == auth["tenant"]


def test_tenant_region_prefers_saved_region_and_claims(auth) -> None:
    assert core.tenant_region(auth) == "emea"

    claimed = {"tokens": {"graph": {"token": _jwt({"tenant_region_scope": "NA"})}}}
    assert core.tenant_region(claimed) == "amer"

    assert core.tenant_region({}) == "emea"


def test_tenant_region_ignores_malformed_cached_token() -> None:
    assert core.tenant_region({"tokens": {"graph": {"token": "bad"}}}) == "emea"


def test_teams_headers_include_identity(auth) -> None:
    headers = core.teams_headers(auth, "tok-123")

    assert headers["Authorization"] == "Bearer tok-123"
    assert headers["Accept"] == "application/json"
    assert headers["x-ms-object-id"] == auth["oid"]
    assert headers["x-ms-partition"] == "emea03"
    assert headers["x-ms-region"] == "emea"
    assert headers["x-ms-session-id"] == "session"
    assert headers["x-ms-user-type"] == "real-user"
    assert headers["Referer"].startswith("https://teams.cloud.microsoft/")
    uuid.UUID(headers["x-ms-request-id"])

    bare = core.teams_headers({"oid": "o1"}, "tok")
    assert bare["x-ms-partition"] == "emea03"
    assert bare["x-ms-region"] == "emea"
    uuid.UUID(bare["x-ms-session-id"])


def test_trusted_link_accepts_same_host_https() -> None:
    origin = "https://graph.microsoft.com/v1.0/me/events"
    link = f"{origin}?$skiptoken=page2"
    assert core.trusted_link(link, origin) == link

    sharepoint = "https://my.sharepoint.com/sites/class"
    assert core.trusted_link(sharepoint, sharepoint) == sharepoint


def test_trusted_link_rejects_untrusted_urls() -> None:
    origin = "https://graph.microsoft.com/v1.0/me"
    bad = [
        ("http://graph.microsoft.com/v1.0/me", origin),
        ("https://user:pw@graph.microsoft.com/v1.0/me", origin),
        ("https://graph.microsoft.com:8443/v1.0/me", origin),
        ("https://graph.microsoft.com:abc/v1.0/me", origin),
        ("https://evil.example/v1.0/me", origin),
        ("https://sub.graph.microsoft.com/v1.0/me", origin),
        ("https://example.com/x", "https://example.com/y"),
    ]
    for url, base in bad:
        with pytest.raises(SystemExit):
            core.trusted_link(url, base)


def test_trusted_service_link_enforces_prefix_and_path() -> None:
    origin = "https://teams.cloud.microsoft/api/chatsvc/emea/v1/users/ME/conversations"
    good = f"{origin}?pageSize=20"
    assert core.trusted_service_link(good, origin, "/api/chatsvc/") == good

    with pytest.raises(SystemExit):
        core.trusted_service_link(good.replace("/api/chatsvc/", "/api/csa/"), origin, "/api/chatsvc/")
    with pytest.raises(SystemExit):
        core.trusted_service_link(f"{origin}/%2e%2e/secret", origin, "/api/chatsvc/")


def test_transfer_link_validates_host_and_path() -> None:
    download = "https://contoso.sharepoint.com/personal/u/file.docx"
    assert core.transfer_link(download) == download
    assert core.transfer_link("https://graph.microsoft.com/v1.0/x") == (
        "https://graph.microsoft.com/v1.0/x"
    )
    assert core.transfer_link(download, "contoso.sharepoint.com") == download

    bad = [
        "http://contoso.sharepoint.com/x",
        "https://example.com/x",
        "https://contoso.sharepoint.com/a/%2e%2e/b",
        "https://contoso.sharepoint.com:8443/x",
    ]
    for url in bad:
        with pytest.raises(SystemExit):
            core.transfer_link(url)
    with pytest.raises(SystemExit):
        core.transfer_link(download, "fabrikam.sharepoint.com")


def test_http_full_retries_then_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(core.asyncio, "sleep", _no_sleep)
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, text="ok", headers={"x-attempts": str(len(attempts))})

    mocked = Transport(core.UA, mock=httpx.MockTransport(handler))

    async def go() -> tuple[int, dict[str, str], bytes]:
        try:
            return await core.http_full(
                "https://graph.microsoft.com/v1.0/me", {"X-Test": "1"}
            )
        finally:
            await mocked.aclose()

    with use_transport(mocked):
        status, headers, body = asyncio.run(go())

    assert status == 200
    assert body == b"ok"
    assert headers["x-attempts"] == "2"
    assert len(attempts) == 2
    assert attempts[0].headers["x-test"] == "1"


def test_http_full_dies_after_retries(monkeypatch) -> None:
    monkeypatch.setattr(core.asyncio, "sleep", _no_sleep)
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    mocked = Transport(core.UA, mock=httpx.MockTransport(handler))

    async def go() -> None:
        try:
            await core.http_full("https://graph.microsoft.com/v1.0/me")
        finally:
            await mocked.aclose()

    with use_transport(mocked), pytest.raises(SystemExit):
        asyncio.run(go())

    assert len(attempts) == core.RETRY_ATTEMPTS


def test_get_collection_pages_and_honors_limit(api, run) -> None:
    base = core.GRAPH_BASE
    page2 = f"{base}/me/colpage2"
    api.route("GET", "/me/colpage2", payload={"value": [{"id": 2}, {"id": 3}]})
    api.route("GET", "/me/collimited", payload={
        "value": [{"id": 0}, {"id": 1}, {"id": 2}],
        "@odata.nextLink": page2,
    })
    api.route("GET", "/me/col", payload={"value": [{"id": 1}], "@odata.nextLink": page2})

    rows = run(core.get_collection(f"{base}/me/col"))
    assert [row["id"] for row in rows] == [1, 2, 3]

    before = len(api.calls("/me/colpage2"))
    limited = run(core.get_collection(f"{base}/me/collimited", limit=2))
    assert [row["id"] for row in limited] == [0, 1]
    assert len(api.calls("/me/colpage2")) == before


def test_get_collection_rejects_loop_and_foreign_links(api, run) -> None:
    base = core.GRAPH_BASE
    loop_url = f"{base}/me/drivesloop"
    api.route("GET", "/me/drivesloop", payload={"value": [], "@odata.nextLink": loop_url})
    with pytest.raises(SystemExit):
        run(core.get_collection(loop_url))

    foreign_url = f"{base}/me/drivesforeign"
    api.route("GET", "/me/drivesforeign", payload={
        "value": [],
        "@odata.nextLink": "https://evil.example/v1.0/steal",
    })
    with pytest.raises(SystemExit):
        run(core.get_collection(foreign_url))
    assert not api.calls("evil.example")


def test_get_json_error_mapping(api, run, capsys) -> None:
    base = core.GRAPH_BASE
    forbidden = {"error": {"code": "Forbidden", "message": "no"}}
    api.route("GET", "/forbidden", status=403, payload=forbidden)

    with pytest.raises(SystemExit):
        run(core.get_json(f"{base}/forbidden", scope="Graph.Read"))
    assert "left class or no access: Graph.Read (403)" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        run(core.get_json(f"{base}/forbidden"))
    assert "403 Forbidden: no" in capsys.readouterr().err

    api.route("GET", "/nonjson", text="not json")
    with pytest.raises(SystemExit):
        run(core.get_json(f"{base}/nonjson"))
    assert "non-json response 200 from graph.microsoft.com" in capsys.readouterr().err

    api.route("GET", "/missing", status=404, payload={
        "error": {"code": "notFound", "message": "gone"},
    })
    with pytest.raises(SystemExit):
        run(core.get_json(f"{base}/missing"))
    assert "404 notFound: gone" in capsys.readouterr().err


def test_graph_page_pages_with_custom_headers(api, run, auth) -> None:
    base = core.GRAPH_BASE
    api.route("GET", "/me/gp2", payload={"value": [{"id": "b"}]})
    api.route("GET", "/me/gp", payload={
        "value": [{"id": "a"}],
        "@odata.nextLink": f"{base}/me/gp2",
    })

    rows = run(core.graph_page(auth, "/me/gp", headers={"Prefer": 'outlook.timezone="UTC"'}))

    assert [row["id"] for row in rows] == ["a", "b"]
    second = api.last("/me/gp2")
    assert second.headers["prefer"] == 'outlook.timezone="UTC"'
    assert second.headers["authorization"].startswith("Bearer ")


def test_graph_page_rejects_loop_and_foreign_links(api, run, auth) -> None:
    base = core.GRAPH_BASE
    loop_url = f"{base}/me/gploop"
    api.route("GET", "/me/gploop", payload={"value": [], "@odata.nextLink": loop_url})
    with pytest.raises(SystemExit):
        run(core.graph_page(auth, "/me/gploop"))

    api.route("GET", "/me/gpforeign", payload={
        "value": [],
        "@odata.nextLink": "https://evil.example/v1.0/steal",
    })
    with pytest.raises(SystemExit):
        run(core.graph_page(auth, "/me/gpforeign"))
    assert not api.calls("evil.example")


def test_graph_fetch_and_graph_ok(api, run, auth, capsys) -> None:
    api.route("POST", "/me/profile-raw", text="not json")
    api.route("GET", "/me/profile", payload={"id": "p1"})
    api.route("GET", "/me/ok", payload={"id": "o1"})
    api.route("GET", "/me/broken", status=500, payload={
        "error": {"code": "InternalError", "message": "kaput"},
    })

    status, _, body = run(core.graph_fetch(auth, "/me/profile"))
    assert (status, body) == (200, {"id": "p1"})
    assert api.last("/me/profile").headers["authorization"].startswith("Bearer ")

    status, _, body = run(core.graph_fetch(auth, "/me/profile-raw", "POST", {"x": 1}))
    assert (status, body) == (200, None)
    assert api.last("/me/profile-raw").headers["content-type"] == "application/json"

    status, _, body = run(core.graph_ok(auth, "/me/ok"))
    assert (status, body) == (200, {"id": "o1"})

    with pytest.raises(SystemExit):
        run(core.graph_ok(auth, "/me/broken"))
    assert "storage request failed: 500 InternalError: kaput" in capsys.readouterr().err


def test_api_request_payload_and_error_detail(api, run, auth, capsys) -> None:
    base = core.TEAMS_BASE
    api.route("POST", "/api/chatsvc/emea/v1/bad", status=400, payload={
        "error": {"code": "BadThing", "message": "nope"},
    })
    api.route("POST", "/api/chatsvc/", status=201, payload={"id": "t1"})

    url = f"{base}/api/chatsvc/emea/v1/threads"
    status, headers, body = run(
        core.api_request(auth, "ic3", core.SCOPE_IC3, url, "POST", {"members": []})
    )
    assert (status, body) == (201, {"id": "t1"})
    assert "content-type" in headers
    request = api.last("/v1/threads")
    assert request.headers["authorization"].startswith("Bearer ")
    assert request.headers["content-type"] == "application/json"
    assert request.headers["x-ms-object-id"] == auth["oid"]
    assert json.loads(request.content) == {"members": []}

    with pytest.raises(SystemExit):
        run(core.api_request(
            auth, "ic3", core.SCOPE_IC3, f"{base}/api/chatsvc/emea/v1/bad", "POST", {},
        ))
    assert "ic3 request failed: 400 BadThing: nope" in capsys.readouterr().err


def test_discover_tenant_accepts_guid_and_v1_issuer(api, run, auth) -> None:
    tenant = auth["tenant"]
    assert run(core.discover_tenant(f" {tenant.upper()} ")) == tenant
    assert api.requests == []

    api.route("GET", "/.well-known/openid-configuration", payload={
        "issuer": f"https://sts.windows.net/{tenant}/",
    })
    assert run(core.discover_tenant("Example.EDU")) == tenant
    request = api.last("/.well-known/openid-configuration")
    assert "/example.edu/" in request.url.path


def test_discover_tenant_v2_issuer(api, run, auth) -> None:
    api.route("GET", "/.well-known/openid-configuration", payload={
        "issuer": f"https://login.microsoftonline.com/{auth['tenant']}/v2.0",
    })
    assert run(core.discover_tenant("example.edu")) == auth["tenant"]


def test_discover_tenant_rejects_invalid_and_failed_discovery(api, run, capsys) -> None:
    for value in ("bad/tenant", "user@example.edu", " "):
        with pytest.raises(SystemExit):
            run(core.discover_tenant(value))
    assert "invalid tenant or domain" in capsys.readouterr().err

    api.route("GET", "/broken.example/.well-known/openid-configuration", status=500,
              payload={"error": {}})
    with pytest.raises(SystemExit):
        run(core.discover_tenant("broken.example"))
    assert "HTTP 500" in capsys.readouterr().err

    api.route("GET", "/text.example/.well-known/openid-configuration", text="nope")
    with pytest.raises(SystemExit):
        run(core.discover_tenant("text.example"))
    assert "non-json response" in capsys.readouterr().err

    api.route("GET", "/issuer.example/.well-known/openid-configuration", payload={
        "issuer": "https://sts.windows.net/not-a-tenant/",
    })
    with pytest.raises(SystemExit):
        run(core.discover_tenant("issuer.example"))
    assert "no tenant in issuer" in capsys.readouterr().err


def test_resolve_tenant_explicit_env_and_failure(api, run, auth, monkeypatch, capsys) -> None:
    tenant = auth["tenant"]
    assert run(core.resolve_tenant(tenant)) == tenant

    monkeypatch.setenv(core.TENANT_ENV, tenant)
    assert run(core.resolve_tenant(None)) == tenant
    assert run(core.resolve_tenant("")) == tenant
    monkeypatch.delenv(core.TENANT_ENV)

    with pytest.raises(SystemExit):
        run(core.resolve_tenant(None))
    assert "no tenant:" in capsys.readouterr().err

    api.route("GET", "/.well-known/openid-configuration", payload={
        "issuer": f"https://sts.windows.net/{tenant}/",
    })
    assert run(core.resolve_tenant("example.edu")) == tenant


def test_tenant_id_saved_env_and_domain(api, run, auth, monkeypatch) -> None:
    tenant = auth["tenant"]
    assert run(core.tenant_id(auth)) == tenant
    assert api.requests == []

    api.route("GET", "/.well-known/openid-configuration", payload={
        "issuer": f"https://sts.windows.net/{tenant}/",
    })
    monkeypatch.setenv(core.TENANT_ENV, "example.edu")
    env_state = {"user": "student@example.edu"}
    assert run(core.tenant_id(env_state)) == tenant
    assert "tenant" not in env_state

    monkeypatch.delenv(core.TENANT_ENV)
    state = {"user": "student@example.edu"}
    assert run(core.tenant_id(state)) == tenant
    assert state["tenant"] == tenant


def test_tenant_id_without_tenant_exits(run, capsys) -> None:
    with pytest.raises(SystemExit):
        run(core.tenant_id({}))
    assert "no tenant:" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        run(core.tenant_id({"user": "student"}))
    assert "no tenant:" in capsys.readouterr().err


def test_token_cache_hit(api, run, auth) -> None:
    cached = auth["tokens"]["graph"]["token"]

    assert run(core.token(auth, "graph", core.SCOPE_GRAPH)) == cached
    assert api.requests == []


def test_token_mints_when_expired(api, run, auth) -> None:
    auth["tokens"]["graph"]["exp"] = 0
    minted = _jwt({"exp": 4102444800, "tid": auth["tenant"]})
    api.route("POST", "/oauth2/v2.0/token", payload={
        "access_token": minted, "refresh_token": "rotated",
    })

    assert run(core.token(auth, "graph", core.SCOPE_GRAPH)) == minted

    assert auth["tokens"]["graph"]["exp"] == 4102444800
    assert auth["tokens"]["graph"]["scope"] == core.SCOPE_GRAPH
    assert auth["rt"] == "rotated"
    assert json.loads(core.AUTH_FILE.read_text())["tokens"] == {}
    request = api.last("/oauth2/v2.0/token")
    assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
    body = request.content.decode()
    assert "grant_type=refresh_token" in body
    assert "refresh_token=refresh-token" in body
    assert f"client_id={core.LOGIN_CLIENT}" in body


def test_transport_request_stream_and_aclose() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="stream-body", headers={"x-method": request.method})

    mocked = Transport(core.UA, mock=httpx.MockTransport(handler))

    async def go() -> tuple[str, bytes]:
        response = await mocked.request("GET", "https://graph.microsoft.com/x")
        async with mocked.stream("https://graph.microsoft.com/x") as streamed:
            chunks = [chunk async for chunk in streamed.aiter_bytes()]
        await mocked.aclose()
        await mocked.aclose()
        return response.text, b"".join(chunks)

    with use_transport(mocked):
        text, streamed = asyncio.run(go())

    assert text == "stream-body"
    assert streamed == b"stream-body"
    assert mocked.client.is_closed


def test_use_transport_scopes_and_restores(monkeypatch) -> None:
    inner = Transport(core.UA, mock=httpx.MockTransport(lambda _: httpx.Response(204)))
    monkeypatch.setattr(transport_module, "_transport", None)

    assert transport_module.transport() is not inner
    with use_transport(inner):
        assert transport_module.transport() is inner
    assert transport_module.transport() is not inner

    asyncio.run(close_transport())
    asyncio.run(inner.aclose())


def test_transport_global_creation_and_close(monkeypatch) -> None:
    monkeypatch.setattr(transport_module, "_transport", None)

    created = transport_module.transport()
    assert isinstance(created, Transport)
    assert transport_module.transport() is created

    asyncio.run(close_transport())
    assert transport_module._transport is None
    assert created.client.is_closed
    asyncio.run(close_transport())


def test_client_lifecycle_and_closed_errors(api, auth, run) -> None:
    client = TeamsClient(auth=auth, transport=api.transport)
    assert client.auth is auth

    async def flow() -> TeamsClient:
        async with client as entered:
            assert entered is client
        return client

    assert run(flow()) is client
    with pytest.raises(RuntimeError, match="client is closed"):
        run(client.graph("/me"))

    other = TeamsClient(auth=auth, transport=api.transport)

    async def close_twice() -> None:
        await other.aclose()
        await other.aclose()

    run(close_twice())
    with pytest.raises(RuntimeError, match="client is closed"):
        run(other.graph_all("/me"))


def test_client_graph_and_graph_all(api, auth, run) -> None:
    api.route("GET", "/me/drives2", payload={"value": [{"id": "d2"}]})
    api.route("GET", "/me/drives", payload={
        "value": [{"id": "d1"}],
        "@odata.nextLink": f"{core.GRAPH_BASE}/me/drives2",
    })
    api.route("GET", "/me/profile", payload={"id": "me"})
    client = TeamsClient(auth=auth, transport=api.transport)

    assert run(client.graph("/me/profile")) == {"id": "me"}
    rows = run(client.graph_all("/me/drives"))
    assert [row["id"] for row in rows] == ["d1", "d2"]

    run(client.aclose())


def test_client_conversations_and_messages(api, auth, run) -> None:
    conversation_id = "19:chat@unq.gbl.spaces"
    api.route("GET", "/joinedTeams", payload={"value": []})
    api.route("GET", "/messages", payload={"messages": [{"id": "m1", "content": "hi"}]})
    api.route("GET", "/conversations", payload={"conversations": [{
        "id": conversation_id,
        "threadProperties": {"topic": "Study group"},
    }]})
    client = TeamsClient(auth=auth, transport=api.transport)

    conversations = run(client.conversations())
    assert conversations[0]["id"] == conversation_id

    messages = run(client.messages("study"))
    assert messages == [{"id": "m1", "content": "hi"}]
    request = api.last("/messages")
    assert request.headers["x-ms-region"] == "emea"
    assert request.headers["authorization"].startswith("Bearer ")

    run(client.aclose())


def test_client_calendars_events_and_event(api, auth, run) -> None:
    event = {
        "id": "e1",
        "subject": "Standup",
        "start": {"dateTime": "2026-12-10T09:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-12-10T09:30:00", "timeZone": "UTC"},
    }
    api.route("GET", "/me/calendars", payload={"value": [{
        "id": "cal1", "name": "Work", "isDefaultCalendar": True,
    }]})
    api.route("GET", "/me/calendarView", payload={"value": [event]})
    client = TeamsClient(auth=auth, transport=api.transport)

    calendars = run(client.calendars())
    assert calendars[0]["id"] == "cal1"

    events = run(client.events())
    assert events[0]["id"] == "e1"
    assert api.last("/calendarView").headers["prefer"] == 'outlook.timezone="UTC"'

    assert run(client.event("Standup"))["id"] == "e1"

    run(client.aclose())


def test_client_meetings_and_meeting(api, auth, run) -> None:
    thread_id = "19:meeting_sync@thread.v2"
    api.route("GET", "/me/calendarView", payload={"value": [{
        "id": "e1",
        "subject": "Weekly Sync",
        "isOnlineMeeting": True,
        "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/abc"},
        "start": {"dateTime": "2026-12-10T10:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-12-10T10:30:00", "timeZone": "UTC"},
    }]})
    api.route("GET", "/conversations", payload={"conversations": [{
        "id": thread_id,
        "threadProperties": {"topic": "Weekly Sync"},
        "lastMessage": {"originalarrivaltime": "2026-12-10T10:00:00Z"},
    }]})
    client = TeamsClient(auth=auth, transport=api.transport)

    rows = run(client.meetings())
    assert rows[0]["subject"] == "Weekly Sync"
    assert rows[0]["joinUrl"].endswith("abc")
    assert rows[0]["threadId"] == thread_id

    meeting = run(client.meeting(thread_id))
    assert meeting["threadId"] == thread_id
    assert meeting["subject"] == "Weekly Sync"

    run(client.aclose())


def test_client_drive_and_item(api, auth, run) -> None:
    api.route("GET", "/root:/file.txt", payload={
        "id": "i1", "name": "file.txt", "file": {}, "size": 3,
    })
    api.route("GET", "/me/drive", payload={
        "id": "d1", "name": "OneDrive", "driveType": "personal",
    })
    client = TeamsClient(auth=auth, transport=api.transport)

    drive = run(client.drive())
    assert drive.id == "d1"

    item = run(client.item("file.txt"))
    assert item.name == "file.txt"
    assert item.id == "i1"
    assert item.kind == "file"
    assert item.drive_id == "d1"

    run(client.aclose())
