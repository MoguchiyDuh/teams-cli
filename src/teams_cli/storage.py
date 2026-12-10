import argparse
import asyncio
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .core import (
    CONFLICT_BEHAVIORS,
    GRAPH_BASE,
    MAX_TRAVERSE_FOLDERS,
    RECURSIVE_LIMIT,
    SCOPE_GRAPH,
    SMALL_UPLOAD_LIMIT,
    UPLOAD_ALIGN,
    UPLOAD_CHUNK,
    UPLOAD_CHUNK_MAX,
    die,
    fetch_to,
    fold,
    get_collection,
    graph,
    graph_all,
    graph_detail,
    graph_fetch,
    graph_ok,
    limit_value,
    local_download_name,
    mint,
    quote_segment,
    stream_to,
    token,
    transfer_http,
    transfer_link,
)
from .models import DriveRef, ItemRef
from .teams import resolve_team


def clean_remote_path(raw: str) -> str:
    if "\x00" in raw:
        die("remote path may not contain NUL")
    if "\\" in raw:
        die("remote paths use '/' separators")
    if raw.startswith("//"):
        die("remote path may not be a network path")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            die("remote path may not contain '..'")
        if any(ord(c) < 32 for c in part):
            die("remote path may not contain control characters")
        parts.append(part)
    return "/".join(parts)


def remote_name(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        die("invalid remote name")
    if any(ord(c) < 32 for c in name):
        die("invalid remote name")
    return name


def quote_remote_path(path: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="!") for part in path.split("/") if part)


def item_kind(raw: dict[str, Any]) -> str:
    if "folder" in raw:
        return "folder"
    if "file" in raw:
        return "file"
    if "package" in raw:
        return "package"
    return "item"


def parent_path(raw: dict[str, Any]) -> str | None:
    base = str((raw.get("parentReference") or {}).get("path") or "")
    if not base:
        return None
    marker = "/root:"
    if marker in base:
        return base.split(marker, 1)[1].strip("/")
    if base.endswith("/root"):
        return ""
    return None


def item_path(raw: dict[str, Any], name: str) -> str:
    base = parent_path(raw)
    if base is None:
        return name
    return f"{base}/{name}".strip("/")


_ITEM_CACHE: dict[tuple[str, str], dict[str, Any] | None] = {}


async def cached_item(a: dict[str, Any], drive_id: str, item_id: str) -> dict[str, Any] | None:
    key = (drive_id, item_id)
    if key in _ITEM_CACHE:
        return _ITEM_CACHE[key]
    st, _, raw = await graph_fetch(a, drive_item_path(drive_id, item_id))
    if st == 200 and isinstance(raw, dict):
        _ITEM_CACHE[key] = raw
        return raw
    if st in (400, 403, 404):
        _ITEM_CACHE[key] = None
        return None
    die(f"storage request failed: {st}{graph_detail(raw)}")


async def walk_parent_path(a: dict[str, Any], drive_id: str, raw: dict[str, Any], name: str) -> str:
    parts = [name]
    current = raw
    current_drive = drive_id
    seen: set[tuple[str, str]] = set()
    for _ in range(64):
        base = parent_path(current)
        if base is not None:
            return f"{base}/{'/'.join(reversed(parts))}".strip("/")
        parent = current.get("parentReference") or {}
        pid = str(parent.get("id") or "")
        pdrive = str(parent.get("driveId") or current_drive or "")
        if not pid or pid == str(current.get("id") or ""):
            return "/".join(reversed(parts))
        key = (pdrive, pid)
        if key in seen:
            return ""
        seen.add(key)
        parent_item = await cached_item(a, pdrive, pid)
        if parent_item is None:
            return ""
        grandparent = parent_item.get("parentReference") or {}
        if parent_path(parent_item) is None and not str(grandparent.get("id") or ""):
            return "/".join(reversed(parts))
        pname = str(parent_item.get("name") or "")
        if not pname:
            return ""
        parts.append(pname)
        current = parent_item
        current_drive = pdrive
    return ""


