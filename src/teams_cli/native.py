import asyncio
import json
import os
import sys
import tempfile
import time
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Self

from .core import (
    SCOPE_GRAPH,
    SCOPE_IC3,
    SCOPE_SPACES,
    http_full,
    jwt_claims,
    token,
)

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / "native"
BINARY = NATIVE / "target/release/teams-call"
PROTOCOL = 1
MAX_LINE = 1024 * 1024
DEFAULT_TIMEOUT = 30.0
JOIN_TIMEOUT = 180.0
EVENT_BACKLOG = 256


class SidecarError(RuntimeError):
    def __init__(self, message: str, code: str = "sidecar", action: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.action = action


async def authsvc(a: dict[str, Any]) -> dict[str, Any]:
    spaces = await token(a, "spaces", SCOPE_SPACES)
    status, _, raw = await http_full(
        "https://authsvc.teams.microsoft.com/v1.0/authz",
        {"Authorization": f"Bearer {spaces}", "Content-Type": "application/json"},
        b"{}",
        "POST",
    )
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"calling authorization returned HTTP {status}") from error
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"calling authorization failed: HTTP {status}")
    return body


def stored_token(value: str) -> str:
    expires = jwt_claims(value).get("exp")
    suffix = f", expires_at = {int(expires)}" if isinstance(expires, (int, float)) else ""
    return f"{{ token = {json.dumps(value)}{suffix} }}"


async def call_config(a: dict[str, Any]) -> str:
    spaces = await token(a, "spaces", SCOPE_SPACES)
    ic3 = await token(a, "ic3", SCOPE_IC3)
    graph = await token(a, "graph", SCOPE_GRAPH)
    auth = await authsvc(a)
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    skype = tokens.get("skypeToken")
    regions = auth.get("regionGtms")
    if not isinstance(skype, str) or not skype or not isinstance(regions, dict):
        raise RuntimeError("calling authorization omitted Skype token or region endpoints")
    tenant = str(jwt_claims(spaces).get("tid") or a.get("tid") or "")
    if not tenant:
        raise RuntimeError("calling authorization has no tenant")
    expires_in = tokens.get("expiresIn")
    skype_expiry = int(time.time() + int(expires_in or 86400))
    lines = [
        f"access_token = {stored_token(spaces)}",
        f"tenant_id = {json.dumps(tenant)}",
        f"skype_token = {{ token = {json.dumps(skype)}, expires_at = {skype_expiry} }}",
        f"graph_token = {stored_token(graph)}",
        f"ic3_token = {stored_token(ic3)}",
        f"region_gtms = {json.dumps(json.dumps(regions, separators=(',', ':')))}",
    ]
    partition = auth.get("partition")
    region = auth.get("region")
    if isinstance(partition, str) and partition:
        lines.append(f"teams_partition = {json.dumps(partition)}")
    if isinstance(region, str) and region:
        lines.append(f"teams_region = {json.dumps(region)}")
    return "\n".join(lines) + "\n"


def join_coordinates(join_url: str, thread_id: str, video: bool) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(join_url)
    path = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
    message_id: str | None = None
    if "meetup-join" in path:
        index = path.index("meetup-join")
        if len(path) > index + 1:
            thread_id = path[index + 1]
        if len(path) > index + 2:
            message_id = path[index + 2]
    query = urllib.parse.parse_qs(parsed.query)
    context: dict[str, Any] = {}
    raw_context = query.get("context", [""])[0]
    if raw_context:
        try:
            loaded = json.loads(raw_context)
        except json.JSONDecodeError:
            loaded = None
        context = loaded if isinstance(loaded, dict) else {}
    return {
        "thread_id": thread_id,
        "message_id": message_id,
        "organizer_oid": context.get("Oid") or context.get("oid"),
        "tenant_id": context.get("Tid") or context.get("tid"),
        "video": video,
    }


async def build_native() -> None:
    process = await asyncio.create_subprocess_exec(
        "cargo", "build", "--release", "--manifest-path", str(NATIVE / "Cargo.toml"),
        cwd=str(NATIVE),
    )
    if await process.wait() != 0:
        raise RuntimeError("native call client build failed")


