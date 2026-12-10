import argparse
import asyncio
import base64
import binascii
import getpass
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import httpx

from .transport import TIMEOUT, close_transport, transport

STATE_DIR = Path.home() / ".local/share/teams-cli"
AUTH_FILE = STATE_DIR / "auth.json"

TENANT_ENV = "TEAMS_TENANT"
TENANT_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
LOGIN_CLIENT = "d3590ed6-52b3-4102-aeff-aad2292ab01c"
ALT_CLIENT = "1fec8e78-bce4-4aaf-ab1b-5451cc387264"
BRK_CLIENT = "5e3ce6c0-2b1f-4285-8d4b-75ee78787346"
HAR_CLIENT = "08e18876-6177-487e-b8b5-cf950c1e598c"

SCOPE_GRAPH = "https://graph.microsoft.com/.default offline_access"
SCOPE_IC3 = "https://ic3.teams.office.com/.default offline_access"
SCOPE_CSA = "https://chatsvcagg.teams.microsoft.com/.default offline_access"
SCOPE_SUBSTRATE = "https://substrate.office.com/SubstrateSearch-Internal.ReadWrite offline_access"
SCOPE_SPACES = "https://api.spaces.skype.com/.default offline_access"
SCOPE_EDU = "8f348934-64be-4bb2-bc16-c54c96789f43/.default offline_access"
LOGIN_SCOPE = f"{SCOPE_GRAPH} openid profile"

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TEAMS_BASE = "https://teams.cloud.microsoft"
SUBSTRATE_BASE = "https://substrate.office.com"
EDU_BASE = "https://assignments.edu.cloud.microsoft/api/v1.0/edu"
NOTIFICATIONS_ID = "48:notifications"
REGION_CLAIMS = {"EU": "emea", "NA": "amer", "AS": "apac", "OC": "apac", "AF": "emea", "LA": "amer"}
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:156.0) Gecko/20100101 Firefox/156.0"
TRANSFER_SUFFIXES = ("sharepoint.com", "sharepointonline.com", "onedrive.com", "1drv.com",
                     "microsoft.com", "office.com")
SMALL_UPLOAD_LIMIT = 4 * 1024 * 1024
UPLOAD_ALIGN = 320 * 1024
UPLOAD_CHUNK = 10 * 1024 * 1024
UPLOAD_CHUNK_MAX = 60 * 1024 * 1024
RECURSIVE_LIMIT = 1000
MAX_TRAVERSE_FOLDERS = 5000
MAX_WRITE_REQUEST = 4 * 1024 * 1024
MAX_SIMPLE_ATTACHMENT = 3 * 1024 * 1024
CONFLICT_BEHAVIORS = ("fail", "replace", "rename")
JOIN_HOSTS = ("teams.microsoft.com", "teams.cloud.microsoft", "teams.live.com")
AMS_SUFFIX = ".asyncgw.teams.microsoft.com"
MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9_=+-]{40,}")
RETRY_ATTEMPTS = 4

_TOKEN_LOCK = asyncio.Lock()


def load_auth() -> dict[str, Any]:
    if not AUTH_FILE.exists():
        die("no auth state — run: teams auth login")
    state = json.loads(AUTH_FILE.read_text())
    state["tokens"] = {}
    return state