async def resolve_full_path(a: dict[str, Any], raw: dict[str, Any], drive_id: str, name: str,
                      path: str | None = None) -> str:
    if path is not None:
        return path
    eff = raw.get("remoteItem") if isinstance(raw.get("remoteItem"), dict) else raw
    base = parent_path(eff)
    if base is not None:
        return f"{base}/{name}".strip("/")
    parent_ref = eff.get("parentReference") or {}
    pdrive = str(parent_ref.get("driveId") or drive_id or "")
    pid = str(parent_ref.get("id") or "")
    if pdrive and pid and pid != str(eff.get("id") or ""):
        parent = await cached_item(a, pdrive, pid)
        if parent is not None:
            pname = str(parent.get("name") or "")
            if pname:
                pbase = parent_path(parent)
                if pbase is not None:
                    return f"{pbase}/{pname}/{name}".strip("/")
                grandparent_id = str((parent.get("parentReference") or {}).get("id") or "")
                if not grandparent_id:
                    return name
                walked = await walk_parent_path(a, pdrive, parent, pname)
                if walked:
                    return f"{walked}/{name}".strip("/")
    did = str(parent_ref.get("driveId") or drive_id or "")
    iid = str(eff.get("id") or raw.get("id") or "")
    if not did or not iid:
        return ""
    full = await cached_item(a, did, iid)
    if full is None:
        return ""
    full_name = str(full.get("name") or name)
    full_base = parent_path(full)
    if full_base is not None:
        return f"{full_base}/{full_name}".strip("/")
    return await walk_parent_path(a, did, full, full_name)


async def path_ref(a: dict[str, Any], raw: dict[str, Any], drive_id: str,
             path: str | None = None) -> ItemRef:
    eff = raw.get("remoteItem") if isinstance(raw.get("remoteItem"), dict) else raw
    name = str(eff.get("name") or raw.get("name") or "")
    return item_ref(raw, drive_id, await resolve_full_path(a, raw, drive_id, name, path))