class SidecarSession:
    def __init__(self, binary: Path, config_dir: Path, *,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self._binary = Path(binary)
        self._config_dir = Path(config_dir)
        self._timeout = timeout
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=EVENT_BACKLOG)
        self._closed = False
        self._next_id = 0
        self._failure: SidecarError | None = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._process is not None:
            raise SidecarError("sidecar already started", code="state")
        env = {**os.environ, "OST_CONFIG_DIR": str(self._config_dir)}
        self._process = await asyncio.create_subprocess_exec(
            str(self._binary), "serve",
            cwd=str(NATIVE),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=MAX_LINE + 2,
        )
        self._reader = asyncio.create_task(self._read_loop())

    async def request(self, action: str, params: dict[str, Any] | None = None,
                      timeout: float | None = None) -> dict[str, Any]:
        if self._process is None or self._process.returncode is not None:
            raise SidecarError("sidecar is not running", code="state", action=action)
        if self._failure is not None:
            raise self._failure
        self._next_id += 1
        request_id = self._next_id
        payload = {"v": PROTOCOL, "id": request_id, "action": action}
        if params:
            payload["params"] = params
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._write(payload, action)
        try:
            return await asyncio.wait_for(future, timeout or self._timeout)
        except TimeoutError as error:
            raise SidecarError(f"{action} timed out", code="timeout", action=action) from error
        finally:
            self._pending.pop(request_id, None)

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            if self._failure is not None and self._events.empty():
                raise self._failure
            try:
                item = await asyncio.wait_for(self._events.get(), 0.5)
            except TimeoutError:
                if self._process is not None and self._process.returncode is not None:
                    if self._failure is not None:
                        raise self._failure
                    return
                continue
            if item.get("event") == "__eof__":
                return
            yield item

    async def close(self, grace: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        process = self._process
        if process is None:
            return
        if process.returncode is None:
            try:
                await asyncio.wait_for(self.request("shutdown", timeout=2.0), 3.0)
            except (SidecarError, TimeoutError):
                pass
        if self._reader is not None:
            try:
                await asyncio.wait_for(process.wait(), grace)
            except TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), grace)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        self._fail_pending(SidecarError("sidecar closed", code="closed"))

    def _fail_pending(self, error: SidecarError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _write(self, payload: dict[str, Any], action: str) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise SidecarError("sidecar stdin is closed", code="state", action=action)
        line = json.dumps(payload, separators=(",", ":")).encode() + b"\n"
        if len(line) > MAX_LINE:
            raise SidecarError("request exceeds the sidecar limit", code="limit", action=action)
        process.stdin.write(line)
        try:
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as error:
            raise SidecarError("sidecar stdin closed", code="closed", action=action) from error

    async def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                if len(line) > MAX_LINE + 1:
                    self._failure = SidecarError(
                        "sidecar response exceeds the line limit", code="limit")
                    self._fail_pending(self._failure)
                    break
                self._handle_line(line)
        except asyncio.CancelledError:
            raise
        except ValueError:
            self._failure = SidecarError(
                "sidecar response exceeds the line limit", code="limit")
            self._fail_pending(self._failure)
        except (OSError, RuntimeError) as error:
            self._failure = SidecarError(
                f"sidecar transport failed: {type(error).__name__}", code="transport")
            self._fail_pending(self._failure)
        finally:
            if self._process is not None:
                await self._process.wait()
            if self._failure is None:
                self._failure = SidecarError(
                    f"sidecar exited with status {self._exit_status()}", code="exit")
            self._fail_pending(self._failure)
            self._push_event({"event": "__eof__", "data": {}})

    def _exit_status(self) -> int | None:
        return self._process.returncode if self._process is not None else None

    def _handle_line(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            self._failure = SidecarError("sidecar sent malformed json", code="protocol")
            self._fail_pending(self._failure)
            return
        if not isinstance(message, dict) or message.get("v") != PROTOCOL:
            self._failure = SidecarError("sidecar protocol mismatch", code="protocol")
            self._fail_pending(self._failure)
            return
        if "event" in message:
            data = message.get("data")
            self._push_event({"event": message.get("event"), "data": data if isinstance(data, dict) else {}})
            return
        request_id = message.get("id")
        if not isinstance(request_id, int):
            self._failure = SidecarError("sidecar reply has no id", code="protocol")
            self._fail_pending(self._failure)
            return
        future = self._pending.pop(request_id, None)
        if future is None or future.done():
            return
        if message.get("ok") is True:
            data = message.get("data")
            future.set_result(data if isinstance(data, dict) else {})
            return
        error = message.get("error") if isinstance(message.get("error"), dict) else {}
        future.set_exception(SidecarError(
            str(error.get("message") or "sidecar request failed"),
            code=str(error.get("code") or "sidecar"),
        ))

    def _push_event(self, event: dict[str, Any]) -> None:
        try:
            self._events.put_nowait(event)
        except asyncio.QueueFull:
            try:
                self._events.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._events.put_nowait(event)
            except asyncio.QueueFull:
                pass


def describe_event(event: dict[str, Any]) -> str:
    name = str(event.get("event") or "")
    data = event.get("data") or {}
    if name == "state":
        detail = data.get("detail") or ""
        return f"{data.get('state', '')} {detail}".strip()
    if name == "ended":
        return f"ended ({data.get('reason', '')})"
    if name == "lobby":
        return f"lobby: {len(data.get('participants') or [])} waiting"
    if name == "roster":
        return f"roster: {len(data.get('participants') or [])} participants"
    if name == "error":
        return f"error: {data.get('message', '')}"
    if name == "log":
        return str(data.get("message", ""))
    if name in ("mute", "camera", "chat"):
        return f"{name} update"
    return name


async def launch_call(a: dict[str, Any], request: dict[str, Any],
                      timeout: float = JOIN_TIMEOUT) -> int:
    if os.name != "posix" or not sys_platform_linux():
        raise RuntimeError("live meetings are available on Linux only")
    if not BINARY.exists():
        await build_native()
    base = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else None
    with tempfile.TemporaryDirectory(prefix="teams-cli-call-", dir=base) as directory:
        config = Path(directory) / "config.toml"
        config.write_text(await call_config(a))
        config.chmod(0o600)
        async with SidecarSession(BINARY, Path(directory)) as session:
            join = asyncio.create_task(session.request("join", request, timeout=timeout))
            try:
                async for event in session.events():
                    if event.get("event") == "__eof__":
                        break
                    line = describe_event(event)
                    if line:
                        print(line, file=sys.stderr, flush=True)
                    if event.get("event") == "ended":
                        break
            finally:
                try:
                    reply = await join
                except SidecarError as error:
                    raise RuntimeError(f"meeting join failed: {error}") from error
                if not reply.get("accepted"):
                    raise RuntimeError(str(reply.get("rejection") or "meeting join was rejected"))
        return 0


def sys_platform_linux() -> bool:
    return os.uname().sysname == "Linux" if hasattr(os, "uname") else False
