import argparse
import asyncio
import base64
import json
import time
from typing import Any

import httpx
import pytest

from teams_cli import core
from teams_cli.core import (
    SCOPE_CSA,
    SCOPE_EDU,
    SCOPE_GRAPH,
    SCOPE_IC3,
    SCOPE_SPACES,
    SCOPE_SUBSTRATE,
    UA,
)
from teams_cli.transport import Transport, use_transport

TENANT = "11111111-1111-1111-1111-111111111111"
OID = "22222222-2222-2222-2222-222222222222"
USER = "student@example.edu"


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def fake_jwt(claims: dict[str, Any]) -> str:
    payload = json.dumps(claims).encode()
    return f"{encode(b'{}')}.{encode(payload)}.{encode(b'signature')}"


class MockAPI:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: list[tuple[str, str, int, Any, str | None, dict[str, str]]] = []
        self.transport = Transport(UA, mock=httpx.MockTransport(self.handle))

    def route(self, method: str, path: str, *, status: int = 200, payload: Any = None,
              text: str | None = None, headers: dict[str, str] | None = None) -> "MockAPI":
        self.routes.append((method.upper(), path, status, payload, text, headers or {}))
        return self

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for method, needle, status, payload, text, headers in self.routes:
            if request.method == method and needle in path:
                if status in (204, 304):
                    return httpx.Response(status, headers=headers)
                if text is not None:
                    return httpx.Response(status, text=text, headers=headers)
                return httpx.Response(status, json=payload, headers=headers)
        return httpx.Response(404, json={"error": {
            "code": "notFound",
            "message": f"no route for {request.method} {path}",
        }})

    def calls(self, needle: str = "") -> list[httpx.Request]:
        return [request for request in self.requests if needle in str(request.url)]

    def last(self, needle: str = "") -> httpx.Request:
        matches = self.calls(needle)
        assert matches, f"no request matched {needle!r}; saw {[str(r.url) for r in self.requests]}"
        return matches[-1]


class Harness:
    def __init__(self) -> None:
        self.api = MockAPI()
        self.loop = asyncio.new_event_loop()

    def run(self, coroutine: Any) -> Any:
        with use_transport(self.api.transport):
            return self.loop.run_until_complete(coroutine)

    def close(self) -> None:
        self.loop.run_until_complete(self.api.transport.aclose())
        self.loop.close()


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.delenv(core.TENANT_ENV, raising=False)


@pytest.fixture
def harness() -> Any:
    value = Harness()
    yield value
    value.close()


@pytest.fixture
def api(harness: Harness) -> MockAPI:
    return harness.api


@pytest.fixture
def run(harness: Harness) -> Any:
    return harness.run


@pytest.fixture
def auth() -> dict[str, Any]:
    expires = int(time.time()) + 3600
    token = fake_jwt({
        "exp": expires,
        "tid": TENANT,
        "oid": OID,
        "upn": USER,
        "tenant_region_scope": "EU",
    })
    scopes = {
        "graph": SCOPE_GRAPH,
        "ic3": SCOPE_IC3,
        "csa": SCOPE_CSA,
        "substrate": SCOPE_SUBSTRATE,
        "spaces": SCOPE_SPACES,
        "edu": SCOPE_EDU,
    }
    return {
        "rt": "refresh-token",
        "rt_client": core.LOGIN_CLIENT,
        "tenant": TENANT,
        "user": USER,
        "oid": OID,
        "tokens": {
            name: {"token": token, "exp": expires, "scope": scope}
            for name, scope in scopes.items()
        },
        "xms": {"region": "emea", "partition": "emea03", "session_id": "session"},
    }


@pytest.fixture
def ns() -> Any:
    def build(**values: Any) -> argparse.Namespace:
        return argparse.Namespace(**values)

    return build


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "live: requires a live tenant")
