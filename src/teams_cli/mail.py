import argparse
import base64
import json
import mimetypes
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from .core import (
    GRAPH_BASE,
    MAX_SIMPLE_ATTACHMENT,
    MAX_TRAVERSE_FOLDERS,
    MAX_WRITE_REQUEST,
    MESSAGE_ID_RE,
    SCOPE_GRAPH,
    die,
    fetch_to,
    fold,
    graph_detail,
    graph_fetch,
    graph_page,
    limit_value,
    local_download_name,
    quote_segment,
    token,
)
from .teams import require_body, strip_html

MAIL_FOLDER_SELECT = ("id,displayName,parentFolderId,childFolderCount,unreadItemCount,"
                      "totalItemCount,isHidden")
MAIL_LIST_SELECT = ("id,subject,from,sender,toRecipients,ccRecipients,receivedDateTime,"
                    "sentDateTime,isRead,hasAttachments,bodyPreview,conversationId,"
                    "parentFolderId,webLink,importance,isDraft")
MAIL_DETAIL_SELECT = MAIL_LIST_SELECT + ",body,internetMessageId"
MAIL_HEADER_SELECT = MAIL_DETAIL_SELECT + ",internetMessageHeaders"
WELL_KNOWN_FOLDERS = ("inbox", "archive", "drafts", "sentitems", "deleteditems", "junkemail",
                      "outbox", "conversationhistory", "clutter", "scheduled", "msgfolderroot",
                      "recoverableitemsdeletions", "searchfolders")

