from collections.abc import Awaitable, Callable
from typing import Any, Self, TypeVar

from .calendar import calendars, event_page, resolve_calendar, resolve_event
from .core import UA, graph, graph_all, load_auth
from .meetings import (
    calls,
    meetings,
    recording_rows,
    resolve_call,
    resolve_meeting,
    transcript_result,
)
from .storage import personal_drive, resolve_drive, resolve_target
from .teams import conversation_pages, read_messages, resolve_conversation
from .transport import Transport, use_transport

T = TypeVar("T")


class TeamsClient:
    def __init__(self, auth: dict[str, Any] | None = None,
                 transport: Transport | None = None) -> None:
        self._auth = auth or load_auth()
        self._transport = transport or Transport(UA)
        self._closed = False

    @property
    def auth(self) -> dict[str, Any]:
        return self._auth

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._transport.aclose()

    async def _run(self, operation: Callable[[], Awaitable[T]]) -> T:
        if self._closed:
            raise RuntimeError("client is closed")
        with use_transport(self._transport):
            return await operation()

    async def graph(self, path: str) -> dict[str, Any]:
        return await self._run(lambda: graph(self._auth, path))

    async def graph_all(self, path: str, limit: int | None = None) -> list[dict[str, Any]]:
        return await self._run(lambda: graph_all(self._auth, path, limit))

    async def conversations(self, limit: int | None = None) -> list[dict[str, Any]]:
        return await self._run(lambda: conversation_pages(self._auth, limit))

    async def messages(self, conversation: str, limit: int = 50) -> list[dict[str, Any]]:
        async def operation() -> list[dict[str, Any]]:
            resolved = await resolve_conversation(self._auth, conversation)
            return await read_messages(self._auth, str(resolved["id"]), limit)

        return await self._run(operation)

    async def calendars(self) -> list[dict[str, Any]]:
        return await self._run(lambda: calendars(self._auth))

    async def events(self, calendar: str | None = None, past: int = 0,
                     days: int = 7, limit: int | None = None) -> list[dict[str, Any]]:
        async def operation() -> list[dict[str, Any]]:
            resolved = await resolve_calendar(self._auth, calendar) if calendar else None
            return await event_page(self._auth, resolved, past, days, limit)

        return await self._run(operation)

    async def event(self, selector: str, calendar: str | None = None,
                    past: int = 365, days: int = 365) -> dict[str, Any]:
        async def operation() -> dict[str, Any]:
            resolved = await resolve_calendar(self._auth, calendar) if calendar else None
            return await resolve_event(self._auth, selector, resolved)

        return await self._run(operation)

    async def meetings(self, past: int = 0, days: int = 7,
                       limit: int | None = None) -> list[dict[str, Any]]:
        return await self._run(lambda: meetings(self._auth, past, days, limit))

    async def meeting(self, selector: str) -> dict[str, Any]:
        return await self._run(lambda: resolve_meeting(self._auth, selector))

    async def transcript(self, selector: str) -> dict[str, Any]:
        async def operation() -> dict[str, Any]:
            meeting = await resolve_meeting(self._auth, selector)
            return await transcript_result(self._auth, meeting)

        return await self._run(operation)

    async def recordings(self, selector: str, limit: int = 500) -> list[dict[str, Any]]:
        async def operation() -> list[dict[str, Any]]:
            meeting = await resolve_meeting(self._auth, selector)
            thread_id = str(meeting.get("threadId") or "")
            if not thread_id:
                return []
            return await recording_rows(self._auth, thread_id, limit)

        return await self._run(operation)

    async def calls(self, limit: int | None = None) -> list[dict[str, Any]]:
        return await self._run(lambda: calls(self._auth, limit))

    async def call(self, selector: str) -> dict[str, Any]:
        return await self._run(lambda: resolve_call(self._auth, selector))

    async def drive(self, team: str | None = None, drive: str | None = None) -> Any:
        async def operation() -> Any:
            if team or drive:
                return await resolve_drive(self._auth, team, drive)
            return await personal_drive(self._auth)

        return await self._run(operation)

    async def item(self, target: str, team: str | None = None,
                   drive: str | None = None, item_id: str | None = None) -> Any:
        async def operation() -> Any:
            if team or drive:
                resolved_drive = await resolve_drive(self._auth, team, drive)
            else:
                resolved_drive = await personal_drive(self._auth)
            return await resolve_target(self._auth, resolved_drive, target, item_id)

        return await self._run(operation)