def item_ref(raw: dict[str, Any], drive_id: str, path: str | None = None) -> ItemRef:
    remote = raw.get("remoteItem") if isinstance(raw.get("remoteItem"), dict) else {}
    eff = remote or raw
    name = str(eff.get("name") or raw.get("name") or "")
    kind = item_kind(eff)
    if kind == "item":
        kind = item_kind(raw)
    return ItemRef(
        id=str(eff.get("id") or raw.get("id") or ""),
        name=name,
        drive_id=str((eff.get("parentReference") or {}).get("driveId")
                     or (raw.get("parentReference") or {}).get("driveId") or drive_id),
        path=path if path is not None else item_path(eff, name),
        kind=kind,
        size=int(eff.get("size") or raw.get("size") or 0),
        modified=str(eff.get("lastModifiedDateTime") or raw.get("lastModifiedDateTime")
                     or (eff.get("fileSystemInfo") or {}).get("lastModifiedDateTime")
                     or (raw.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or ""),
        web_url=str(eff.get("webUrl") or raw.get("webUrl") or ""),
        download_url=str(eff.get("@microsoft.graph.downloadUrl")
                         or raw.get("@microsoft.graph.downloadUrl")
                         or eff.get("@content.downloadUrl")
                         or raw.get("@content.downloadUrl") or ""),
        remote=bool(remote),
        blocked=bool((eff.get("currentUserRole") or raw.get("currentUserRole")
                      or {}).get("blocksDownload")),
    )

def drive_ref(raw: dict[str, Any], team: str = "") -> DriveRef:
    return DriveRef(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        drive_type=str(raw.get("driveType") or ""),
        web_url=str(raw.get("webUrl") or ""),
        team=team,
    )


async def personal_drive(a: dict[str, Any]) -> DriveRef:
    return drive_ref(await graph(a, "/me/drive"))


async def personal_origin(a: dict[str, Any]) -> str:
    u = urllib.parse.urlsplit((await personal_drive(a)).web_url)
    if u.scheme != "https" or not u.hostname:
        die("personal drive host unavailable")
    return f"https://{u.hostname}"


async def sharepoint_headers(a: dict[str, Any], origin: str) -> dict[str, str]:
    tok = (await mint(a, f"{origin}/.default offline_access"))["token"]
    return {"Authorization": f"Bearer {tok}", "Accept": "application/json"}


async def storage_rows(a: dict[str, Any], action: str,
                 limit: int | None = None) -> list[dict[str, Any]]:
    origin = await personal_origin(a)
    return await get_collection(f"{origin}/_api/v2.0/drive/{action}",
                          await sharepoint_headers(a, origin), limit)


async def user_drives(a: dict[str, Any]) -> list[DriveRef]:
    return [drive_ref(d) for d in await graph_all(a, "/me/drives")]


async def team_drives(a: dict[str, Any], sel: str) -> tuple[dict[str, Any], list[DriveRef]]:
    t = await resolve_team(a, sel)
    sid = str((await graph(a, f"/groups/{t['id']}/sites/root"))["id"])
    return t, [drive_ref(d, str(t.get("displayName") or ""))
               for d in await graph_all(a, f"/sites/{sid}/drives")]


def select_drive(refs: list[DriveRef], sel: str | None) -> DriveRef:
    if not refs:
        die("no document drives for this team")
    if not sel:
        return refs[0]
    exact = [d for d in refs if sel == d.id]
    if exact:
        return exact[0]
    exact = [d for d in refs if fold(sel) == fold(d.name)]
    if len(exact) == 1:
        return exact[0]
    hits = exact or [d for d in refs if fold(sel) in fold(d.name)]
    if not hits:
        die(f"drive not found: {sel}")
    if len(hits) > 1:
        for d in hits:
            print(f"amb: {d.id}  {d.name}", file=sys.stderr)
        die("matches multiple drives, be specific")
    return hits[0]


async def resolve_drive(a: dict[str, Any], team: str | None, sel: str | None) -> DriveRef:
    if team:
        _, refs = await team_drives(a, team)
        return select_drive(refs, sel)
    if sel:
        refs = await user_drives(a)
        if not any(sel == d.id for d in refs) and looks_like_drive_id(sel):
            return DriveRef(sel, sel, "", "", "")
        return select_drive(refs, sel)
    return await personal_drive(a)


def looks_like_item_id(value: str) -> bool:
    return "/" not in value and re.fullmatch(r"[A-Za-z0-9!_=-]{20,}", value) is not None


def looks_like_drive_id(value: str) -> bool:
    return "/" not in value and re.fullmatch(r"b![A-Za-z0-9_=-]+", value) is not None


def drive_item_path(drive_id: str, item_id: str) -> str:
    return f"/drives/{quote_segment(drive_id)}/items/{quote_segment(item_id)}"


async def root_ref(a: dict[str, Any], drive_id: str) -> ItemRef:
    st, _, raw = await graph_fetch(a, f"/drives/{quote_segment(drive_id)}/root")
    if st != 200 or not isinstance(raw, dict):
        die(f"storage root unavailable: {st}{graph_detail(raw)}")
    return item_ref(raw, drive_id, "")


async def try_item_by_id(a: dict[str, Any], drive_id: str, item_id: str) -> ItemRef | None:
    st, _, raw = await graph_fetch(a, drive_item_path(drive_id, item_id))
    if st == 200 and isinstance(raw, dict):
        return item_ref(raw, drive_id)
    if st in (400, 404):
        return None
    die(f"storage request failed: {st}{graph_detail(raw)}")


async def try_item_by_path(a: dict[str, Any], drive_id: str, path: str) -> ItemRef | None:
    endpoint = (f"/drives/{quote_segment(drive_id)}/root:/{quote_remote_path(path)}"
                if path else f"/drives/{quote_segment(drive_id)}/root")
    st, _, raw = await graph_fetch(a, endpoint)
    if st == 200 and isinstance(raw, dict):
        return item_ref(raw, drive_id, path)
    if st in (400, 404):
        return None
    die(f"storage request failed: {st}{graph_detail(raw)}")


async def search_storage(a: dict[str, Any], drive_id: str, query: str, limit: int | None = None,
                   folder: ItemRef | None = None) -> list[ItemRef]:
    escaped = query.replace("'", "''")
    encoded = urllib.parse.quote(escaped, safe="")
    if folder is not None and folder.id:
        did = folder.drive_id or drive_id
        endpoint = f"{drive_item_path(did, folder.id)}/search(q='{encoded}')"
    else:
        endpoint = f"/drives/{quote_segment(drive_id)}/root/search(q='{encoded}')"
    refs: list[ItemRef] = []
    seen: set[tuple[str, str]] = set()
    for raw in await graph_all(a, endpoint, limit):
        ref = await path_ref(a, raw, drive_id)
        if folder is not None and ref.id == folder.id:
            continue
        key = (ref.drive_id, ref.id)
        if key in seen:
            continue
        seen.add(key)
        refs.append(ref)
    return refs


async def resolve_child(a: dict[str, Any], drive: DriveRef, folder: ItemRef, leaf: str,
                  target: str) -> ItemRef:
    children = [ref for ref, _ in await collect_children(a, folder, False, None)]
    exact = [c for c in children if c.name == leaf]
    folded = [c for c in children if fold(c.name) == fold(leaf)]
    partial = [c for c in children if fold(leaf) in fold(c.name)]
    for group in (exact, folded, partial):
        if len(group) == 1:
            ref = group[0]
            full = await try_item_by_id(a, drive.id, ref.id) if ref.drive_id == drive.id else None
            return full or ref
        if len(group) > 1:
            for c in group:
                print(f"amb: {c.id}  {c.path or c.name}", file=sys.stderr)
            die("matches multiple items, be specific")
    die(f"item not found: {target}")


async def resolve_target(a: dict[str, Any], drive: DriveRef, target: str,
                   item_id: str | None = None) -> ItemRef:
    if item_id:
        found = await try_item_by_id(a, drive.id, item_id)
        if found is None:
            die(f"item not found: {item_id}")
        return found
    path = clean_remote_path(target)
    if not path:
        return await root_ref(a, drive.id)
    if looks_like_item_id(path):
        found = await try_item_by_id(a, drive.id, path)
        if found is not None:
            return found
    found = await try_item_by_path(a, drive.id, path)
    if found is not None:
        return found
    parent_path_str, _, leaf = path.rpartition("/")
    if parent_path_str:
        parent = await try_item_by_path(a, drive.id, parent_path_str)
        if parent is None or parent.kind != "folder":
            die(f"item not found: {target}")
        return await resolve_child(a, drive, parent, leaf, target)
    candidates = [c for c in await search_storage(a, drive.id, leaf, 200)
                  if c.path == c.name]
    exact = [c for c in candidates if c.name == leaf]
    folded = [c for c in candidates if fold(c.name) == fold(leaf)]
    partial = [c for c in candidates if fold(leaf) in fold(c.name)]
    for group in (exact, folded, partial):
        if len(group) == 1:
            return group[0]
        if len(group) > 1:
            for c in group:
                print(f"amb: {c.id}  {c.path or c.name}", file=sys.stderr)
            die("matches multiple items, be specific")
    die(f"item not found: {target}")


async def collect_children(a: dict[str, Any], folder: ItemRef, recursive: bool,
                     limit: int | None) -> list[tuple[ItemRef, dict[str, Any]]]:
    rows: list[tuple[ItemRef, dict[str, Any]]] = []
    queue = [folder]
    visited: set[tuple[str, str]] = set()
    while queue:
        current = queue.pop(0)
        if (current.drive_id, current.id) in visited:
            continue
        visited.add((current.drive_id, current.id))
        if len(visited) > MAX_TRAVERSE_FOLDERS:
            die("traversal exceeded folder limit")
        remaining = None if limit is None else limit - len(rows)
        if remaining is not None and remaining <= 0:
            break
        endpoint = (f"{drive_item_path(current.drive_id, current.id)}/children"
                    if current.id and current.id != "root"
                    else f"/drives/{quote_segment(current.drive_id)}/root/children")
        for raw in await graph_all(a, endpoint, remaining):
            name = str(raw.get("name") or (raw.get("remoteItem") or {}).get("name") or "")
            ref = item_ref(raw, current.drive_id,
                           f"{current.path}/{name}".strip("/") if current.path else name)
            rows.append((ref, raw))
            if recursive and ref.kind == "folder":
                queue.append(ref)
    return rows


def drive_snapshot(d: DriveRef) -> dict[str, Any]:
    return {
        "id": d.id, "name": d.name, "driveType": d.drive_type, "webUrl": d.web_url,
        "team": d.team, "personal": not d.team,
    }


def item_snapshot(ref: ItemRef, drive: DriveRef, source: str = "") -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": ref.id, "name": ref.name, "type": ref.kind, "size": ref.size,
        "modified": ref.modified, "path": ref.path, "driveId": ref.drive_id,
        "drive": drive.name, "team": drive.team, "webUrl": ref.web_url,
        "remote": ref.remote, "downloadable": ref.kind == "file" and not ref.blocked,
    }
    if source:
        row["source"] = source
    return row


