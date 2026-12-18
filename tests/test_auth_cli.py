import argparse
import base64
import hashlib
import json
import sys
import urllib.parse
from importlib.metadata import PackageNotFoundError

import pytest

from teams_cli import auth, cli, core
from teams_cli.vendor.entrance import PushEvent, Secret

TENANT = "11111111-1111-1111-1111-111111111111"
OID = "22222222-2222-2222-2222-222222222222"
USER = "student@example.edu"
FUTURE = 4102444800

EXPECTED_COMMANDS = {
    "activity", "archive-mail", "assignment", "assignments", "attach-work", "auth",
    "calendar", "calendars", "call", "calls", "channels", "chats", "classes",
    "copy-file", "create-event", "delete-event", "delete-file", "delete-mail",
    "delete-message", "dm", "download", "draft", "drives", "edit-message", "event",
    "file-info", "files", "folders", "forward-mail", "mail", "mail-attachments",
    "mail-download", "mail-search", "mail-thread", "mark-mail", "mark-read",
    "meeting", "meeting-chat", "meetings", "messages", "mkdir", "move-file",
    "move-mail", "people", "post", "posts", "react", "read", "recent-files",
    "recording-download", "recordings", "remove-work", "rename-file", "reply",
    "reply-all", "reply-mail", "respond-event", "search", "send", "shared-files",
    "submission", "teams", "transcript", "turn-in", "undo-turn-in", "unreact",
    "unread", "update-event", "upload", "watch",
}


def encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def jwt(claims: dict) -> str:
    return f"{encode(b'{}')}.{encode(json.dumps(claims).encode())}.{encode(b'sig')}"


TOKEN = jwt({"exp": FUTURE, "tid": TENANT, "oid": OID, "upn": USER})


def subcommands(parser: argparse.ArgumentParser) -> dict:
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return action.choices


def form(request) -> dict:
    return urllib.parse.parse_qs(request.content.decode())


def challenge_for(verifier: str) -> str:
    return encode(hashlib.sha256(verifier.encode()).digest())


def write_state(**overrides) -> dict:
    state = {
        "rt": "refresh-token",
        "rt_client": core.LOGIN_CLIENT,
        "tenant": TENANT,
        "user": USER,
        "oid": OID,
        "tokens": {},
    }
    state.update(overrides)
    core.AUTH_FILE.write_text(json.dumps(state))
    return state


def test_terminal_mfa_choose_auto() -> None:
    mfa = auth.TerminalMfa()
    assert mfa.choose(["otp", "push"]) == "push"
    assert mfa.choose(["otp"]) == "otp"


def test_terminal_mfa_explicit() -> None:
    assert auth.TerminalMfa("otp").choose(["push", "otp"]) == "otp"
    with pytest.raises(RuntimeError, match="unavailable"):
        auth.TerminalMfa("push").choose(["otp"])