async def mail_folders(a: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    queue: list[tuple[str, str]] = [("", "")]
    seen: set[str] = set()
    while queue:
        folder_id, parent = queue.pop(0)
        path = (f"/me/mailFolders/{quote_segment(folder_id)}/childFolders"
                if folder_id else "/me/mailFolders")
        path += f"?includeHiddenFolders=true&$top=100&$select={MAIL_FOLDER_SELECT}"
        for raw in await graph_page(a, path):
            fid = str(raw.get("id") or "")
            if not fid or fid in seen:
                continue
            seen.add(fid)
            if len(seen) > MAX_TRAVERSE_FOLDERS:
                die("folder traversal exceeded limit")
            name = str(raw.get("displayName") or "")
            row = {**raw, "path": f"{parent}/{name}".strip("/")}
            rows.append(row)
            if int(raw.get("childFolderCount") or 0) > 0:
                queue.append((fid, row["path"]))
    return rows


def legacy_address(raw: Any) -> dict[str, str]:
    email = (raw or {}).get("emailAddress") if isinstance(raw, dict) else {}
    email = email if isinstance(email, dict) else {}
    return {"Name": str(email.get("name") or ""), "Address": str(email.get("address") or "")}


def legacy_recipients(rows: Any) -> list[dict[str, Any]]:
    return [{"EmailAddress": legacy_address(r)} for r in rows or [] if isinstance(r, dict)]


def legacy_folder(folder: dict[str, Any]) -> dict[str, Any]:
    return {
        "Id": folder.get("id"),
        "DisplayName": folder.get("displayName", ""),
        "ParentFolderId": folder.get("parentFolderId", ""),
        "ChildFolderCount": folder.get("childFolderCount", 0),
        "UnreadItemCount": folder.get("unreadItemCount", 0),
        "TotalItemCount": folder.get("totalItemCount", 0),
        "IsHidden": bool(folder.get("isHidden")),
        "WellKnownName": folder.get("wellKnownName", ""),
        "Path": folder.get("path", ""),
    }


def legacy_message(message: dict[str, Any]) -> dict[str, Any]:
    body = message.get("body") or {}
    out: dict[str, Any] = {
        "Id": message.get("id"),
        "Subject": message.get("subject", ""),
        "From": {"EmailAddress": legacy_address(message.get("from"))} if message.get("from") else None,
        "Sender": ({"EmailAddress": legacy_address(message.get("sender"))}
                   if message.get("sender") else None),
        "ToRecipients": legacy_recipients(message.get("toRecipients")),
        "CcRecipients": legacy_recipients(message.get("ccRecipients")),
        "BccRecipients": legacy_recipients(message.get("bccRecipients")),
        "ReceivedDateTime": message.get("receivedDateTime", ""),
        "SentDateTime": message.get("sentDateTime", ""),
        "IsRead": bool(message.get("isRead")),
        "HasAttachments": bool(message.get("hasAttachments")),
        "IsDraft": bool(message.get("isDraft")),
        "Importance": message.get("importance", ""),
        "BodyPreview": message.get("bodyPreview", ""),
        "Body": {"ContentType": body.get("contentType", ""),
                 "Content": body.get("content", "")},
        "ConversationId": message.get("conversationId", ""),
        "InternetMessageId": message.get("internetMessageId", ""),
        "ParentFolderId": message.get("parentFolderId", ""),
        "WebLink": message.get("webLink", ""),
    }
    headers = message.get("internetMessageHeaders")
    if isinstance(headers, list):
        out["InternetMessageHeaders"] = headers
    return out


async def resolve_folder(a: dict[str, Any], sel: str) -> dict[str, Any]:
    target = fold(sel or "inbox")
    if target in WELL_KNOWN_FOLDERS:
        return {"id": target, "displayName": sel or "inbox", "path": sel or "inbox"}
    folders = await mail_folders(a)
    exact = [f for f in folders if sel and sel == str(f.get("id") or "")]
    if exact:
        return exact[0]
    folded = [f for f in folders
              if target in (fold(str(f.get("path") or "")), fold(str(f.get("displayName") or "")))]
    hits = folded or [f for f in folders
                      if target in fold(str(f.get("path") or ""))
                      or target in fold(str(f.get("displayName") or ""))]
    if not hits:
        known = ", ".join(sorted(str(f.get("path") or "?") for f in folders))
        die(f"folder not found: {sel} — known: {known}")
    if len(hits) > 1:
        for f in hits:
            print(f"amb: {f.get('id')}  {f.get('path', '')}", file=sys.stderr)
        die("matches multiple folders, be specific")
    return hits[0]


async def folder_destination(a: dict[str, Any], sel: str) -> dict[str, Any]:
    folder = await resolve_folder(a, sel)
    alias = str(folder.get("id") or "")
    if alias in WELL_KNOWN_FOLDERS:
        st, _, raw = await graph_fetch(a, f"/me/mailFolders/{quote_segment(alias)}"
                                    "?$select=id,displayName,parentFolderId")
        if st != 200 or not isinstance(raw, dict):
            die(f"folder not found: {sel}")
        return {**raw, "path": folder.get("path")}
    return folder


async def fetch_message(a: dict[str, Any], message_id: str,
                  select: str = MAIL_LIST_SELECT) -> dict[str, Any] | None:
    path = (f"/me/messages/{quote_segment(message_id)}"
            f"?$select={urllib.parse.quote(select, safe=',')}")
    st, _, raw = await graph_fetch(a, path)
    if st == 200 and isinstance(raw, dict):
        return raw
    if st in (400, 404):
        return None
    die(f"mail request failed: {st}{graph_detail(raw)}")


async def resolve_message(a: dict[str, Any], sel: str,
                    folder: dict[str, Any] | None = None) -> dict[str, Any]:
    if MESSAGE_ID_RE.fullmatch(sel):
        found = await fetch_message(a, sel)
        if found is not None:
            return found
    scope = (f"/me/mailFolders/{quote_segment(str(folder['id']))}/messages"
             if folder else "/me/messages")
    qs = urllib.parse.urlencode({"$top": "100", "$orderby": "receivedDateTime desc",
                                 "$select": MAIL_LIST_SELECT})
    rows = await graph_page(a, f"{scope}?{qs}", 200)
    exact = [m for m in rows if fold(sel) == fold(str(m.get("subject") or ""))]
    hits = exact or [m for m in rows if fold(sel) in fold(str(m.get("subject") or ""))]
    if not hits:
        die(f"message not found: {sel}")
    if len(hits) > 1:
        for m in hits:
            print(f"amb: {m.get('id')}  {str(m.get('receivedDateTime') or '')[:10]}"
                  f"  {m.get('subject', '')}", file=sys.stderr)
        die("matches multiple messages, be specific")
    return hits[0]


async def mail_call(a: dict[str, Any], path: str, method: str = "GET", payload: Any = None,
              ok: tuple[int, ...] = (200, 201, 202, 204)) -> tuple[int, dict[str, str], Any]:
    st, rh, raw = await graph_fetch(a, path, method, payload)
    if st not in ok:
        die(f"mail request failed: {st}{graph_detail(raw)}")
    return st, rh, raw


def email_address(value: str) -> str:
    addr = value.strip()
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", addr):
        die(f"invalid email address: {value}")
    return addr


def mail_recipients(values: list[str] | None) -> list[dict[str, Any]]:
    return [{"emailAddress": {"address": email_address(v)}} for v in values or []]


def mail_attachments_payload(paths: list[str] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw_path in paths or []:
        local = Path(raw_path)
        if not local.is_file():
            die(f"attachment not found: {raw_path}")
        ctype = mimetypes.guess_type(local.name)[0] or "application/octet-stream"
        out.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": local.name,
            "contentType": ctype,
            "contentBytes": base64.b64encode(local.read_bytes()).decode(),
        })
    return out


