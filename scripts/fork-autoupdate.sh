#!/usr/bin/env bash
# Keeps this machine's Freehand current with the fork's branch, and the branch current with upstream.
# Usage: fork-autoupdate.sh install   (once per machine: installs Freehand and a daily job)
#        fork-autoupdate.sh           (what the daily job runs)
set -uo pipefail
FORK=frigiddesert/FreeHand
BRANCH=claude-oauth
SELF="$HOME/.local/bin/freehand-autoupdate"
LOG="$HOME/.local/state/freehand-autoupdate.log"
export PATH="$HOME/.local/bin:/usr/local/bin:/opt/homebrew/bin:$PATH"

if [ "${1:-}" = install ]; then
    command -v uv >/dev/null || { echo "Install uv first: https://docs.astral.sh/uv/" >&2; exit 1; }
    uv tool install --force --python 3.12 "git+https://github.com/$FORK@$BRANCH" || exit 1
    mkdir -p "$(dirname "$SELF")"
    # Fetched rather than copied from $0, so that `curl ... | bash -s install` works.
    curl -fsSL "https://raw.githubusercontent.com/$FORK/$BRANCH/scripts/fork-autoupdate.sh" -o "$SELF.new" || exit 1
    chmod +x "$SELF.new" && mv "$SELF.new" "$SELF"
    if systemctl --user show-environment >/dev/null 2>&1; then
        units="$HOME/.config/systemd/user"
        mkdir -p "$units"
        printf '[Unit]\nDescription=Update Freehand\n\n[Service]\nType=oneshot\nExecStart=%%h/.local/bin/freehand-autoupdate\n' \
            > "$units/freehand-autoupdate.service"
        # Persistent: a run missed while the machine was off happens when it is next on.
        printf '[Unit]\nDescription=Update Freehand daily\n\n[Timer]\nOnCalendar=daily\nRandomizedDelaySec=1h\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n' \
            > "$units/freehand-autoupdate.timer"
        systemctl --user daemon-reload && systemctl --user enable --now freehand-autoupdate.timer || exit 1
        loginctl enable-linger "$USER" 2>/dev/null || echo "Note: the job runs only while you are logged in."
    else
        (crontab -l 2>/dev/null | grep -v freehand-autoupdate; echo "17 9 * * * $SELF") | crontab - || exit 1
    fi
    command -v gh >/dev/null && gh auth status >/dev/null 2>&1 ||
        echo "Note: gh is not signed in here, so this machine installs updates but does not merge upstream."
    echo "Daily update installed. Log: $LOG"
    exit 0
fi

mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
echo "== $(date -Is)"
status=0
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
    # Both calls do nothing when already current, so several machines can run them.
    gh repo sync "$FORK" -b main || status=1
    if ! gh api "repos/$FORK/merges" -f base="$BRANCH" -f head=main --jq '"merged main: " + .sha'; then
        echo "MERGE FAILED: merge main into $BRANCH by hand."
        command -v notify-send >/dev/null && notify-send "Freehand update" "Merging upstream into $BRANCH failed"
        status=1
    fi
fi
uv tool upgrade freehand-ai || status=1
freehand --version || status=1
exit $status