def test_terminal_mfa_otp(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = []

    def fake_getpass(prompt: str) -> str:
        prompts.append(prompt)
        return "  123456 "

    monkeypatch.setattr("getpass.getpass", fake_getpass)

    assert auth.TerminalMfa().otp(2) == "123456"
    assert prompts == ["authenticator code (2/3): "]


def test_terminal_mfa_on_push(capsys: pytest.CaptureFixture) -> None:
    mfa = auth.TerminalMfa()
    mfa.on_push(PushEvent("number_matching", number="42", message="tap 42"))
    assert "tap 42" in capsys.readouterr().out

    mfa.on_push(PushEvent("unknown", message="hidden"))
    assert capsys.readouterr().out == ""


def test_pkce_shape() -> None:
    verifier, challenge = auth.pkce()
    assert len(verifier) == 43
    assert "=" not in verifier
    assert challenge == challenge_for(verifier)
    assert len(challenge) == 43
    assert "=" not in challenge
    assert auth.pkce()[0] != verifier


def test_authorize_url() -> None:
    first = urllib.parse.urlsplit(auth.authorize_url("challenge", TENANT))
    second = urllib.parse.urlsplit(auth.authorize_url("challenge", TENANT))
    assert first.netloc == "login.microsoftonline.com"
    assert first.path == f"/{TENANT}/oauth2/v2.0/authorize"
    query = urllib.parse.parse_qs(first.query)
    assert query["client_id"] == [core.LOGIN_CLIENT]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == [auth.REDIRECT_URI]
    assert query["response_mode"] == ["query"]
    assert query["scope"] == [core.LOGIN_SCOPE]
    assert query["code_challenge"] == ["challenge"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"][0]
    assert query["state"] != urllib.parse.parse_qs(second.query)["state"]


def test_token_url() -> None:
    assert auth.token_url(TENANT) == (
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    )


def test_exchange_code_success(api, run) -> None:
    api.route("POST", "/oauth2/v2.0/token",
              payload={"access_token": "at", "refresh_token": "rt"})

    result = run(auth.exchange_code("code-1", "verifier-1", TENANT))

    assert result == {"access_token": "at", "refresh_token": "rt"}
    request = api.last("/oauth2/v2.0/token")
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    body = form(request)
    assert body["grant_type"] == ["authorization_code"]
    assert body["code"] == ["code-1"]
    assert body["client_id"] == [core.LOGIN_CLIENT]
    assert body["redirect_uri"] == [auth.REDIRECT_URI]
    assert body["code_verifier"] == ["verifier-1"]
    assert body["scope"] == [core.LOGIN_SCOPE]


def test_exchange_code_non_json(api, run) -> None:
    api.route("POST", "/oauth2/v2.0/token", status=500, text="<html>oops</html>")

    with pytest.raises(RuntimeError, match="HTTP 500"):
        run(auth.exchange_code("code-1", "verifier-1", TENANT))


def test_exchange_code_missing_access_token(api, run) -> None:
    api.route("POST", "/oauth2/v2.0/token", payload={
        "error": "invalid_grant",
        "error_description": "AADSTS70008: expired",
    })

    with pytest.raises(RuntimeError, match="AADSTS70008"):
        run(auth.exchange_code("code-1", "verifier-1", TENANT))


def test_exchange_code_missing_refresh_token(api, run) -> None:
    api.route("POST", "/oauth2/v2.0/token", payload={"access_token": "at"})

    with pytest.raises(RuntimeError, match="no refresh token"):
        run(auth.exchange_code("code-1", "verifier-1", TENANT))


def test_password_login_resolves_domain(api, run, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def fake_login(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return {"code": "auth-code"}

    monkeypatch.setattr(auth, "login", fake_login)
    api.route("GET", "/example.edu/.well-known/openid-configuration",
              payload={"issuer": f"https://login.microsoftonline.com/{TENANT}/"})
    api.route("POST", "/oauth2/v2.0/token",
              payload={"access_token": "at", "refresh_token": "rt"})

    result = run(auth.password_login(USER, "pw", mfa="otp"))

    assert result == {"access_token": "at", "refresh_token": "rt"}
    parsed = urllib.parse.urlsplit(seen["url"])
    assert parsed.path == f"/{TENANT}/oauth2/v2.0/authorize"
    query = urllib.parse.parse_qs(parsed.query)
    assert query["code_challenge_method"] == ["S256"]
    assert seen["kwargs"]["username"] == USER
    assert isinstance(seen["kwargs"]["password"], Secret)
    assert seen["kwargs"]["mfa"].preferred == "otp"
    verifier = seen["kwargs"]["code_verifier"]
    assert query["code_challenge"] == [challenge_for(verifier)]
    body = form(api.last("/oauth2/v2.0/token"))
    assert body["code"] == ["auth-code"]
    assert body["code_verifier"] == [verifier]
    assert api.last("openid-configuration").url.path == (
        "/example.edu/.well-known/openid-configuration"
    )


def test_password_login_explicit_tenant_wins(api, run, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def fake_login(url, **kwargs):
        seen["url"] = url
        return {"code": "auth-code"}

    monkeypatch.setattr(auth, "login", fake_login)
    monkeypatch.setenv(core.TENANT_ENV, "env.onmicrosoft.com")
    api.route("POST", "/oauth2/v2.0/token",
              payload={"access_token": "at", "refresh_token": "rt"})

    run(auth.password_login(USER, "pw", tenant=TENANT, mfa="push"))

    assert f"/{TENANT}/oauth2/v2.0/authorize" in seen["url"]
    assert not api.calls("openid-configuration")


def test_password_login_no_code(run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "login", lambda url, **kwargs: {"code": ""})

    with pytest.raises(RuntimeError, match="no authorization code"):
        run(auth.password_login(USER, "pw", tenant=TENANT))


def test_password_login_no_tenant(run, capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        run(auth.password_login("student", "pw"))

    assert exc.value.code == 1
    assert "no tenant" in capsys.readouterr().err


def test_package_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "version", lambda name: "9.9.9")
    assert cli.package_version() == "9.9.9"

    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(cli, "version", missing)
    assert cli.package_version() == "dev"


def test_build_parser_all_subcommands() -> None:
    commands = subcommands(cli.build_parser())
    assert set(commands) == EXPECTED_COMMANDS
    assert set(subcommands(commands["auth"])) == {"login", "password", "status"}
    assert set(subcommands(commands["watch"])) == {"init", "run", "check", "status",
                                                   "test-telegram", "test-report"}


def test_auth_subcommand_wiring() -> None:
    parser = cli.build_parser()

    login = parser.parse_args(
        ["auth", "login", "-u", USER, "--tenant", "example.edu", "--mfa", "otp"]
    )
    assert login.fn is core.cmd_auth_login
    assert login.user == USER
    assert login.tenant == "example.edu"
    assert login.mfa == "otp"

    password = parser.parse_args(["auth", "password", "--tenant", "example.edu"])
    assert password.fn is core.cmd_auth_password
    assert password.user is None
    assert password.tenant == "example.edu"
    assert password.mfa == "auto"

    status = parser.parse_args(["auth", "status"])
    assert status.fn is core.cmd_auth_status


def test_json_flag() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["teams"]).json is False
    assert parser.parse_args(["teams", "--json"]).json is True


def test_join_command_not_exposed() -> None:
    parser = cli.build_parser()
    assert "join" not in subcommands(parser)
    assert not hasattr(cli, "cmd_join")
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["join"])
    assert exc.value.code == 2


def test_dispatch_auth_command(run, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    shutdowns = []

    async def fake_status(args):
        seen.append(args)

    async def fake_shutdown():
        shutdowns.append(True)

    monkeypatch.setattr(cli, "cmd_auth_status", fake_status)
    monkeypatch.setattr(cli, "shutdown", fake_shutdown)
    monkeypatch.setattr(cli, "load_auth", lambda: pytest.fail("load_auth called"))

    run(cli.dispatch(["auth", "status"]))

    assert [args.cmd for args in seen] == ["auth"]
    assert shutdowns == [True]


def test_dispatch_normal_command(run, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    shutdowns = []
    state = {"tokens": {}}

    async def fake_teams(a, args):
        seen.append((a, args))

    async def fake_shutdown():
        shutdowns.append(True)

    monkeypatch.setattr(cli, "cmd_teams", fake_teams)
    monkeypatch.setattr(cli, "shutdown", fake_shutdown)
    monkeypatch.setattr(cli, "load_auth", lambda: state)

    run(cli.dispatch(["teams", "--json"]))

    assert seen[0][0] is state
    assert seen[0][1].cmd == "teams"
    assert seen[0][1].json is True
    assert shutdowns == [True]


def test_dispatch_shutdown_on_error(run, monkeypatch: pytest.MonkeyPatch) -> None:
    shutdowns = []

    async def fake_teams(a, args):
        raise RuntimeError("boom")

    async def fake_shutdown():
        shutdowns.append(True)

    monkeypatch.setattr(cli, "cmd_teams", fake_teams)
    monkeypatch.setattr(cli, "shutdown", fake_shutdown)
    monkeypatch.setattr(cli, "load_auth", lambda: {"tokens": {}})

    with pytest.raises(RuntimeError, match="boom"):
        run(cli.dispatch(["teams"]))

    assert shutdowns == [True]


def test_main_version(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])

    assert exc.value.code == 0
    assert f"teams {cli.package_version()}" in capsys.readouterr().out


def test_main_reconfigures_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stream:
        def __init__(self) -> None:
            self.encoding = "ascii"
            self.calls = []

        def reconfigure(self, **kwargs) -> None:
            self.calls.append(kwargs)

    out = Stream()
    err = Stream()
    dispatched = []

    async def fake_dispatch(argv=None):
        dispatched.append(argv)

    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(cli, "dispatch", fake_dispatch)

    cli.main(["teams"])

    expected = [{"encoding": "utf-8", "errors": "replace"}]
    assert out.calls == expected
    assert err.calls == expected
    assert dispatched == [["teams"]]


def test_main_argparse_error(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([])

    assert exc.value.code == 2
    assert "required" in capsys.readouterr().err


def test_cmd_auth_password_prompts_and_persists(api, run, ns,
                                                monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture) -> None:
    calls = []
    input_prompts = []
    password_prompts = []

    async def fake_login(user, password, mfa, tenant):
        calls.append((user, password, mfa, tenant))
        return {"access_token": TOKEN, "refresh_token": "rt-fake"}

    def fake_input(prompt=""):
        input_prompts.append(prompt)
        return USER

    def fake_getpass(prompt=""):
        password_prompts.append(prompt)
        return "pw"

    monkeypatch.setattr(auth, "password_login", fake_login)
    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(core.getpass, "getpass", fake_getpass)
    api.route("POST", "/oauth2/v2.0/token",
              payload={"access_token": TOKEN, "refresh_token": "rt-rotated"})

    run(core.cmd_auth_password(ns(user=None, tenant=None, mfa="otp")))

    assert calls == [(USER, "pw", "otp", None)]
    assert input_prompts == ["user: "]
    assert password_prompts == ["password: "]
    assert len(api.calls("/oauth2/v2.0/token")) == 2
    state = json.loads(core.AUTH_FILE.read_text())
    assert state["tenant"] == TENANT
    assert state["user"] == USER
    assert state["oid"] == OID
    assert state["rt"] == "rt-rotated"
    assert state["tokens"] == {}
    assert "auth complete" in capsys.readouterr().out


def test_cmd_auth_password_user_flag(api, run, ns,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def fake_login(user, password, mfa, tenant):
        calls.append((user, password, mfa, tenant))
        return {"access_token": TOKEN, "refresh_token": "rt-fake"}

    monkeypatch.setattr(auth, "password_login", fake_login)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("input called"))
    monkeypatch.setattr(core.getpass, "getpass", lambda prompt="": "pw")
    api.route("POST", "/oauth2/v2.0/token",
              payload={"access_token": TOKEN, "refresh_token": "rt-rotated"})

    run(core.cmd_auth_password(ns(user=USER, tenant="example.edu", mfa="push")))

    assert calls == [(USER, "pw", "push", "example.edu")]
    assert json.loads(core.AUTH_FILE.read_text())["user"] == USER


def test_cmd_auth_password_no_refresh_token(run, ns, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture) -> None:
    async def fake_login(user, password, mfa, tenant):
        return {"access_token": TOKEN}

    monkeypatch.setattr(auth, "password_login", fake_login)
    monkeypatch.setattr(core.getpass, "getpass", lambda prompt="": "pw")

    with pytest.raises(SystemExit) as exc:
        run(core.cmd_auth_password(ns(user=USER, tenant=None, mfa="auto")))

    assert exc.value.code == 1
    assert "no refresh token returned" in capsys.readouterr().err


def test_cmd_auth_password_runtime_error(run, ns, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture) -> None:
    async def fake_login(user, password, mfa, tenant):
        raise RuntimeError("denied by tenant")

    monkeypatch.setattr(auth, "password_login", fake_login)
    monkeypatch.setattr(core.getpass, "getpass", lambda prompt="": "pw")

    with pytest.raises(SystemExit) as exc:
        run(core.cmd_auth_password(ns(user=USER, tenant=None, mfa="auto")))

    assert exc.value.code == 1
    assert "error: denied by tenant" in capsys.readouterr().err


def test_cmd_auth_status_reports_state(run, ns, capsys: pytest.CaptureFixture) -> None:
    write_state()

    run(core.cmd_auth_status(ns()))

    out = capsys.readouterr().out
    assert f"user:   {USER}" in out
    assert f"tenant: {TENANT}" in out
    assert "rt:     present (d3590ed6..)" in out


def test_cmd_auth_status_env_and_unset(run, ns, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture) -> None:
    write_state(tenant=None)
    monkeypatch.setenv(core.TENANT_ENV, "contoso.onmicrosoft.com")

    run(core.cmd_auth_status(ns()))
    assert "tenant: contoso.onmicrosoft.com (env)" in capsys.readouterr().out

    monkeypatch.delenv(core.TENANT_ENV)
    run(core.cmd_auth_status(ns()))
    assert "tenant: unset" in capsys.readouterr().out


def test_cmd_auth_status_missing_rt(run, ns, capsys: pytest.CaptureFixture) -> None:
    write_state(rt=None)

    run(core.cmd_auth_status(ns()))

    assert "rt:     MISSING" in capsys.readouterr().out


def test_cmd_auth_status_no_state(run, ns, capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        run(core.cmd_auth_status(ns()))

    assert exc.value.code == 1
    assert "no auth state" in capsys.readouterr().err
