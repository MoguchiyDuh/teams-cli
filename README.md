# teams-cli

[![CI](https://github.com/MoguchiyDuh/teams-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/MoguchiyDuh/teams-cli/actions/workflows/ci.yml)
![status](https://img.shields.io/badge/status-WIP-yellow)

Terminal client and async Python library for Microsoft Teams and Outlook. It
talks to the same first-party services the Teams and Outlook clients use
(Graph, ChatSvc, CSA, Substrate, the education API), so it needs no app
registration, admin consent, browser session, or installed Teams app.

> **Status:** work in progress. The Python CLI and library are usable today.
> Read paths are verified against a live tenant; write paths are
> fixture-verified only. The native live-meeting client is not shipped yet.

## Features

- **Teams** — teams, channels, channel posts and thread replies, chats,
  messages, activity feed, search, people lookup, unread state.
- **Messaging writes** — direct messages, channel posts and replies, edits,
  soft deletes, reactions, mark-read.
- **Files** — personal and team drives, listing, recursion, search, metadata,
  downloads, resumable uploads, mkdir, rename, move, copy, delete, recent and
  shared files, Class Materials.
- **Assignments** — classes, assignments, submissions, turn-in, undo turn-in,
  rubric and feedback, attach and remove working resources.
- **Mail** — nested folders, listing, reading, search, conversations,
  attachments, attachment download, send, draft, reply, reply-all, forward,
  mark, move, archive, delete.
- **Calendar** — calendars, events, attendees, recurrence, join links, create,
  update, delete, accept, tentative, decline.
- **Meetings** — meeting discovery, meeting chat, transcripts, recordings,
  recording download, call history.
- **Output** — every command accepts `--json`; selectors accept exact IDs or
  folded human-readable substrings.
- **Auth** — terminal password login with TOTP or Microsoft Authenticator
  number matching. Only a rotating refresh token is stored.

## Requirements

- Python 3.13 or newer (managed automatically by `uv`)
- [`uv`](https://docs.astral.sh/uv/)
- `git` (for installing from the repository)

## Install

```sh
uv tool install git+https://github.com/MoguchiyDuh/teams-cli
teams --version
```

This installs the `teams` command into `~/.local/bin`. To update later:

```sh
uv tool install --force git+https://github.com/MoguchiyDuh/teams-cli
```

Run without installing:

```sh
uvx --from git+https://github.com/MoguchiyDuh/teams-cli teams --help
```

From a clone (editable):

```sh
git clone https://github.com/MoguchiyDuh/teams-cli
cd teams-cli
uv tool install --editable .
```

Uninstall with `uv tool uninstall teams-cli`.

Installing the CLI does not require Rust or any system media libraries. The
deferred native meeting client lives in `native/` and is not built or shipped
by the Python package.

## Sign in

```sh
teams auth login
```

You are prompted for your username and password. If the tenant requires MFA,
the CLI handles either an authenticator code or a Microsoft Authenticator
number-matching push in the terminal. No browser window is opened.

The tenant is looked up automatically from the email domain. Override it with
`--tenant` (GUID or domain, useful for guest or shared mailboxes) or the
`TEAMS_TENANT` environment variable:

```sh
teams auth login --tenant contoso.onmicrosoft.com
TEAMS_TENANT=contoso.onmicrosoft.com teams auth login
```

State lives in `~/.local/share/teams-cli/auth.json` (mode `0600`) and contains
the rotating refresh token, account metadata, and tenant ID. Access tokens,
passwords, and MFA answers are never written to disk. Graph tokens are minted
locally; ChatSvc, CSA, Substrate, and education tokens are minted through
first-party cross-client redemption.

```sh
teams auth status
```

## Usage

```sh
teams teams                                  # joined (class) teams
teams channels <team>                        # channels in a team
teams posts <team> [channel] --limit 30      # channel posts
teams chats --limit 20                       # recent chats
teams messages <conversation> --limit 50     # chat or channel messages
teams messages <conversation> --thread <id>  # thread replies
teams dm <person> --body "..."               # direct message
teams post <conversation> --body "..."       # channel post
teams reply <conversation> <message> --body "..."
teams react <conversation> <message> like
teams mark-read <conversation>
teams activity --limit 25                    # activity feed
teams search "query"                         # Teams message search
teams people "name"                          # people lookup
teams unread
```

Files and drives:

```sh
teams drives [team]                          # personal or team libraries
teams files <team> [-d DRIVE] [subpath]
teams files <team> --recursive --limit 1000
teams files <team> --search "report"         # search a library
teams download <path> --team <team> -o out.pdf
teams upload ./local.pdf "Documents" --team <team>
teams mkdir "Documents/New folder" --team <team>
teams recent-files
teams shared-files
```

Assignments:

```sh
teams assignments [--classes]
teams assignment <id|name>
teams submission <id|name>
teams turn-in <id|name>
teams attach-work <id|name> ./answer.pdf
```

Mail:

```sh
teams folders
teams mail [--folder inbox] [--unread] --limit 20
teams read 3 --headers
teams mail-search "invoice" --folder inbox
teams mail-thread <message>
teams mail-attachments <message>
teams mail-download <message> <attachment> -o invoice.pdf
teams send someone@example.com -s "Subject" --body "Text" --attach ./file.pdf
teams draft someone@example.com -s "Subject" --body "Text"
teams reply-mail <message> --body "Text"
teams forward-mail <message> someone@example.com --body "Text"
teams mark-mail <message> read
teams move-mail <message> archive
teams archive-mail <message>
```

Calendar and meetings:

```sh
teams calendars
teams calendar --days 14 --past 1 --detail
teams event <id|subject>
teams create-event --subject "Sync" --start 2026-12-11T10:00 \
    --end 2026-12-11T11:00 --attendee a@example.com --online
teams respond-event <event> accept
teams meetings --days 14
teams meeting <event|thread|subject>
teams meeting-chat <meeting>
teams transcript <meeting>
teams recordings <meeting>
teams recording-download <meeting> <recording> -o talk.mp4
teams calls
teams call <id|subject|participant>
```

### Daily digest (`teams watch`)

`teams watch` checks your current subjects and Outlook inbox once a day. It
sends a Telegram report only when something changed. It tracks:

- **Channel posts and replies.** New, edited (old and new text) and deleted
  posts. Posts are re-checked for edits over the last `post_window_days`.
- **Assignments.** New, changed (title, due date, instructions, resources,
  points) and removed.
- **Grades and feedback.** Returned submissions with points and feedback.
- **Grade PDFs.** PDFs attached to new posts or emails are read locally. Only
  the header and the rows that contain your `student_id` are kept, so
  classmates' rows never reach the LLM or Telegram.
- **Meetings.** New, rescheduled and cancelled meetings in the next
  `meeting_days`. A meeting is linked to a subject when it was scheduled in one
  of the subject's channels or when its title contains the subject name.
- **Mail.** New messages in the configured folders, minus `exclude_senders`.

The changes are summarized with `opencode run --model <llm.model>`. This runs
in an empty temp directory, using a generated agent that has every permission
denied. If opencode fails, or no model is set, a plain report is sent instead.

```sh
uv tool install 'teams-cli[watch] @ git+https://github.com/MoguchiyDuh/teams-cli'
teams watch init            # writes ~/.config/teams-cli/watch.toml (mode 600)
$EDITOR ~/.config/teams-cli/watch.toml
teams watch check           # resolves subjects, channels and mail folders
teams watch test-telegram
teams watch init            # records a silent baseline
teams watch run --dry-run   # prints the report; sends nothing, saves nothing
teams watch run             # sends the digest if anything changed
teams watch status
```

The main settings in `watch.toml`:

```toml
student_id = "20231234"
subjects = ["Linear Algebra", "Physics II", "Databases"]   # team names or unique parts

[telegram]
chat_id = "123456789"

[llm]
model = "anthropic/claude-haiku-4-5"
```

Create the bot with [@BotFather](https://t.me/BotFather). Send it a message,
then read your `chat_id` from `https://api.telegram.org/bot<TOKEN>/getUpdates`.
Pass the token in `TEAMS_WATCH_TG_TOKEN`, or set `telegram.token` in the
config.

To run the digest every day at 20:00 with a systemd user timer:

```sh
mkdir -p ~/.config/systemd/user
cp contrib/systemd/teams-watch.{service,timer} ~/.config/systemd/user/
printf 'TEAMS_WATCH_TG_TOKEN=%s\n' '<token>' > ~/.config/teams-cli/watch.env
chmod 600 ~/.config/teams-cli/watch.env
systemctl --user daemon-reload
systemctl --user enable --now teams-watch.timer
journalctl --user -u teams-watch.service      # logs
```

State is saved in `~/.local/share/teams-cli/watch-state.json`, and only after
the report has been sent. If a send fails, the same changes are reported on
the next run. If one source fails, its previous state is kept and the error is
added to the report. If everything fails (for example, the login expired), a
warning is sent to Telegram.

Message and event bodies can also be piped on stdin. Calendar reads request
UTC from Graph and render in the local timezone; `--json` keeps the service
timestamps.

### Selectors and output

Conversation, team, channel, calendar, event, file, folder, assignment, mail,
attachment, meeting, and call selectors accept an exact ID first, then a
case-insensitive, diacritics-folded exact or substring match. Ambiguous
matches fail and print candidate IDs instead of guessing.

All commands except `auth` accept `--json` for machine-readable output. Read
commands preserve the service field names where practical.

## Configuration

| Variable | Purpose |
| --- | --- |
| `TEAMS_TENANT` | Tenant GUID or domain used for login and token minting |
| `XDG_DATA_HOME` | Overrides the base for `teams-cli/auth.json` |
| `TEAMS_WATCH_CONFIG` | Path of the `teams watch` config (default `~/.config/teams-cli/watch.toml`) |
| `TEAMS_WATCH_TG_TOKEN` | Telegram bot token for `teams watch` |

Apart from the optional `teams watch` config, there is no config file.
Authentication state and the watch state are the only persisted data.

## Library

```python
import asyncio

from teams_cli import TeamsClient


async def main() -> None:
    async with TeamsClient() as client:
        for conversation in await client.conversations(limit=5):
            print(conversation.get("topic") or conversation.get("id"))
        for event in await client.events(days=7):
            print(event.get("start"), event.get("subject"))


asyncio.run(main())
```

`TeamsClient` exposes `graph`, `graph_all`, `conversations`, `messages`,
`calendars`, `events`, `event`, `meetings`, `meeting`, `transcript`,
`recordings`, `calls`, `call`, `drive`, and `item`. Pass an existing `auth`
dict or a custom `Transport` to the constructor if you manage them yourself.

## Verification status

| Surface | Verification |
| --- | --- |
| Teams, chats, messages, activity, search, people, unread | Live tenant |
| Files, drives, recent/shared, metadata, download | Live tenant |
| Mail folders, list, read, search, threads, attachments | Live tenant |
| Calendars, events, meetings, chats, transcripts, recordings, calls | Live tenant |
| Assignments, submissions, classes | Live tenant |
| All writes (messages, storage, mail, calendar, assignments) | Local fixtures only |
| Native live join / GUI | Deferred, not shipped |

Writes are implemented from documented service behavior and fixture payloads.
They are not exercised against a live tenant, so use them deliberately.

## Development

```sh
uv sync --locked
uv run pytest
uv run ruff check src tests
uv run python -m compileall -q src
uv build
```

The test suite uses `httpx.MockTransport`; it never authenticates or calls a
live service. CI installs the pinned Python version, runs the tests and lint,
builds the wheel and sdist, installs the wheel with `uv tool install`, checks
`--version`/`--help` (including a C-locale UTF-8 check), and verifies that the
deferred `join` command is absent. The native client is excluded from CI until
the GUI work lands.

## Notes

- The internal endpoints are undocumented and can change without notice.
- This project is not affiliated with or endorsed by Microsoft.
- Vendored third-party code keeps its original license: `src/teams_cli/vendor/entrance/LICENSE`
  (MIT) and `native/LICENSE` (MIT with the Microsoft exclusion).
- The native meeting client is experimental work in progress and is not part
  of the installable package.
