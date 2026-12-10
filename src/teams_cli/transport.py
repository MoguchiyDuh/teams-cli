from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

import httpx

TIMEOUT = 90.0


class Transport:
    def __init__(self, user_agent: str,
                 mock: httpx.AsyncBaseTransport | None = None) -> None:
        self._user_agent = user_agent
        self._client = httpx.AsyncClient(
            headers={"User-Agent": user_agent},
            timeout=TIMEOUT,
            follow_redirects=True,
            transport=mock,
        )
        self._direct = httpx.AsyncClient(
            headers={"User-Agent": user_agent},
            timeout=TIMEOUT,
            follow_redirects=False,
            transport=mock,
        )
        self._closed = False

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    async def request(self, method: str, url: str, *,
                      headers: dict[str, str] | None = None,
                      content: bytes | None = None,
                      follow_redirects: bool = True) -> httpx.Response:
        client = self._client if follow_redirects else self._direct
        return await client.request(method, url, headers=headers, content=content)

    @asynccontextmanager
    async def stream(self, url: str,
                     headers: dict[str, str] | None = None) -> AsyncIterator[httpx.Response]:
        async with self._direct.stream("GET", url, headers=headers) as response:
            yield response

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._client.aclose()
        await self._direct.aclose()


_transport: Transport | None = None
_active_transport: ContextVar[Transport | None] = ContextVar(
    "teams_cli_transport",
    default=None,
)


def transport() -> Transport:
    active = _active_transport.get()
    if active is not None:
        return active
    global _transport
    if _transport is None:
        from .core import UA

        _transport = Transport(UA)
    return _transport


@contextmanager
def use_transport(value: Transport) -> Iterator[None]:
    token = _active_transport.set(value)
    try:
        yield
    finally:
        _active_transport.reset(token)


async def close_transport() -> None:
    global _transport
    if _transport is not None:
        await _transport.aclose()
        _transport = None
