#!/usr/bin/env bash
# Idempotent per-user install of teams-cli + the `teams watch` systemd timer.
#   ./install.sh              install / update (safe to re-run)
#   ./install.sh --uninstall  remove units and the teams link (keeps config + state)
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BIN=$HOME/.local/bin
CONF=$HOME/.config/teams-cli
DATA=$HOME/.local/share/teams-cli
UNITS=$HOME/.config/systemd/user

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarn:\033[0m %s\n' "$*" >&2; }

if [[ ${1:-} == --uninstall ]]; then
    systemctl --user disable --now teams-watch.timer 2>/dev/null || true
    rm -f "$UNITS/teams-watch.service" "$UNITS/teams-watch.timer"
    systemctl --user daemon-reload 2>/dev/null || true
    if [[ $(readlink -f "$BIN/teams" 2>/dev/null) == "$REPO/teams" ]] || grep -qs "$REPO/teams" "$BIN/teams"; then
        rm -f "$BIN/teams"
    fi
    say "uninstalled. kept: $CONF (config) and $DATA (auth + state)"
    exit 0
fi

mkdir -p "$BIN" "$UNITS"
mkdir -p -m 700 "$CONF" "$DATA"

# uv (runs the script with a suitable Python, no system packages needed)
UV=$(command -v uv || true)
[[ -z $UV && -x $BIN/uv ]] && UV=$BIN/uv
if [[ -z $UV ]]; then
    say "installing uv to $BIN"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
    UV=$BIN/uv
fi
"$UV" python find '>=3.12' >/dev/null 2>&1 || { say "installing python 3.12 via uv"; "$UV" python install 3.12; }

# teams on PATH: symlink if system python is new enough, else a uv wrapper
if python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
    ln -sfn "$REPO/teams" "$BIN/teams"
else
    rm -f "$BIN/teams"
    printf '#!/bin/sh\nexec "%s" run --quiet --script "%s/teams" "$@"\n' "$UV" "$REPO" >"$BIN/teams"
    chmod 755 "$BIN/teams"
fi
say "teams -> $BIN/teams"
case ":$PATH:" in *":$BIN:"*) ;; *) warn "$BIN is not on PATH" ;; esac

# config + secrets (never overwritten)
[[ -f $CONF/watch.toml ]] || { cp "$REPO/watch.example.toml" "$CONF/watch.toml"; say "created $CONF/watch.toml"; }
if [[ ! -f $CONF/tracker.env ]]; then
    install -m 600 "$REPO/tracker.env.example" "$CONF/tracker.env"
    say "created $CONF/tracker.env (fill in TG_TOKEN, TG_CHAT_IDS)"
fi
chmod 600 "$CONF/tracker.env"
[[ -f $DATA/auth.json ]] && chmod 600 "$DATA/auth.json"

# systemd user units
sed -e "s|@UV@|$UV|g" -e "s|@REPO@|$REPO|g" "$REPO/systemd/teams-watch.service.in" >"$UNITS/teams-watch.service"
install -m 644 "$REPO/systemd/teams-watch.timer" "$UNITS/teams-watch.timer"
systemctl --user daemon-reload
say "units installed in $UNITS"

# keep the user manager running without an active login (needed on a server)
if [[ $(loginctl show-user "$USER" -p Linger --value 2>/dev/null) != yes ]]; then
    loginctl enable-linger "$USER" 2>/dev/null && say "linger enabled" \
        || warn "could not enable linger — run: sudo loginctl enable-linger $USER"
fi

# enable the timer only when everything it needs is in place
todo=()
[[ -f $DATA/auth.json ]] || todo+=("auth: teams auth login   (or scp auth.json to $DATA/auth.json, mode 600)")
grep -Eq '^TG_TOKEN=.+' "$CONF/tracker.env" && grep -Eq '^TG_CHAT_IDS=.+' "$CONF/tracker.env" \
    || todo+=("telegram: edit $CONF/tracker.env, then: teams watch --ping")
grep -Eq '^\s*\{ *id *=' "$CONF/watch.toml" || todo+=("subjects: teams subjects --detect   (review $CONF/watch.toml)")

if ((${#todo[@]})); then
    say "timer NOT enabled yet. remaining steps:"
    printf '  - %s\n' "${todo[@]}"
    echo "  then re-run: $REPO/install.sh"
else
    systemctl --user enable --now teams-watch.timer
    say "timer enabled:"
    systemctl --user list-timers teams-watch.timer --no-pager | head -n 2
    echo "  logs: journalctl --user -u teams-watch -f"
fi
