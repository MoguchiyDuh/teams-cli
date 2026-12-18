import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from .calendar import (
    cmd_calendar,
    cmd_calendars,
    cmd_create_event,
    cmd_delete_event,
    cmd_event,
    cmd_respond_event,
    cmd_update_event,
)
from .core import (
    CONFLICT_BEHAVIORS,
    cmd_auth_login,
    cmd_auth_password,
    cmd_auth_status,
    load_auth,
    shutdown,
)
from .education import (
    cmd_assignment,
    cmd_assignments,
    cmd_attach_work,
    cmd_classes,
    cmd_remove_work,
    cmd_submission,
    cmd_turn_in,
    cmd_undo_turn_in,
)
from .mail import (
    cmd_archive_mail,
    cmd_delete_mail,
    cmd_draft,
    cmd_folders,
    cmd_forward_mail,
    cmd_mail,
    cmd_mail_attachments,
    cmd_mail_download,
    cmd_mail_search,
    cmd_mail_thread,
    cmd_mark_mail,
    cmd_move_mail,
    cmd_read,
    cmd_reply_mail,
    cmd_send,
)
from .meetings import (
    cmd_call,
    cmd_calls,
    cmd_meeting,
    cmd_meeting_chat,
    cmd_meetings,
    cmd_recording_download,
    cmd_recordings,
    cmd_transcript,
)
from .storage import (
    cmd_copy_file,
    cmd_delete_file,
    cmd_download,
    cmd_drives,
    cmd_file_info,
    cmd_files,
    cmd_mkdir,
    cmd_move_file,
    cmd_recent_files,
    cmd_rename_file,
    cmd_shared_files,
    cmd_upload,
)
from .teams import (
    cmd_activity,
    cmd_channels,
    cmd_chats,
    cmd_delete_message,
    cmd_dm,
    cmd_edit_message,
    cmd_mark_read,
    cmd_messages,
    cmd_people,
    cmd_post,
    cmd_posts,
    cmd_react,
    cmd_reply,
    cmd_search,
    cmd_teams,
    cmd_unreact,
    cmd_unread,
)
from .watch import (
    cmd_watch_check,
    cmd_watch_init,
    cmd_watch_run,
    cmd_watch_status,
    cmd_watch_test_report,
    cmd_watch_test_telegram,
)