def shared_by(raw: dict[str, Any]) -> str:
    remote = raw.get("remoteItem") if isinstance(raw.get("remoteItem"), dict) else {}
    shared = raw.get("shared") or remote.get("shared") or {}
    if not isinstance(shared, dict):
        return ""
    user = (shared.get("sharedBy") or {}).get("user") or (shared.get("owner") or {}).get("user") or {}
    return str(user.get("displayName") or user.get("email") or "")


async def cmd_drives(a: dict[str, Any], args: argparse.Namespace) -> None:
    if args.team:
        _, refs = await team_drives(a, args.team)
    else:
        refs = await user_drives(a)
    if args.json:
        print(json.dumps([drive_snapshot(d) for d in refs], indent=1))
        return
    for d in refs:
        scope = f"  [{d.team}]" if d.team else ""
        print(f"{d.id}  {d.drive_type:8}  {d.name}{scope}")


async def cmd_recent_files(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await storage_rows(a, "oneDrive.recent", limit_value(args.limit))
    refs = [await path_ref(a, r, "") for r in rows]
    if args.json:
        out = []
        for raw, ref in zip(rows, refs, strict=True):
            row = item_snapshot(ref, DriveRef(ref.drive_id, "", "", "", ""), "recent")
            row["sharedBy"] = shared_by(raw)
            out.append(row)
        print(json.dumps(out, indent=1))
        return
    for ref in refs:
        print(f"{ref.modified[:10]:10}  {ref.size:>9}  {ref.name[:64]}")


async def cmd_shared_files(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await storage_rows(a, "oneDrive.sharedWithMe", limit_value(args.limit))
    refs = [await path_ref(a, r, "") for r in rows]
    if args.json:
        out = []
        for raw, ref in zip(rows, refs, strict=True):
            row = item_snapshot(ref, DriveRef(ref.drive_id, "", "", "", ""), "shared")
            row["sharedBy"] = shared_by(raw)
            out.append(row)
        print(json.dumps(out, indent=1))
        return
    for raw, ref in zip(rows, refs, strict=True):
        print(f"{ref.modified[:10]:10}  {ref.size:>9}  {shared_by(raw)[:24]:24}  {ref.name[:56]}")


async def cmd_file_info(a: dict[str, Any], args: argparse.Namespace) -> None:
    if args.item and args.target:
        die("use either TARGET or --item")
    if not args.item and not args.target:
        die("target or --item required")
    drive = await resolve_drive(a, args.team, args.drive)
    ref = await resolve_target(a, drive, args.target, args.item)
    if args.json:
        print(json.dumps(item_snapshot(ref, drive), indent=1))
        return
    print(f"name:     {ref.name}")
    print(f"type:     {ref.kind}")
    print(f"size:     {ref.size}")
    print(f"modified: {ref.modified}")
    print(f"path:     /{ref.path}" if ref.path else "path:     /")
    print(f"drive:    {drive.name} ({ref.drive_id})")
    print(f"id:       {ref.id}")
    print(f"webUrl:   {ref.web_url}")
    print(f"download: {'yes' if ref.kind == 'file' and not ref.blocked else 'no'}")


async def download_graph_content(a: dict[str, Any], drive: DriveRef, ref: ItemRef,
                           out: Path) -> tuple[int, int, str]:
    url = f"{GRAPH_BASE}{drive_item_path(drive.id, ref.id)}/content"
    headers = {"Authorization": f"Bearer {await token(a, 'graph', SCOPE_GRAPH)}"}
    return await fetch_to(url, out, headers, ref.size)


async def cmd_download(a: dict[str, Any], args: argparse.Namespace) -> None:
    if args.item and args.target:
        die("use either TARGET or --item")
    drive = await resolve_drive(a, args.team, args.drive)
    ref = await resolve_target(a, drive, args.target, args.item)
    if ref.kind != "file" or ref.blocked:
        die("not a downloadable file")
    out = Path(args.out) if args.out else Path(local_download_name(ref.name))
    if out.is_dir():
        out = out / local_download_name(ref.name)
    if ref.download_url:
        status, count, digest = await stream_to(ref.download_url, out, ref.size)
    else:
        status, count, digest = await download_graph_content(a, drive, ref, out)
    if args.json:
        print(json.dumps({"file": str(out), "name": ref.name, "bytes": count,
                          "sha256": digest, "status": status, "driveId": drive.id}, indent=1))
        return
    print(f"{out} ({count} bytes)")


def encoded_content_target(drive_id: str, parent_path: str, name: str) -> str:
    full = f"{parent_path}/{name}".strip("/")
    return f"/drives/{quote_segment(drive_id)}/root:/{quote_remote_path(full)}"


def conflict_value(value: str) -> str:
    if value not in CONFLICT_BEHAVIORS:
        die("conflict must be fail, replace, or rename")
    return value


def chunk_value(value: int) -> int:
    if value < UPLOAD_ALIGN or value >= UPLOAD_CHUNK_MAX or value % UPLOAD_ALIGN:
        die(f"chunk size must be a multiple of {UPLOAD_ALIGN} bytes and below {UPLOAD_CHUNK_MAX}")
    return value


async def upload_small(a: dict[str, Any], drive: DriveRef, parent: str, name: str,
                 local: Path, conflict: str) -> tuple[ItemRef, int]:
    endpoint = f"{encoded_content_target(drive.id, parent, name)}:/content"
    endpoint += f"?@microsoft.graph.conflictBehavior={conflict}"
    data = local.read_bytes()
    st, _, raw = await graph_ok(a, endpoint, "PUT", data=data,
                          headers={"Content-Type": "application/octet-stream"}, ok=(200, 201))
    if not isinstance(raw, dict):
        die("upload returned no item")
    return item_ref(raw, drive.id, f"{parent}/{name}".strip("/")), st


async def cancel_upload(url: str) -> None:
    try:
        await transfer_http(transfer_link(url), "DELETE")
    except SystemExit:
        return


async def upload_chunk(url: str, data: bytes, start: int, total: int) -> tuple[int, Any, dict[str, str]]:
    url = transfer_link(url)
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Range": f"bytes {start}-{start + len(data) - 1}/{total}",
    }
    for attempt in range(4):
        st, rh, body = await transfer_http(url, "PUT", data, headers)
        parsed: Any = None
        if body:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = None
        if st in (200, 201, 202):
            return st, parsed, rh
        if st == 429 or st >= 500:
            retry = rh.get("retry-after", "")
            delay = int(retry) if retry.isdigit() else 2 * (attempt + 1)
            await asyncio.sleep(min(delay, 30))
            continue
        die(f"upload failed: {st}{graph_detail(parsed)}")
    die("upload failed: retries exhausted")


async def upload_large(a: dict[str, Any], drive: DriveRef, parent: str, name: str,
                 local: Path, conflict: str, chunk_size: int) -> tuple[ItemRef, int, int]:
    endpoint = f"{encoded_content_target(drive.id, parent, name)}:/createUploadSession"
    st, _, raw = await graph_ok(a, endpoint, "POST",
                          {"item": {"name": name,
                                    "@microsoft.graph.conflictBehavior": conflict}},
                          ok=(200,))
    upload_url = str(raw.get("uploadUrl") or "") if isinstance(raw, dict) else ""
    if not upload_url:
        die("upload session returned no url")
    upload_url = transfer_link(upload_url)
    total = local.stat().st_size
    offset = 0
    chunks = 0
    path = f"{parent}/{name}".strip("/")
    try:
        with local.open("rb") as f:
            while offset < total:
                f.seek(offset)
                data = f.read(min(chunk_size, total - offset))
                if not data:
                    die("local file ended before upload completed")
                st, parsed, _ = await upload_chunk(upload_url, data, offset, total)
                chunks += 1
                if st in (200, 201):
                    if not isinstance(parsed, dict):
                        die("upload completed without an item")
                    return item_ref(parsed, drive.id, path), st, chunks
                ranges = parsed.get("nextExpectedRanges") if isinstance(parsed, dict) else None
                first = str(ranges[0]).split("-")[0] if isinstance(ranges, list) and ranges else ""
                if not first.isdigit():
                    die("upload session returned no progress")
                next_offset = int(first)
                if next_offset <= offset or next_offset > total:
                    die("upload session returned invalid progress")
                offset = next_offset
        die("upload session ended without an item")
    except BaseException:
        await cancel_upload(upload_url)
        raise


async def cmd_upload(a: dict[str, Any], args: argparse.Namespace) -> None:
    local = Path(args.local)
    if not local.is_file():
        die(f"local file not found: {args.local}")
    drive = await resolve_drive(a, args.team, args.drive)
    dest = clean_remote_path(args.destination)
    parent = await root_ref(a, drive.id) if not dest else await resolve_target(a, drive, dest)
    if parent.kind != "folder":
        die("upload destination is not a folder")
    name = remote_name(args.name if args.name is not None else local.name)
    conflict = conflict_value(args.conflict)
    chunk_size = chunk_value(args.chunk_size) if args.chunk_size is not None else UPLOAD_CHUNK
    size = local.stat().st_size
    if size <= SMALL_UPLOAD_LIMIT:
        ref, status = await upload_small(a, drive, dest, name, local, conflict)
        method, chunks = "simple", 1
    else:
        ref, status, chunks = await upload_large(a, drive, dest, name, local, conflict, chunk_size)
        method = "session"
    if args.json:
        print(json.dumps({"status": status, "method": method, "chunks": chunks,
                          "id": ref.id, "name": ref.name, "size": size,
                          "path": ref.path, "driveId": drive.id}, indent=1))
        return
    print(f"uploaded {ref.name} ({size} bytes)")


async def cmd_mkdir(a: dict[str, Any], args: argparse.Namespace) -> None:
    drive = await resolve_drive(a, args.team, args.drive)
    path = clean_remote_path(args.path)
    if not path:
        die("folder path required")
    parent_path, name = path.rsplit("/", 1) if "/" in path else ("", path)
    name = remote_name(name)
    parent = await root_ref(a, drive.id) if not parent_path else await resolve_target(a, drive, parent_path)
    if parent.kind != "folder":
        die("parent is not a folder")
    conflict = conflict_value(args.conflict)
    st, _, raw = await graph_ok(a, f"{drive_item_path(drive.id, parent.id)}/children", "POST",
                          {"name": name, "folder": {},
                           "@microsoft.graph.conflictBehavior": conflict}, ok=(200, 201))
    ref = item_ref(raw, drive.id, path) if isinstance(raw, dict) else None
    if ref is None:
        die("folder creation returned no item")
    if args.json:
        print(json.dumps({"status": st, "id": ref.id, "name": ref.name, "path": ref.path,
                          "driveId": drive.id}, indent=1))
        return
    print(f"created /{ref.path}")


async def cmd_rename_file(a: dict[str, Any], args: argparse.Namespace) -> None:
    drive = await resolve_drive(a, args.team, args.drive)
    ref = await resolve_target(a, drive, args.target)
    if not ref.path:
        die("cannot rename the drive root")
    name = remote_name(args.new_name)
    st, _, raw = await graph_ok(a, drive_item_path(drive.id, ref.id), "PATCH",
                          {"name": name}, ok=(200,))
    updated = item_ref(raw, drive.id) if isinstance(raw, dict) else ref
    if args.json:
        print(json.dumps({"status": st, "id": updated.id, "name": updated.name,
                          "from": ref.name, "driveId": drive.id}, indent=1))
        return
    print(f"renamed {ref.name} -> {updated.name}")


async def destination_folder(a: dict[str, Any], drive: DriveRef, dest: str) -> ItemRef:
    path = clean_remote_path(dest)
    folder = await root_ref(a, drive.id) if not path else await resolve_target(a, drive, path)
    if folder.kind != "folder":
        die("destination is not a folder")
    return folder


async def cmd_move_file(a: dict[str, Any], args: argparse.Namespace) -> None:
    drive = await resolve_drive(a, args.team, args.drive)
    ref = await resolve_target(a, drive, args.target)
    if not ref.path:
        die("cannot move the drive root")
    folder = await destination_folder(a, drive, args.destination)
    payload: dict[str, Any] = {"parentReference": {"id": folder.id}}
    if args.name:
        payload["name"] = remote_name(args.name)
    st, _, raw = await graph_ok(a, drive_item_path(drive.id, ref.id), "PATCH", payload, ok=(200,))
    moved = item_ref(raw, drive.id) if isinstance(raw, dict) else ref
    if args.json:
        print(json.dumps({"status": st, "id": moved.id, "name": moved.name,
                          "path": moved.path, "driveId": drive.id}, indent=1))
        return
    print(f"moved {ref.name} -> /{moved.path}")


async def poll_copy(location: str) -> tuple[str, str, Any]:
    location = transfer_link(location)
    deadline = time.time() + 30
    state = "inProgress"
    resource = ""
    seen = {location}
    redirects = 0
    while time.time() < deadline:
        st, headers, body = await transfer_http(location, "GET")
        parsed: Any = None
        if body:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = None
        if 300 <= st < 400:
            target = headers.get("location", "")
            if not target:
                return "failed", resource, parsed
            target = urllib.parse.urljoin(location, target)
            target = transfer_link(target)
            redirects += 1
            if redirects > 5 or target in seen:
                return "failed", resource, parsed
            seen.add(target)
            location = target
            continue
        if isinstance(parsed, dict):
            state = str(parsed.get("status") or state)
            resource = str(parsed.get("resourceId") or resource)
            if state in ("completed", "failed"):
                return state, resource, parsed
            if st == 200 and parsed.get("id"):
                return "completed", str(parsed.get("id")), parsed
        if st not in (200, 202):
            return "failed", resource, parsed
        await asyncio.sleep(1)
    return "inProgress", resource, None


async def cmd_copy_file(a: dict[str, Any], args: argparse.Namespace) -> None:
    drive = await resolve_drive(a, args.team, args.drive)
    ref = await resolve_target(a, drive, args.target)
    if not ref.path:
        die("cannot copy the drive root")
    folder = await destination_folder(a, drive, args.destination)
    payload: dict[str, Any] = {"parentReference": {"driveId": drive.id, "id": folder.id}}
    if args.name:
        payload["name"] = remote_name(args.name)
    endpoint = f"{drive_item_path(drive.id, ref.id)}/copy"
    endpoint += f"?@microsoft.graph.conflictBehavior={conflict_value(args.conflict)}"
    st, rh, _ = await graph_ok(a, endpoint, "POST", payload, ok=(202,))
    location = rh.get("location", "")
    status, resource, _ = await poll_copy(location) if location else ("accepted", "", None)
    if status == "failed":
        die("copy failed")
    if args.json:
        print(json.dumps({"status": status, "code": st, "id": ref.id,
                          "resourceId": resource, "name": ref.name, "driveId": drive.id},
                         indent=1))
        return
    print(f"copied {ref.name} -> /{folder.path} ({status})")


async def cmd_delete_file(a: dict[str, Any], args: argparse.Namespace) -> None:
    drive = await resolve_drive(a, args.team, args.drive)
    ref = await resolve_target(a, drive, args.target)
    if not ref.path:
        die("cannot delete the drive root")
    headers = {"If-Match": args.if_match} if args.if_match else None
    st, _, _ = await graph_ok(a, drive_item_path(drive.id, ref.id), "DELETE",
                        headers=headers, ok=(200, 204))
    if args.json:
        print(json.dumps({"status": st, "id": ref.id, "name": ref.name,
                          "driveId": drive.id}, indent=1))
        return
    print(f"deleted {ref.name}")


async def cmd_files(a: dict[str, Any], args: argparse.Namespace) -> None:
    _, refs = await team_drives(a, args.team)
    if not refs:
        die("no document drives for this team")
    if args.get:
        d = select_drive(refs, args.drive)
        path = clean_remote_path(args.get)
        ref = await try_item_by_path(a, d.id, path)
        if ref is None:
            die(f"item not found: {args.get}")
        if not ref.download_url:
            die("not a downloadable file")
        out = Path(args.out) if args.out else Path(ref.name)
        _, count, _ = await stream_to(ref.download_url, out, ref.size)
        print(f"{out} ({count} bytes)")
        return
    targets = [select_drive(refs, args.drive)] if args.drive else refs
    search = args.search if args.search is not None else ""
    if args.search is not None and not search.strip():
        die("search query required")
    subtree = clean_remote_path(args.path or "")
    limit = limit_value(args.limit)
    rows: list[dict[str, Any]] = []
    for d in targets:
        remaining = None if limit is None else limit - len(rows)
        if remaining is not None and remaining <= 0:
            break
        if args.search is not None:
            folder = None
            if subtree:
                if len(targets) == 1:
                    folder = await resolve_target(a, d, subtree)
                    if folder.kind != "folder":
                        die("path is not a folder")
                else:
                    folder = await try_item_by_path(a, d.id, subtree)
                    if folder is None or folder.kind != "folder":
                        continue
            found = await search_storage(a, d.id, search, remaining, folder)
        else:
            folder = await root_ref(a, d.id) if not subtree else await resolve_target(a, d, subtree)
            if folder.kind != "folder":
                die("path is not a folder")
            walk_limit = remaining
            if args.recursive and walk_limit is None:
                walk_limit = RECURSIVE_LIMIT
            found = [ref for ref, _ in await collect_children(a, folder, args.recursive, walk_limit)]
        for ref in found:
            row = {"drive": d.name, "type": "dir" if ref.kind == "folder" else "file",
                   "name": ref.name, "size": ref.size,
                   "modified": ref.modified[:10]}
            if args.recursive or args.search is not None:
                row["path"] = ref.path
            rows.append(row)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for r in rows:
        size = r["size"] if r["type"] == "file" else ""
        label = r.get("path") or r["name"]
        print(f"{r['drive'][:16]:16} {r['type']:4} {size!s:>9}  {r['modified']}  {label}")