def save_auth(a: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = {key: value for key, value in a.items() if key != "tokens"}
    state["tokens"] = {}
    temp = AUTH_FILE.with_name(f".{AUTH_FILE.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=1)
        os.replace(temp, AUTH_FILE)
        AUTH_FILE.chmod(0o600)
    finally:
        temp.unlink(missing_ok=True)


def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def jwt_claims(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("malformed jwt")
    p = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(p))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("malformed jwt") from error
    if not isinstance(claims, dict):
        raise TypeError("malformed jwt")
    return claims


async def http_full(url: str, headers: dict[str, str] | None = None, data: bytes | None = None,
                    method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    last: Exception | None = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            response = await transport().request(method, url, headers=h, content=data)
        except (httpx.TransportError, httpx.TimeoutException) as error:
            last = error
            await asyncio.sleep(2 * (attempt + 1))
            continue
        return response.status_code, dict(response.headers), response.content
    die(f"network error after retries: {last}")


async def http(url: str, headers: dict[str, str] | None = None, data: bytes | None = None,
               method: str = "GET") -> tuple[int, bytes]:
    st, _, body = await http_full(url, headers, data, method)
    return st, body


async def get_json(url: str, headers: dict[str, str] | None = None,
                   scope: str | None = None) -> dict[str, Any]:
    st, body = await http(url, headers)
    if st == 403 and scope is not None:
        die(f"left class or no access: {scope} (403)")
    try:
        j = json.loads(body)
    except json.JSONDecodeError:
        die(f"non-json response {st} from {urllib.parse.urlsplit(url).hostname or '?'}")
    if st >= 400:
        err = j.get("error", {}) if isinstance(j, dict) else {}
        if isinstance(err, dict):
            detail = f"{err.get('code', '')}: {str(err.get('message', j))[:200]}"
        else:
            detail = str(err)[:200]
        die(f"{st} {detail}")
    return j


MICROSOFT_SUFFIXES = ("microsoft.com", "office.com", "office365.com", "cloud.microsoft",
                      "sharepoint.com")


def trusted_link(url: str, origin: str) -> str:
    try:
        u = urllib.parse.urlsplit(url)
        o = urllib.parse.urlsplit(origin)
    except ValueError:
        die("untrusted paging link: malformed url")
    if u.scheme != "https" or u.username is not None or u.password is not None:
        die(f"untrusted paging link: {u.scheme}://{u.hostname or '?'}")
    host = (u.hostname or "").lower()
    try:
        port = u.port
    except ValueError:
        die(f"untrusted paging link: malformed port on {host or '?'}")
    if port not in (None, 443):
        die(f"untrusted paging link port: {port}")
    if host != (o.hostname or "").lower():
        die(f"paging link crosses service: {host or '?'} != {(o.hostname or '?').lower()}")
    if not any(host == s or host.endswith("." + s) for s in MICROSOFT_SUFFIXES):
        die(f"paging link outside Microsoft service: {host or '?'}")
    return url


def trusted_service_link(url: str, origin: str, path_prefix: str) -> str:
    checked = trusted_link(url, origin)
    path = urllib.parse.unquote(urllib.parse.urlsplit(checked).path)
    if any(part in (".", "..") for part in path.split("/")):
        die("untrusted paging link path")
    if not path.startswith(path_prefix):
        die("untrusted paging link path")
    return checked


def transfer_link(url: str, expected_host: str | None = None) -> str:
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        die("untrusted transfer link: malformed url")
    if u.scheme != "https" or u.username is not None or u.password is not None:
        die(f"untrusted transfer link: {u.scheme}://{u.hostname or '?'}")
    host = (u.hostname or "").lower()
    if not host:
        die("untrusted transfer link: no host")
    try:
        port = u.port
    except ValueError:
        die(f"untrusted transfer link: malformed port on {host}")
    if port not in (None, 443):
        die(f"untrusted transfer link port: {port}")
    if not any(host == s or host.endswith("." + s) for s in TRANSFER_SUFFIXES):
        die(f"untrusted transfer host: {host}")
    if expected_host is not None and host != expected_host.lower():
        die(f"transfer host changed: {host}")
    path = urllib.parse.unquote(u.path)
    if "\x00" in path or any(part == ".." for part in path.split("/")):
        die("untrusted transfer link path")
    return url


async def transfer_http(url: str, method: str = "GET", data: bytes | None = None,
                        headers: dict[str, str] | None = None
                        ) -> tuple[int, dict[str, str], bytes]:
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    last: Exception | None = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            response = await transport().request(
                method, url, headers=h, content=data, follow_redirects=False,
            )
        except (httpx.TransportError, httpx.TimeoutException) as error:
            last = error
            await asyncio.sleep(2 * (attempt + 1))
            continue
        return response.status_code, dict(response.headers), response.content
    die(f"transfer network error after retries: {type(last).__name__}")


async def save_stream(r: httpx.Response, out: Path,
                      expected: int | None = None) -> tuple[int, int, str]:
    dest = Path(out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex}.part")
    hasher = hashlib.sha256()
    total = 0
    status = r.status_code
    try:
        with tmp.open("wb") as f:
            async for chunk in r.aiter_bytes(65536):
                f.write(chunk)
                hasher.update(chunk)
                total += len(chunk)
        if expected is not None and total != expected:
            die(f"download size mismatch: got {total}, expected {expected}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return status, total, hasher.hexdigest()


async def stream_to(url: str, out: Path, expected: int | None = None) -> tuple[int, int, str]:
    url = transfer_link(url)
    dest = Path(out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = url
        for _ in range(10):
            async with transport().stream(current) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        die("download redirect has no location")
                    current = transfer_link(urllib.parse.urljoin(current, location))
                    continue
                if response.status_code >= 400:
                    die(f"download failed: {response.status_code}")
                return await save_stream(response, dest, expected)
        die("download failed: too many redirects")
    except (httpx.TransportError, httpx.TimeoutException) as error:
        die(f"download failed: {type(error).__name__}")


async def fetch_to(url: str, out: Path, headers: dict[str, str] | None = None,
                   expected: int | None = None,
                   failure: str = "download") -> tuple[int, int, str]:
    dest = Path(out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with transport().stream(url, headers) as response:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    die(f"{failure} redirect has no location")
                return await stream_to(transfer_link(location), dest, expected)
            if response.status_code >= 400:
                die(f"{failure} failed: {response.status_code}")
            return await save_stream(response, dest, expected)
    except (httpx.TransportError, httpx.TimeoutException) as error:
        die(f"{failure} failed: {type(error).__name__}")


def quote_segment(value: str) -> str:
    return urllib.parse.quote(value, safe="!")


def local_download_name(name: str) -> str:
    base = Path(name.replace("\\", "_")).name
    return base if base not in ("", ".", "..") else "download"


def limit_value(value: int | None) -> int | None:
    if value is not None and value < 1:
        die("limit must be positive")
    return value


async def discover_tenant(value: str) -> str:
    value = value.strip().lower()
    if not value or "/" in value or "@" in value:
        die(f"invalid tenant or domain: {value or '?'}")
    if TENANT_RE.fullmatch(value):
        return value
    url = ("https://login.microsoftonline.com/"
           f"{urllib.parse.quote(value, safe='')}/.well-known/openid-configuration")
    response = await transport().request("GET", url, headers={"User-Agent": UA})
    if response.status_code != 200:
        die(f"tenant discovery failed for {value}: HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        die(f"tenant discovery failed for {value}: non-json response")
    issuer = str(body.get("issuer") or "") if isinstance(body, dict) else ""
    match = re.search(r"/([0-9a-fA-F-]{36})(?:/v2\.0)?/?$", issuer)
    if not match or not TENANT_RE.fullmatch(match.group(1)):
        die(f"tenant discovery failed for {value}: no tenant in issuer")
    return match.group(1)


async def resolve_tenant(value: str | None = None) -> str:
    override = (value or "").strip() or os.environ.get(TENANT_ENV, "").strip()
    if not override:
        die(f"no tenant: pass --tenant, set {TENANT_ENV}, or sign in with a full email address")
    return await discover_tenant(override)


async def tenant_id(a: dict[str, Any]) -> str:
    override = os.environ.get(TENANT_ENV, "").strip()
    if override:
        return await discover_tenant(override)
    saved = str(a.get("tenant") or "")
    if TENANT_RE.fullmatch(saved):
        return saved
    user = str(a.get("user") or "")
    domain = user.rsplit("@", 1)[1] if "@" in user else ""
    tenant = await resolve_tenant(domain or None)
    a["tenant"] = tenant
    return tenant


def tenant_region(a: dict[str, Any]) -> str:
    saved = a.get("xms", {}).get("region")
    if isinstance(saved, str) and saved:
        return saved
    for name in ("graph", "outlook"):
        cached = a.get("tokens", {}).get(name) or {}
        tok = cached.get("token")
        if not isinstance(tok, str):
            continue
        try:
            claims = jwt_claims(tok)
        except (IndexError, ValueError):
            continue
        scope = claims.get("tenant_region_scope")
        if isinstance(scope, str) and scope in REGION_CLAIMS:
            return REGION_CLAIMS[scope]
    return "emea"


def teams_headers(a: dict[str, Any], tok: str) -> dict[str, str]:
    x = a.get("xms", {})
    return {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "x-ms-client-type": "cdlworker",
        "x-ms-client-version": "1415/26081319321",
        "x-ms-object-id": a.get("oid", ""),
        "x-ms-partition": x.get("partition", "emea03"),
        "x-ms-region": x.get("region") or tenant_region(a),
        "x-ms-session-id": x.get("session_id", str(uuid.uuid4())),
        "x-ms-request-id": str(uuid.uuid4()),
        "x-ms-user-type": "real-user",
        "Referer": "https://teams.cloud.microsoft/v2/worker/precompiled-web-worker",
    }


async def api_request(a: dict[str, Any], name: str, scope: str, url: str, method: str = "GET",
                      payload: Any = None, ok: tuple[int, ...] | None = None
                      ) -> tuple[int, dict[str, str], Any]:
    headers = teams_headers(a, await token(a, name, scope))
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    st, rh, body = await http_full(url, headers, data, method)
    parsed: Any = None
    if body:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            if st < 400:
                die(f"non-json response {st} from {urllib.parse.urlsplit(url).hostname or '?'}")
    allowed = ok if ok is not None else (200, 201, 202, 204)
    if st not in allowed:
        detail = ""
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                detail = f" {err.get('code', '')}: {str(err.get('message', ''))[:200]}"
            else:
                detail = f" {str(parsed.get('message') or parsed.get('error') or '')[:200]}"
        die(f"{name} request failed: {st}{detail}")
    return st, rh, parsed


async def get_collection(url: str, headers: dict[str, str] | None = None,
                         limit: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_url: str | None = url
    while next_url:
        if next_url != url:
            next_url = trusted_link(next_url, url)
        if next_url in seen:
            die("paging loop detected")
        seen.add(next_url)
        body = await get_json(next_url, headers)
        page = body.get("value", [])
        if not isinstance(page, list):
            die(f"unexpected collection shape from {urllib.parse.urlsplit(next_url).hostname or '?'}")
        rows.extend(x for x in page if isinstance(x, dict))
        if limit is not None and len(rows) >= limit:
            return rows[:limit]
        link = body.get("@odata.nextLink") or body.get("odata.nextLink")
        next_url = link if isinstance(link, str) and link else None
    return rows


def token_url(client: str, brokered: bool, tenant: str) -> str:
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    if brokered:
        url += (f"?client_id={client}&brk_client_id={BRK_CLIENT}"
                f"&brk_redirect_uri=https%3A%2F%2Fteams.cloud.microsoft%2Fv2%2Fauthv2")
    return url


async def redeem(a: dict[str, Any], client: str, scope: str, brokered: bool) -> dict[str, Any]:
    body = urllib.parse.urlencode({
        "client_id": client,
        "grant_type": "refresh_token",
        "scope": scope,
        "refresh_token": a["rt"],
        "client_info": "1",
        "x-client-SKU": "msal.js.browser",
        "x-client-VER": "5.6.3",
        **({"brk_client_id": BRK_CLIENT} if brokered else {}),
    }).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if brokered:
        headers["Origin"] = "https://teams.cloud.microsoft"
    st, resp = await http(token_url(client, brokered, await tenant_id(a)), headers, body, "POST")
    try:
        parsed = json.loads(resp)
    except json.JSONDecodeError:
        die(f"token endpoint returned non-json response {st}")
    if not isinstance(parsed, dict):
        die(f"token endpoint returned an unexpected shape {st}")
    return parsed


async def mint(a: dict[str, Any], scope: str) -> dict[str, Any]:
    if not a.get("rt"):
        die("no refresh token — run: teams auth login")
    client = a.get("rt_client", LOGIN_CLIENT)
    brokered = client == HAR_CLIENT
    chatsvc_like = "ic3.teams.office.com" in scope or "8f348934" in scope
    order = [ALT_CLIENT, client] if chatsvc_like else [client, ALT_CLIENT]
    j: dict[str, Any] = {}
    for cl in dict.fromkeys(order):
        j = await redeem(a, cl, scope, brokered)
        if "access_token" in j:
            a["rt"] = j.get("refresh_token", a["rt"])
            a["rt_client"] = cl
            break
        if "700007" not in str(j.get("error_description", "")):
            die(f"mint failed: {j.get('error')}: {str(j.get('error_description'))[:200]}")
    else:
        die(f"mint failed: {j.get('error')}: {str(j.get('error_description'))[:200]}")
    try:
        claims = jwt_claims(j["access_token"])
    except ValueError:
        die("token endpoint returned a malformed access token")
    return {"token": j["access_token"], "exp": claims.get("exp", 0), "scope": scope}


async def token(a: dict[str, Any], name: str, scope: str) -> str:
    async with _TOKEN_LOCK:
        cached = a.get("tokens", {}).get(name)
        if cached and cached.get("exp", 0) > time.time() + 60 and cached.get("scope") == scope:
            return cached["token"]
        fresh = await mint(a, scope)
        a.setdefault("tokens", {})[name] = fresh
        save_auth(a)
        return fresh["token"]


async def graph(a: dict[str, Any], path: str) -> dict[str, Any]:
    t = await token(a, "graph", SCOPE_GRAPH)
    return await get_json(f"{GRAPH_BASE}{path}", {"Authorization": f"Bearer {t}"})


async def graph_all(a: dict[str, Any], path: str, limit: int | None = None) -> list[dict[str, Any]]:
    t = await token(a, "graph", SCOPE_GRAPH)
    return await get_collection(f"{GRAPH_BASE}{path}", {"Authorization": f"Bearer {t}"}, limit)


async def graph_page(a: dict[str, Any], path: str, limit: int | None = None,
                     headers: dict[str, str] | None = None) -> list[dict[str, Any]]:
    url = f"{GRAPH_BASE}{path}"
    base = {"Authorization": f"Bearer {await token(a, 'graph', SCOPE_GRAPH)}",
            "Accept": "application/json"}
    if headers:
        base.update(headers)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: str | None = url
    while current:
        if current != url:
            current = trusted_service_link(current, url, "/v1.0/")
        if current in seen:
            die("paging loop detected")
        seen.add(current)
        body = await get_json(current, base)
        page = body.get("value", [])
        if not isinstance(page, list):
            die("unexpected graph collection shape")
        rows.extend(x for x in page if isinstance(x, dict))
        if limit is not None and len(rows) >= limit:
            return rows[:limit]
        link = body.get("@odata.nextLink")
        current = link if isinstance(link, str) and link else None
    return rows


async def graph_fetch(a: dict[str, Any], path: str, method: str = "GET", payload: Any = None,
                      headers: dict[str, str] | None = None,
                      data: bytes | None = None) -> tuple[int, dict[str, str], Any]:
    h = {"Authorization": f"Bearer {await token(a, 'graph', SCOPE_GRAPH)}",
         "Accept": "application/json"}
    if headers:
        h.update(headers)
    body = data
    if payload is not None:
        h.setdefault("Content-Type", "application/json")
        body = json.dumps(payload).encode()
    st, rh, raw = await http_full(f"{GRAPH_BASE}{path}", h, body, method)
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
    return st, rh, parsed


def graph_detail(parsed: Any) -> str:
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            return f" {err.get('code', '')}: {str(err.get('message', ''))[:200]}"
        if parsed.get("message"):
            return f" {str(parsed.get('message'))[:200]}"
    return ""


async def graph_ok(a: dict[str, Any], path: str, method: str = "GET", payload: Any = None,
                   headers: dict[str, str] | None = None, data: bytes | None = None,
                   ok: tuple[int, ...] = (200, 201, 202, 204)) -> tuple[int, dict[str, str], Any]:
    st, rh, parsed = await graph_fetch(a, path, method, payload, headers, data)
    if st not in ok:
        die(f"storage request failed: {st}{graph_detail(parsed)}")
    return st, rh, parsed


async def chatsvc(a: dict[str, Any], url: str) -> dict[str, Any]:
    return await get_json(url, teams_headers(a, await token(a, "ic3", SCOPE_IC3)))


async def chatsvc_call(a: dict[str, Any], path: str, method: str = "GET", payload: Any = None,
                       ok: tuple[int, ...] | None = None) -> tuple[int, dict[str, str], Any]:
    url = f"{TEAMS_BASE}/api/chatsvc/{tenant_region(a)}/v1{path}"
    return await api_request(a, "ic3", SCOPE_IC3, url, method, payload, ok)


async def csa_snapshot(a: dict[str, Any]) -> dict[str, Any]:
    url = (f"{TEAMS_BASE}/api/csa/{tenant_region(a)}/api/v3/teams/users/me"
           "?isPrefetch=false&enableMembershipSummary=true"
           "&supportsAdditionalSystemGeneratedFolders=true&supportsSliceItems=true")
    st, _, body = await api_request(a, "csa", SCOPE_CSA, url)
    if not isinstance(body, dict):
        die(f"unexpected csa response shape {st}")
    return body


async def conversation_pages(a: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
    url = (f"{TEAMS_BASE}/api/chatsvc/{tenant_region(a)}/v1/users/ME/conversations"
           "?view=msnp24Equivalent&pageSize=200")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_url: str | None = url
    while next_url and (limit is None or len(rows) < limit):
        if next_url != url:
            next_url = trusted_service_link(next_url, url, "/api/chatsvc/")
        if next_url in seen:
            die("paging loop detected")
        seen.add(next_url)
        j = await chatsvc(a, next_url)
        page = j.get("conversations", [])
        if not isinstance(page, list):
            die("unexpected conversations shape")
        rows.extend(x for x in page if isinstance(x, dict))
        link = (j.get("_metadata") or {}).get("backwardLink")
        next_url = link if isinstance(link, str) and link else None
    return rows[:limit] if limit is not None else rows


def fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


async def resolve_team(a: dict[str, Any], sel: str) -> dict[str, Any]:
    teams = await graph_all(a, "/me/joinedTeams")
    exact = [t for t in teams if sel == t["id"]]
    part = [t for t in teams if fold(sel) in fold(t.get("displayName", ""))]
    hits = exact or part
    if not hits:
        die(f"team not found: {sel}")
    if len(hits) > 1 and not exact:
        for t in hits:
            print(f"amb: {t['id']}  {t.get('displayName', '')}", file=sys.stderr)
        die("match multiple teams, be specific")
    return hits[0]


def store_login(a: dict[str, Any], tok: dict[str, Any]) -> None:
    a["rt"] = tok["refresh_token"]
    a["rt_client"] = LOGIN_CLIENT
    claims = jwt_claims(tok["access_token"])
    tenant = str(claims.get("tid") or "")
    if TENANT_RE.fullmatch(tenant):
        a["tenant"] = tenant
    a.setdefault("tokens", {})["graph"] = {
        "token": tok["access_token"], "exp": claims.get("exp", 0), "scope": SCOPE_GRAPH,
    }
    save_auth(a)
    a["oid"] = claims.get("oid", "")
    a["user"] = claims.get("upn") or claims.get("unique_name") or claims.get("preferred_username", "")
    a.setdefault("xms", {})["session_id"] = str(uuid.uuid4())
    save_auth(a)


async def cmd_auth_login(args: argparse.Namespace) -> None:
    await cmd_auth_password(args)


async def cmd_auth_password(args: argparse.Namespace) -> None:
    from .auth import password_login

    a = {"tokens": {}} if not AUTH_FILE.exists() else load_auth()
    user = args.user or input("user: ")
    pw = getpass.getpass("password: ")
    try:
        result = await password_login(user, pw, args.mfa, args.tenant)
    except RuntimeError as error:
        die(str(error))
    finally:
        pw = ""
    if not result.get("refresh_token"):
        die("no refresh token returned")
    store_login(a, result)
    await token(a, "ic3", SCOPE_IC3)
    await token(a, "edu", SCOPE_EDU)
    print(f"auth complete — {a.get('user', '')}")


async def cmd_auth_status(args: argparse.Namespace) -> None:
    a = load_auth()
    tenant = str(a.get("tenant") or "")
    if not tenant:
        override = os.environ.get(TENANT_ENV, "").strip()
        tenant = f"{override} (env)" if override else "unset"
    print(f"user:   {a.get('user', '?')}")
    print(f"tenant: {tenant}")
    print(f"rt:     {'present (' + a.get('rt_client', '?')[:8] + '..)' if a.get('rt') else 'MISSING'}")
    print("tokens: minted on demand")


async def shutdown() -> None:
    await close_transport()


__all__ = [
    "AMS_SUFFIX", "AUTH_FILE", "CONFLICT_BEHAVIORS", "EDU_BASE", "GRAPH_BASE", "HAR_CLIENT",
    "JOIN_HOSTS", "LOGIN_CLIENT", "LOGIN_SCOPE", "MAX_SIMPLE_ATTACHMENT", "MAX_TRAVERSE_FOLDERS",
    "MAX_WRITE_REQUEST", "MESSAGE_ID_RE", "NOTIFICATIONS_ID", "RECURSIVE_LIMIT", "REGION_CLAIMS",
    "SCOPE_CSA", "SCOPE_EDU", "SCOPE_GRAPH", "SCOPE_IC3", "SCOPE_SPACES", "SCOPE_SUBSTRATE",
    "SMALL_UPLOAD_LIMIT", "STATE_DIR", "SUBSTRATE_BASE", "TEAMS_BASE", "TENANT_ENV", "TENANT_RE",
    "TIMEOUT",
    "TRANSFER_SUFFIXES", "UA", "UPLOAD_ALIGN", "UPLOAD_CHUNK", "UPLOAD_CHUNK_MAX",
    "api_request", "chatsvc", "chatsvc_call", "close_transport", "cmd_auth_login",
    "cmd_auth_password", "cmd_auth_status", "conversation_pages", "csa_snapshot", "die", "fold",
    "get_collection", "get_json", "graph", "graph_all", "graph_detail", "graph_fetch", "graph_ok",
    "graph_page", "http", "http_full", "jwt_claims", "limit_value", "load_auth",
    "local_download_name", "mint", "quote_segment", "redeem", "resolve_team", "resolve_tenant",
    "save_auth", "save_stream", "shutdown", "store_login", "stream_to", "teams_headers",
    "tenant_id", "tenant_region", "token", "token_url", "transfer_http", "transfer_link",
    "trusted_link", "trusted_service_link",
]