def mail_message_payload(args: argparse.Namespace, text: str) -> dict[str, Any]:
    message: dict[str, Any] = {
        "subject": args.subject,
        "body": {"contentType": "HTML" if getattr(args, "html", False) else "Text",
                 "content": text},
        "toRecipients": mail_recipients([args.to]),
    }
    cc = mail_recipients(getattr(args, "cc", None))
    bcc = mail_recipients(getattr(args, "bcc", None))
    if cc:
        message["ccRecipients"] = cc
    if bcc:
        message["bccRecipients"] = bcc
    attachments = mail_attachments_payload(getattr(args, "attach", None))
    if attachments:
        message["attachments"] = attachments
    return message


async def cmd_folders(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = [legacy_folder(f) for f in await mail_folders(a)]
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for f in sorted(rows, key=lambda x: str(x.get("Path") or "").lower()):
        print(f"{f.get('Path', '?'):24} {f.get('UnreadItemCount', 0):>5} unread"
              f" {f.get('TotalItemCount', 0):>6} total  {str(f.get('Id'))[:16]}")


async def mail_rows(a: dict[str, Any], folder: dict[str, Any], args: argparse.Namespace
              ) -> list[dict[str, Any]]:
    qs: dict[str, str] = {"$top": "100", "$select": MAIL_LIST_SELECT}
    if args.unread:
        qs["$filter"] = "isRead eq false"
    else:
        qs["$orderby"] = "receivedDateTime desc"
    path = (f"/me/mailFolders/{quote_segment(str(folder['id']))}/messages?"
            f"{urllib.parse.urlencode(qs)}")
    return await graph_page(a, path, limit_value(args.limit))


async def cmd_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    folder = await resolve_folder(a, args.folder)
    rows = await mail_rows(a, folder, args)
    if args.json:
        print(json.dumps([legacy_message(m) for m in rows], indent=1))
        return
    if not rows:
        print(f"({args.folder or 'inbox'}: no messages)")
        return
    for m in rows:
        frm = str((legacy_address(m.get("from")).get("Name")) or "?")
        mark = " " if m.get("isRead") else "*"
        ts = str(m.get("receivedDateTime", ""))[:16].replace("T", " ")
        print(f"{mark} {ts}  {frm[:24]:24}  {str(m.get('subject', ''))[:58]}")


async def cmd_read(a: dict[str, Any], args: argparse.Namespace) -> None:
    select = MAIL_HEADER_SELECT if args.headers else MAIL_DETAIL_SELECT
    if args.id:
        message = await fetch_message(a, args.id, select)
        if message is None:
            die(f"message not found: {args.id}")
    else:
        folder = await resolve_folder(a, args.folder)
        if args.index < 1:
            die("index must be positive")
        qs = urllib.parse.urlencode({"$top": str(args.index), "$select": select,
                                     "$orderby": "receivedDateTime desc"})
        rows = await graph_page(a, f"/me/mailFolders/{quote_segment(str(folder['id']))}"
                               f"/messages?{qs}", args.index)
        if len(rows) < args.index:
            die(f"no message #{args.index} in {args.folder or 'inbox'}")
        message = rows[args.index - 1]
    if args.json:
        print(json.dumps(legacy_message(message), indent=1))
        return
    frm = legacy_address(message.get("from"))
    ts = str(message.get("receivedDateTime", ""))[:16].replace("T", " ")
    print(f"From: {frm.get('Name') or '?'} <{frm.get('Address') or '?'}>")
    print(f"Date: {ts}")
    print(f"Subject: {message.get('subject', '')}")
    print()
    if args.headers:
        for h in message.get("internetMessageHeaders") or []:
            if isinstance(h, dict):
                print(f"{h.get('name', '')}: {h.get('value', '')}")
        print()
    print(strip_html(str((message.get("body") or {}).get("content", ""))))


async def cmd_mail_search(a: dict[str, Any], args: argparse.Namespace) -> None:
    query = args.query.replace('"', "").strip()
    if not query:
        die("search query required")
    scope = "/me/messages"
    if args.folder:
        folder = await resolve_folder(a, args.folder)
        scope = f"/me/mailFolders/{quote_segment(str(folder['id']))}/messages"
    qs = urllib.parse.urlencode({"$top": "100", "$select": MAIL_LIST_SELECT,
                                 "$search": f'"{query}"'})
    rows = await graph_page(a, f"{scope}?{qs}", limit_value(args.limit))
    if args.json:
        print(json.dumps([legacy_message(m) for m in rows], indent=1))
        return
    for m in rows:
        ts = str(m.get("receivedDateTime", ""))[:16].replace("T", " ")
        frm = str(legacy_address(m.get("from")).get("Name") or "?")
        print(f"{ts}  {frm[:20]:20}  {str(m.get('subject', ''))[:56]}")


async def cmd_mail_thread(a: dict[str, Any], args: argparse.Namespace) -> None:
    conversation = args.conversation or ""
    if not conversation:
        if not args.selector:
            die("message selector or --conversation required")
        message = await resolve_message(a, args.selector)
        conversation = str(message.get("conversationId") or "")
        if not conversation:
            die("message has no conversation id")
    escaped = conversation.replace("'", "''")
    qs = urllib.parse.urlencode({"$top": "100", "$select": MAIL_LIST_SELECT,
                                 "$filter": f"conversationId eq '{escaped}'"})
    rows = await graph_page(a, f"/me/messages?{qs}", limit_value(args.limit))
    rows.sort(key=lambda m: str(m.get("receivedDateTime") or ""))
    if args.json:
        print(json.dumps([legacy_message(m) for m in rows], indent=1))
        return
    for m in rows:
        frm = str(legacy_address(m.get("from")).get("Name") or "?")
        ts = str(m.get("receivedDateTime", ""))[:16].replace("T", " ")
        print(f"{ts}  {frm[:20]:20}  {str(m.get('subject', ''))[:52]}  {m.get('id', '')}")


ATTACHMENT_KINDS = ("fileAttachment", "itemAttachment", "referenceAttachment")


def attachment_kind(raw: dict[str, Any]) -> str:
    tag = str(raw.get("@odata.type") or "")
    if tag:
        kind = tag.rsplit(".", 1)[-1]
        return kind if kind in ATTACHMENT_KINDS else "unknown"
    if raw.get("sourceUrl"):
        return "referenceAttachment"
    if isinstance(raw.get("item"), dict):
        return "itemAttachment"
    return "unknown"


async def message_attachments(a: dict[str, Any], message_id: str) -> list[dict[str, Any]]:
    select = "id,name,contentType,size,isInline,lastModifiedDateTime"
    return await graph_page(a, f"/me/messages/{quote_segment(message_id)}/attachments"
                         f"?$top=100&$select={select}")


async def attachment_detail(a: dict[str, Any], message_id: str,
                      raw: dict[str, Any]) -> dict[str, Any]:
    kind = attachment_kind(raw)
    row: dict[str, Any] = {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "contentType": raw.get("contentType"),
        "size": raw.get("size"),
        "isInline": bool(raw.get("isInline")),
        "type": kind,
        "@odata.type": raw.get("@odata.type"),
    }
    base = (f"/me/messages/{quote_segment(message_id)}/attachments/"
            f"{quote_segment(str(raw.get('id') or ''))}")
    if kind == "referenceAttachment":
        st, _, detail = await graph_fetch(a, base)
        if st == 200 and isinstance(detail, dict) and detail.get("sourceUrl"):
            row["sourceUrl"] = detail["sourceUrl"]
    elif kind == "itemAttachment":
        expand = urllib.parse.quote("microsoft.graph.itemattachment/item", safe="/")
        st, _, detail = await graph_fetch(a, f"{base}?$expand={expand}")
        item = detail.get("item") if isinstance(detail, dict) else None
        if isinstance(item, dict):
            row["item"] = {
                "type": str(item.get("@odata.type") or "").rsplit(".", 1)[-1],
                "subject": item.get("subject") or item.get("displayName") or "",
            }
    return row


def resolve_attachment(rows: list[dict[str, Any]], sel: str) -> dict[str, Any]:
    target = fold(sel)
    exact = [r for r in rows if sel == str(r.get("id") or "")]
    if exact:
        return exact[0]
    folded = [r for r in rows if target == fold(str(r.get("name") or ""))]
    hits = folded or [r for r in rows if target in fold(str(r.get("name") or ""))]
    if not hits:
        die(f"attachment not found: {sel}")
    if len(hits) > 1:
        for r in hits:
            print(f"amb: {r.get('id')}  {r.get('name', '')}", file=sys.stderr)
        die("matches multiple attachments, be specific")
    return hits[0]


async def cmd_mail_attachments(a: dict[str, Any], args: argparse.Namespace) -> None:
    message = await resolve_message(a, args.message)
    message_id = str(message.get("id") or "")
    rows = [await attachment_detail(a, message_id, r) for r in await message_attachments(a, message_id)]
    if args.json:
        print(json.dumps({"messageId": message.get("id"), "attachments": rows}, indent=1))
        return
    if not rows:
        print("(no attachments)")
        return
    for r in rows:
        print(f"{r['size'] or 0:>9}  {str(r['contentType'] or '')[:24]:24}  "
              f"{str(r['name'] or '')[:48]:48}  {r['id']}  [{r['type']}]")


async def download_attachment(a: dict[str, Any], message_id: str, attachment: dict[str, Any],
                        out: Path) -> tuple[int, int, str]:
    kind = attachment_kind(attachment)
    if kind == "referenceAttachment":
        die("reference attachment has no downloadable content")
    if kind not in ("fileAttachment", "itemAttachment"):
        die(f"unsupported attachment type: {kind}")
    url = (f"{GRAPH_BASE}/me/messages/{quote_segment(message_id)}/attachments/"
           f"{quote_segment(str(attachment.get('id') or ''))}/$value")
    headers = {"Authorization": f"Bearer {await token(a, 'graph', SCOPE_GRAPH)}"}
    return await fetch_to(url, out, headers)


async def cmd_mail_download(a: dict[str, Any], args: argparse.Namespace) -> None:
    message = await resolve_message(a, args.message)
    message_id = str(message.get("id") or "")
    attachments = await message_attachments(a, message_id)
    attachment = resolve_attachment(attachments, args.attachment)
    kind = attachment_kind(attachment)
    if kind == "referenceAttachment":
        detail = await attachment_detail(a, message_id, attachment)
        source = detail.get("sourceUrl")
        die("reference attachment has no downloadable content"
            + (f": {source}" if source else ""))
    if kind not in ("fileAttachment", "itemAttachment"):
        die(f"unsupported attachment type: {kind}; "
            "only file and item attachments have downloadable content")
    name = local_download_name(str(attachment.get("name") or "attachment"))
    out = Path(args.out) if args.out else Path(name)
    if out.is_dir():
        out = out / name
    status, count, digest = await download_attachment(a, message_id, attachment, out)
    if args.json:
        print(json.dumps({"file": str(out), "name": attachment.get("name"),
                          "bytes": count, "sha256": digest, "status": status,
                          "type": kind, "messageId": message_id}, indent=1))
        return
    print(f"{out} ({count} bytes)")


def preflight_attachment_sizes(paths: list[str] | None) -> None:
    for raw in paths or []:
        local = Path(raw)
        if local.is_file() and local.stat().st_size >= MAX_SIMPLE_ATTACHMENT:
            die(f"attachment too large for a single request: {raw} "
                f"({local.stat().st_size} bytes); the simple attachment limit is 3 MB, "
                "larger files require an upload session")


def preflight_request_size(body: Any, request: str) -> None:
    size = len(json.dumps(body).encode())
    if size > MAX_WRITE_REQUEST:
        die(f"{request} request too large: {size} bytes; the Graph write limit is 4 MB")


async def cmd_send(a: dict[str, Any], args: argparse.Namespace) -> None:
    text = require_body(args)
    preflight_attachment_sizes(getattr(args, "attach", None))
    message = mail_message_payload(args, text)
    body = {"message": message, "saveToSentItems": True}
    preflight_request_size(body, "sendMail")
    st, _, _ = await mail_call(a, "/me/sendMail", "POST", body, ok=(200, 202))
    if args.json:
        print(json.dumps({"status": st, "to": [r["emailAddress"]["address"]
                                               for r in message["toRecipients"]]}, indent=1))
        return
    print(f"sent to {args.to}")


async def cmd_draft(a: dict[str, Any], args: argparse.Namespace) -> None:
    text = require_body(args)
    preflight_attachment_sizes(getattr(args, "attach", None))
    message = mail_message_payload(args, text)
    preflight_request_size(message, "draft")
    st, _, raw = await mail_call(a, "/me/messages", "POST", message, ok=(200, 201))
    draft_id = str((raw or {}).get("id") or "") if isinstance(raw, dict) else ""
    if not draft_id:
        die("draft creation returned no id")
    if args.json:
        print(json.dumps({"status": st, "id": draft_id,
                          "webLink": (raw or {}).get("webLink") if isinstance(raw, dict) else None},
                         indent=1))
        return
    print(f"draft saved {draft_id}")


async def cmd_reply_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    message = await resolve_message(a, args.message)
    text = require_body(args)
    action = "replyAll" if args.all else "reply"
    st, _, _ = await mail_call(a, f"/me/messages/{quote_segment(str(message.get('id')))}/{action}",
                         "POST", {"comment": text}, ok=(200, 202))
    if args.json:
        print(json.dumps({"status": st, "messageId": message.get("id"),
                          "action": action}, indent=1))
        return
    print(f"{'replied to all on' if args.all else 'replied to'} {str(message.get('subject') or '')[:60]}")


async def cmd_forward_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    recipients = mail_recipients([args.to])
    text = require_body(args)
    message = await resolve_message(a, args.message)
    payload = {"comment": text, "toRecipients": recipients}
    st, _, _ = await mail_call(a, f"/me/messages/{quote_segment(str(message.get('id')))}/forward",
                         "POST", payload, ok=(200, 202))
    if args.json:
        print(json.dumps({"status": st, "messageId": message.get("id"),
                          "to": args.to}, indent=1))
        return
    print(f"forwarded to {args.to}")


async def cmd_mark_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    if args.state not in ("read", "unread"):
        die("state must be read or unread")
    message = await resolve_message(a, args.message)
    st, _, _ = await mail_call(a, f"/me/messages/{quote_segment(str(message.get('id')))}",
                         "PATCH", {"isRead": args.state == "read"}, ok=(200,))
    if args.json:
        print(json.dumps({"status": st, "messageId": message.get("id"),
                          "isRead": args.state == "read"}, indent=1))
        return
    print(f"marked {args.state}: {str(message.get('subject') or '')[:60]}")


async def move_message(a: dict[str, Any], message: dict[str, Any],
                folder: dict[str, Any]) -> tuple[int, Any]:
    return await mail_call(a, f"/me/messages/{quote_segment(str(message.get('id')))}/move",
                     "POST", {"destinationId": str(folder["id"])}, ok=(200, 201))


async def cmd_move_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    folder = await folder_destination(a, args.folder)
    message = await resolve_message(a, args.message)
    st, _, raw = await move_message(a, message, folder)
    if args.json:
        print(json.dumps({"status": st, "messageId": message.get("id"),
                          "folderId": folder.get("id"), "id": (raw or {}).get("id")
                          if isinstance(raw, dict) else None}, indent=1))
        return
    print(f"moved to {folder.get('path') or folder.get('displayName')}")


async def cmd_archive_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    folder = await folder_destination(a, "archive")
    message = await resolve_message(a, args.message)
    if str(message.get("parentFolderId") or "") == str(folder.get("id") or ""):
        if args.json:
            print(json.dumps({"status": 200, "messageId": message.get("id"),
                              "folderId": folder.get("id"), "archived": True}, indent=1))
            return
        print("already archived")
        return
    st, _, _ = await move_message(a, message, folder)
    if args.json:
        print(json.dumps({"status": st, "messageId": message.get("id"),
                          "folderId": folder.get("id"), "archived": True}, indent=1))
        return
    print("archived")


async def cmd_delete_mail(a: dict[str, Any], args: argparse.Namespace) -> None:
    message = await resolve_message(a, args.message)
    st, _, _ = await mail_call(a, f"/me/messages/{quote_segment(str(message.get('id')))}",
                         "DELETE", ok=(200, 204))
    if args.json:
        print(json.dumps({"status": st, "messageId": message.get("id")}, indent=1))
        return
    print(f"deleted {str(message.get('subject') or '')[:60]}")
