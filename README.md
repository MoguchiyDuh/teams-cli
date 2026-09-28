# teams

CLI for Microsoft Teams (education tenant) over the internal web-client API and
Microsoft Graph. No app registration, no admin consent, no GUI.

Reads class teams, channel posts, files (including Class Materials), assignments
and calendar. Token auth is bootstrapped from a devtools HAR export of
teams.cloud.microsoft and then sustains itself through MSAL family refresh
token rotation — the same mechanism the Teams web client uses.

## Install

    git clone <repo> ~/teams-cli
    ln -sf ~/teams-cli/teams ~/.local/bin/teams

Requirements: Python 3.12+ (stdlib only).

## Auth

    teams auth import ~/Downloads/teams.cloud.microsoft_Archive\ \[*\].har

Export a HAR from browser devtools while logged into teams.cloud.microsoft
(Network tab, right click -> Save all as HAR). The import stores tokens, the
x-ms request headers and a family refresh token in
`~/.local/share/teams-cli/auth.json`. That file is a live credential for your
account — keep it out of backups/sync.

All commands except `auth import` run on tokens minted locally from the
refresh token (Graph + ic3 audiences), so they keep working without re-import.
If minting starts failing with `invalid_grant`, export a fresh HAR and
re-import.

## Usage

    teams teams                                  # list class teams
    teams channels <team>                        # channels of a team
    teams posts <team> [channel] [--limit N]      # read channel posts
    teams files <team> [-d DRIVE] [subpath]       # list files
    teams files <team> -d "Class Materials" \
        -g "First Midterm/xxx.pdf" -o out.pdf     # download a file
    teams assignments [--limit N] [--classes]     # education assignments
    teams calendar [--days N] [--past N]          # calendar events

Every command accepts `--json` for machine-readable output.
Team/channel selection is a case-insensitive substring match, diacritics
folded (`podrska` matches `podrška`).

## Notes

- Messaging is read-only; sending goes through the same chatsvc endpoints and
  can be added.
- Direct-message chat lists ride the trouter websocket, not REST — not
  implemented.
- Endpoints are undocumented and can change; the auth mint targets the
  `08e18876` Office SPA client with `Origin: https://teams.cloud.microsoft`
  and `redirect_uri=brk-multihub://singimail.sharepoint.com`.
- Built and tested against a Singidunum University student tenant.