def add_common(sp: argparse.ArgumentParser,
               fn: Callable[[dict[str, Any], argparse.Namespace], Awaitable[None]]) -> None:
    sp.add_argument("--json", action="store_true", help="json output")
    sp.set_defaults(fn=fn)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="teams", description="MS Teams CLI (internal APIs + Graph)")
    p.add_argument("-V", "--version", action="version", version=f"teams {package_version()}")
    sub = p.add_subparsers(dest="cmd", required=True)

    auth_p = sub.add_parser("auth", help="auth operations")
    auth_sub = auth_p.add_subparsers(dest="auth_cmd", required=True)
    lg = auth_sub.add_parser("login", help="terminal password and MFA login")
    lg.add_argument("-u", "--user", default=None)
    lg.add_argument("--tenant", default=None, help="tenant id or domain (default: from email)")
    lg.add_argument("--mfa", choices=("auto", "push", "otp"), default="auto")
    lg.set_defaults(fn=cmd_auth_login)
    pw = auth_sub.add_parser("password", help="terminal password and MFA login")
    pw.add_argument("-u", "--user", default=None)
    pw.add_argument("--tenant", default=None, help="tenant id or domain (default: from email)")
    pw.add_argument("--mfa", choices=("auto", "push", "otp"), default="auto")
    pw.set_defaults(fn=cmd_auth_password)
    stat = auth_sub.add_parser("status", help="show token state")
    stat.set_defaults(fn=cmd_auth_status)
    sp = sub.add_parser("teams", help="list class teams")
    add_common(sp, cmd_teams)

    sp = sub.add_parser("channels", help="list channels of a team")
    sp.add_argument("team")
    add_common(sp, cmd_channels)

    sp = sub.add_parser("posts", help="read channel posts")
    sp.add_argument("team")
    sp.add_argument("channel", nargs="?", default="General")
    sp.add_argument("--limit", type=int, default=30)
    add_common(sp, cmd_posts)

    sp = sub.add_parser("chats", help="list recent chats")
    sp.add_argument("--limit", type=int, default=30)
    add_common(sp, cmd_chats)

    sp = sub.add_parser("messages", help="read conversation or channel messages")
    sp.add_argument("conversation")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--thread", default=None)
    add_common(sp, cmd_messages)

    sp = sub.add_parser("activity", help="read the activity feed")
    sp.add_argument("--limit", type=int, default=20)
    add_common(sp, cmd_activity)

    sp = sub.add_parser("search", help="search Teams messages")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=20)
    add_common(sp, cmd_search)

    sp = sub.add_parser("people", help="look up people")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=10)
    add_common(sp, cmd_people)

    sp = sub.add_parser("unread", help="list unread chats and channels")
    add_common(sp, cmd_unread)

    sp = sub.add_parser("dm", help="send a direct message (body from --body or stdin)")
    sp.add_argument("person")
    sp.add_argument("--body", default=None)
    add_common(sp, cmd_dm)

    sp = sub.add_parser("post", help="post to a conversation (body from --body or stdin)")
    sp.add_argument("conversation")
    sp.add_argument("--body", default=None)
    add_common(sp, cmd_post)

    sp = sub.add_parser("reply", help="reply in a channel thread (body from --body or stdin)")
    sp.add_argument("conversation")
    sp.add_argument("message")
    sp.add_argument("--body", default=None)
    add_common(sp, cmd_reply)

    sp = sub.add_parser("edit-message", help="edit your own message")
    sp.add_argument("conversation")
    sp.add_argument("message")
    sp.add_argument("--body", default=None)
    add_common(sp, cmd_edit_message)

    sp = sub.add_parser("delete-message", help="soft-delete your own message")
    sp.add_argument("conversation")
    sp.add_argument("message")
    add_common(sp, cmd_delete_message)

    sp = sub.add_parser("react", help="add a reaction")
    sp.add_argument("conversation")
    sp.add_argument("message")
    sp.add_argument("emoji")
    add_common(sp, cmd_react)

    sp = sub.add_parser("unreact", help="remove a reaction")
    sp.add_argument("conversation")
    sp.add_argument("message")
    sp.add_argument("emoji")
    add_common(sp, cmd_unreact)

    sp = sub.add_parser("mark-read", help="mark a conversation as read")
    sp.add_argument("conversation")
    add_common(sp, cmd_mark_read)

    sp = sub.add_parser("files", help="list/search/download team files")
    sp.add_argument("team")
    sp.add_argument("path", nargs="?", default="")
    sp.add_argument("-d", "--drive", default=None)
    sp.add_argument("-g", "--get", dest="get", default=None)
    sp.add_argument("-o", "--out", default=None)
    sp.add_argument("-r", "--recursive", action="store_true")
    sp.add_argument("--search", default=None)
    sp.add_argument("--limit", type=int, default=None)
    add_common(sp, cmd_files)

    sp = sub.add_parser("drives", help="list personal or team document libraries")
    sp.add_argument("team", nargs="?", default=None)
    add_common(sp, cmd_drives)

    sp = sub.add_parser("recent-files", help="list recently used files")
    sp.add_argument("--limit", type=int, default=50)
    add_common(sp, cmd_recent_files)

    sp = sub.add_parser("shared-files", help="list files shared with you")
    sp.add_argument("--limit", type=int, default=50)
    add_common(sp, cmd_shared_files)

    sp = sub.add_parser("file-info", help="show storage item metadata")
    sp.add_argument("target", nargs="?", default="", metavar="TARGET",
                    help="path or name substring; omit only with --item")
    sp.add_argument("--item", default=None)
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    add_common(sp, cmd_file_info)

    sp = sub.add_parser("download", help="download a storage item by path or id")
    sp.add_argument("target", nargs="?", default="", metavar="TARGET",
                    help="path or name substring; omit only with --item")
    sp.add_argument("--item", default=None)
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    sp.add_argument("-o", "--out", default=None)
    add_common(sp, cmd_download)

    sp = sub.add_parser("upload", help="upload a file (fixture-verified)")
    sp.add_argument("local")
    sp.add_argument("destination", nargs="?", default="")
    sp.add_argument("--name", default=None)
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    sp.add_argument("--conflict", default="fail", choices=CONFLICT_BEHAVIORS)
    sp.add_argument("--chunk-size", type=int, default=None)
    add_common(sp, cmd_upload)

    sp = sub.add_parser("mkdir", help="create a folder (fixture-verified)")
    sp.add_argument("path")
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    sp.add_argument("--conflict", default="fail", choices=CONFLICT_BEHAVIORS)
    add_common(sp, cmd_mkdir)

    sp = sub.add_parser("rename-file", help="rename an item (fixture-verified)")
    sp.add_argument("target")
    sp.add_argument("new_name")
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    add_common(sp, cmd_rename_file)

    sp = sub.add_parser("move-file", help="move an item (fixture-verified)")
    sp.add_argument("target")
    sp.add_argument("destination")
    sp.add_argument("--name", default=None)
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    add_common(sp, cmd_move_file)

    sp = sub.add_parser("copy-file", help="copy an item (fixture-verified)")
    sp.add_argument("target")
    sp.add_argument("destination")
    sp.add_argument("--name", default=None)
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    sp.add_argument("--conflict", default="fail", choices=CONFLICT_BEHAVIORS)
    add_common(sp, cmd_copy_file)

    sp = sub.add_parser("delete-file", help="delete an item (fixture-verified)")
    sp.add_argument("target")
    sp.add_argument("--team", default=None)
    sp.add_argument("-d", "--drive", default=None)
    sp.add_argument("--if-match", dest="if_match", default=None)
    add_common(sp, cmd_delete_file)

    sp = sub.add_parser("assignments", help="list assignments")
    sp.add_argument("--limit", type=int, default=15)
    sp.add_argument("--classes", action="store_true")
    add_common(sp, cmd_assignments)

    sp = sub.add_parser("classes", help="list education classes")
    add_common(sp, cmd_classes)

    sp = sub.add_parser("assignment", help="show one assignment")
    sp.add_argument("selector")
    add_common(sp, cmd_assignment)

    sp = sub.add_parser("submission", help="show your submission for an assignment")
    sp.add_argument("selector")
    add_common(sp, cmd_submission)

    sp = sub.add_parser("turn-in", help="turn in an assignment (fixture-verified)")
    sp.add_argument("selector")
    add_common(sp, cmd_turn_in)

    sp = sub.add_parser("undo-turn-in", help="undo a turn-in (fixture-verified)")
    sp.add_argument("selector")
    add_common(sp, cmd_undo_turn_in)

    sp = sub.add_parser("attach-work", help="attach a file to your submission (fixture-verified)")
    sp.add_argument("selector")
    sp.add_argument("file")
    sp.add_argument("--name", default=None)
    sp.add_argument("--conflict", default="rename", choices=CONFLICT_BEHAVIORS)
    add_common(sp, cmd_attach_work)

    sp = sub.add_parser("remove-work", help="remove a working resource (fixture-verified)")
    sp.add_argument("selector")
    sp.add_argument("resource")
    add_common(sp, cmd_remove_work)

    sp = sub.add_parser("mail", help="list mailbox messages")
    sp.add_argument("--folder", default="inbox")
    sp.add_argument("--limit", type=int, default=15)
    sp.add_argument("--unread", action="store_true")
    add_common(sp, cmd_mail)

    sp = sub.add_parser("folders", help="list mailbox folders")
    add_common(sp, cmd_folders)

    sp = sub.add_parser("read", help="read a message by list position or id")
    sp.add_argument("index", nargs="?", type=int, default=1)
    sp.add_argument("--folder", default="inbox")
    sp.add_argument("--id", default=None)
    sp.add_argument("--headers", action="store_true")
    add_common(sp, cmd_read)

    sp = sub.add_parser("mail-search", help="search the mailbox")
    sp.add_argument("query")
    sp.add_argument("--folder", default=None)
    sp.add_argument("--limit", type=int, default=20)
    add_common(sp, cmd_mail_search)

    sp = sub.add_parser("mail-thread", help="read a conversation")
    sp.add_argument("selector", nargs="?", default="")
    sp.add_argument("--conversation", default=None)
    sp.add_argument("--limit", type=int, default=50)
    add_common(sp, cmd_mail_thread)

    sp = sub.add_parser("mail-attachments", help="list message attachment metadata")
    sp.add_argument("message")
    add_common(sp, cmd_mail_attachments)

    sp = sub.add_parser("mail-download", help="download one message attachment")
    sp.add_argument("message")
    sp.add_argument("attachment")
    sp.add_argument("-o", "--out", default=None)
    add_common(sp, cmd_mail_download)

    sp = sub.add_parser("send", help="send an email (body from --body or stdin)")
    sp.add_argument("to")
    sp.add_argument("-s", "--subject", default="(no subject)")
    sp.add_argument("--body", default=None)
    sp.add_argument("--cc", action="append", default=None)
    sp.add_argument("--bcc", action="append", default=None)
    sp.add_argument("--attach", action="append", default=None)
    sp.add_argument("--html", action="store_true")
    add_common(sp, cmd_send)

    sp = sub.add_parser("draft", help="create a draft email (fixture-verified)")
    sp.add_argument("to")
    sp.add_argument("-s", "--subject", default="(no subject)")
    sp.add_argument("--body", default=None)
    sp.add_argument("--cc", action="append", default=None)
    sp.add_argument("--bcc", action="append", default=None)
    sp.add_argument("--attach", action="append", default=None)
    sp.add_argument("--html", action="store_true")
    add_common(sp, cmd_draft)

    sp = sub.add_parser("reply-mail", help="reply to a message (fixture-verified)")
    sp.add_argument("message")
    sp.add_argument("--body", default=None)
    sp.add_argument("--all", action="store_true")
    add_common(sp, cmd_reply_mail)

    sp = sub.add_parser("reply-all", help="reply to all recipients (fixture-verified)")
    sp.add_argument("message")
    sp.add_argument("--body", default=None)
    sp.set_defaults(all=True)
    add_common(sp, cmd_reply_mail)

    sp = sub.add_parser("forward-mail", help="forward a message (fixture-verified)")
    sp.add_argument("message")
    sp.add_argument("to")
    sp.add_argument("--body", default=None)
    add_common(sp, cmd_forward_mail)

    sp = sub.add_parser("mark-mail", help="mark a message read or unread (fixture-verified)")
    sp.add_argument("message")
    sp.add_argument("state", choices=("read", "unread"))
    add_common(sp, cmd_mark_mail)

    sp = sub.add_parser("move-mail", help="move a message to a folder (fixture-verified)")
    sp.add_argument("message")
    sp.add_argument("folder")
    add_common(sp, cmd_move_mail)

    sp = sub.add_parser("archive-mail", help="archive a message (fixture-verified)")
    sp.add_argument("message")
    add_common(sp, cmd_archive_mail)

    sp = sub.add_parser("delete-mail", help="delete a message (fixture-verified)")
    sp.add_argument("message")
    add_common(sp, cmd_delete_mail)

    sp = sub.add_parser("calendars", help="list calendars")
    add_common(sp, cmd_calendars)

    sp = sub.add_parser("calendar", help="calendar events")
    sp.add_argument("--days", type=int, default=7)
    sp.add_argument("--past", type=int, default=0)
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--calendar", default=None)
    sp.add_argument("--detail", action="store_true")
    add_common(sp, cmd_calendar)

    sp = sub.add_parser("event", help="show one event")
    sp.add_argument("selector")
    sp.add_argument("--calendar", default=None)
    add_common(sp, cmd_event)

    sp = sub.add_parser("create-event", help="create an event (fixture-verified)")
    sp.add_argument("--subject", default=None)
    sp.add_argument("--start", default=None)
    sp.add_argument("--end", default=None)
    sp.add_argument("--body", default=None)
    sp.add_argument("--location", default=None)
    sp.add_argument("--timezone", default="UTC")
    sp.add_argument("--attendee", action="append", default=None)
    sp.add_argument("--calendar", default=None)
    online = sp.add_mutually_exclusive_group()
    online.add_argument("--online", dest="online", action="store_true")
    online.add_argument("--no-online", dest="online", action="store_false")
    sp.set_defaults(online=None)
    allday = sp.add_mutually_exclusive_group()
    allday.add_argument("--all-day", dest="all_day", action="store_true")
    allday.add_argument("--timed", dest="all_day", action="store_false")
    sp.set_defaults(all_day=None)
    add_common(sp, cmd_create_event)

    sp = sub.add_parser("update-event", help="update an event (fixture-verified)")
    sp.add_argument("selector")
    sp.add_argument("--subject", default=None)
    sp.add_argument("--start", default=None)
    sp.add_argument("--end", default=None)
    sp.add_argument("--body", default=None)
    sp.add_argument("--location", default=None)
    sp.add_argument("--timezone", default="UTC")
    sp.add_argument("--attendee", action="append", default=None)
    sp.add_argument("--calendar", default=None)
    online = sp.add_mutually_exclusive_group()
    online.add_argument("--online", dest="online", action="store_true")
    online.add_argument("--no-online", dest="online", action="store_false")
    sp.set_defaults(online=None)
    allday = sp.add_mutually_exclusive_group()
    allday.add_argument("--all-day", dest="all_day", action="store_true")
    allday.add_argument("--timed", dest="all_day", action="store_false")
    sp.set_defaults(all_day=None)
    add_common(sp, cmd_update_event)

    sp = sub.add_parser("delete-event", help="delete an event (fixture-verified)")
    sp.add_argument("selector")
    sp.add_argument("--calendar", default=None)
    add_common(sp, cmd_delete_event)

    sp = sub.add_parser("respond-event", help="accept, tentative, or decline (fixture-verified)")
    sp.add_argument("selector")
    sp.add_argument("response", choices=("accept", "tentative", "decline"))
    sp.add_argument("--body", default=None)
    sp.add_argument("--calendar", default=None)
    add_common(sp, cmd_respond_event)

    sp = sub.add_parser("meetings", help="list Teams meetings")
    sp.add_argument("--days", type=int, default=7)
    sp.add_argument("--past", type=int, default=0)
    sp.add_argument("--limit", type=int, default=50)
    add_common(sp, cmd_meetings)

    sp = sub.add_parser("meeting", help="show one Teams meeting")
    sp.add_argument("selector")
    add_common(sp, cmd_meeting)

    sp = sub.add_parser("meeting-chat", help="read a meeting chat")
    sp.add_argument("selector")
    sp.add_argument("--limit", type=int, default=50)
    add_common(sp, cmd_meeting_chat)

    sp = sub.add_parser("transcript", help="read a meeting transcript")
    sp.add_argument("selector")
    add_common(sp, cmd_transcript)

    sp = sub.add_parser("recordings", help="list meeting recordings")
    sp.add_argument("selector")
    add_common(sp, cmd_recordings)

    sp = sub.add_parser("recording-download", help="download a meeting recording")
    sp.add_argument("meeting")
    sp.add_argument("recording")
    sp.add_argument("-o", "--out", default=None)
    add_common(sp, cmd_recording_download)

    sp = sub.add_parser("calls", help="list Teams call history")
    sp.add_argument("--limit", type=int, default=50)
    add_common(sp, cmd_calls)

    sp = sub.add_parser("call", help="show one Teams call")
    sp.add_argument("selector")
    add_common(sp, cmd_call)

    watch_p = sub.add_parser("watch", help="daily subject + mail digest to Telegram")
    watch_sub = watch_p.add_subparsers(dest="watch_cmd", required=True)
    sp = watch_sub.add_parser("init", help="write a config template, or record a silent baseline")
    sp.set_defaults(fn=cmd_watch_init)
    sp = watch_sub.add_parser("run", help="diff against the last run and send the digest")
    sp.add_argument("--dry-run", action="store_true", help="print the report; do not send or save")
    sp.add_argument("--no-llm", action="store_true", help="skip the opencode summary")
    sp.add_argument("--print", action="store_true", help="also print the report")
    sp.add_argument("--json", action="store_true", help="print the raw changes as json")
    sp.set_defaults(fn=cmd_watch_run)
    sp = watch_sub.add_parser("check", help="resolve configured subjects, channels and folders")
    sp.set_defaults(fn=cmd_watch_check)
    sp = watch_sub.add_parser("status", help="show config and saved state")
    sp.set_defaults(fn=cmd_watch_status, no_auth=True)
    sp = watch_sub.add_parser("test-telegram", help="send a test message")
    sp.set_defaults(fn=cmd_watch_test_telegram, no_auth=True)
    sp = watch_sub.add_parser("test-report", help="send a digest built from sample data")
    sp.add_argument("--no-llm", action="store_true", help="skip the opencode summary")
    sp.add_argument("--dry-run", action="store_true", help="print instead of sending")
    sp.set_defaults(fn=cmd_watch_test_report, no_auth=True)

    return p


async def dispatch(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "auth":
            await args.fn(args)
            return
        await args.fn({} if getattr(args, "no_auth", False) else load_auth(), args)
    finally:
        await shutdown()


def package_version() -> str:
    try:
        return version("teams-cli")
    except PackageNotFoundError:
        return "dev"


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    asyncio.run(dispatch(argv))


if __name__ == "__main__":
    main()
