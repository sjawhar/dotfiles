#!/bin/bash
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

HELPER_MISE_DIR="$(mise where agent-secrets 2>/dev/null || true)"
HELPER_BIN="${HELPER_MISE_DIR:+${HELPER_MISE_DIR}/bin/agent-secrets-helper}"
UNIT_SRC="${DOTFILES_DIR}/agent-secrets/agent-secrets-helper.service"
UNIT_DST="${HOME}/.config/systemd/user/agent-secrets-helper.service"
CONF_DIR="${HOME}/.config/agent-secrets"
MARKER="${CONF_DIR}/helper.installed"

if [ ! -x "$HELPER_BIN" ]; then
    echo "WARNING: ${HELPER_BIN:-agent-secrets-helper} is absent; run 'mise install agent-secrets' to fetch the pinned release."
    echo "  Skipping agent-secrets-helper wiring until then."
    exit 0
fi
version="$(basename "$HELPER_MISE_DIR")"
# shellcheck source=SCRIPTDIR/../scripts/overlay-env.sh
. "${DOTFILES_DIR}/scripts/overlay-env.sh"
# The broker URL. The helper's unit reads it from env.local or the overlay's env.sh, never from
# this shell; the login check below reads this shell's. A caller's AGENT_SECRETS_URL lets the
# install go on, and one line says when neither file holds it for the unit.
# shellcheck disable=SC2016
unit_url="$(env -u AGENT_SECRETS_URL bash -c '. "$1" >/dev/null 2>&1; printf "%s" "${AGENT_SECRETS_URL-}"' agent-secrets-url "${CONF_DIR}/env.local" 2>/dev/null)" || unit_url=""
if [ -z "$unit_url" ]; then
    unit_url="$(dotfiles_overlay_value AGENT_SECRETS_URL)" || unit_url=""
fi
if [ -z "$unit_url" ] && [ -z "${AGENT_SECRETS_URL-}" ]; then
    dotfiles_overlay_missing "agent-secrets: the helper is not installed or changed. AGENT_SECRETS_URL, the broker it signs for, is set by neither ~/.config/agent-secrets/env.local nor the overlay's env.sh. The address"
    exit 1
fi
if [ -z "$unit_url" ]; then
    dotfiles_overlay_missing "agent-secrets: this shell sets AGENT_SECRETS_URL, but the helper's unit reads it only from ~/.config/agent-secrets/env.local or the overlay's env.sh, and neither sets it, so the helper does not start until one does. The unit's address"
fi
# The marker hashes the address the unit reads (env.local's, else the overlay's): a change of it
# restarts the helper under the same rules as a new unit. An overlay address that env.local
# overrides changes nothing the helper uses, so it does not restart it (a restart revokes grants).
installed="${version} $({ cat "$UNIT_SRC" "${DOTFILES_DIR}/agent-secrets/agent-secrets-helper"; printf '%s\n' "$unit_url"; } | sha256sum | cut -d' ' -f1)"
mkdir -p "${HOME}/.config/systemd/user" "$CONF_DIR"
chmod 700 "$CONF_DIR"
ensure_link "$UNIT_SRC" "$UNIT_DST"
systemctl --user daemon-reload 2>/dev/null || true
helper_active=0
if systemctl --user is-active --quiet agent-secrets-helper.service 2>/dev/null; then
    helper_active=1
fi
helper_started=0
helper_restarted=0
if [ "$helper_active" -eq 0 ] \
    || ! systemctl --user is-enabled --quiet agent-secrets-helper.service 2>/dev/null; then
    if ! systemctl --user enable --now agent-secrets-helper.service 2>/dev/null; then
        echo "NOTE: could not enable agent-secrets-helper (no user systemd session here?) — enable it on the target machine."
    elif [ "$helper_active" -eq 0 ]; then
        helper_started=1
    fi
fi
recorded="$(cat "$MARKER" 2>/dev/null || true)"
if [ "$recorded" != "$installed" ] && [ "$helper_started" -eq 1 ]; then
    echo "$installed" > "$MARKER"
elif [ "$recorded" != "$installed" ]; then
    if sessions="$(timeout 10 "$HELPER_BIN" sessions 2>/dev/null)"; then rc=0; else rc=$?; fi
    if [ "$rc" -ne 0 ]; then
        if [ "$rc" -eq 124 ]; then why="exit status 124: it timed out after 10 s"; else why="exit status ${rc}"; fi
        echo "WARNING: agent-secrets-helper NOT restarted -- the new version or unit is installed, but 'agent-secrets-helper sessions' did not answer (${why}), so it is not known whether host sessions are registered. A restart revokes the enrollment and the grants of each live session that the running helper recorded without its key. The next install retries." >&2
        echo "  To restart anyway: systemctl --user restart agent-secrets-helper.service" >&2
    elif [ -n "$sessions" ] && [ "${AGENT_SECRETS_HELPER_RESTART_WITH_SESSIONS:-}" != 1 ]; then
        n="$(printf '%s\n' "$sessions" | wc -l)"
        echo "WARNING: agent-secrets-helper NOT restarted -- the new version or unit is installed, but a restart keeps the enrollment and the grants only of a session that the running helper recorded with its key (a session registered with --session-id), and revokes those of every other session. ${n} host session(s) are registered:" >&2
        printf '%s\n' "$sessions" | while IFS= read -r line; do printf '    %s\n' "$line"; done >&2
        echo "  Wait for them to end, or re-run with AGENT_SECRETS_HELPER_RESTART_WITH_SESSIONS=1." >&2
    elif systemctl --user try-restart agent-secrets-helper.service 2>/dev/null; then
        echo "$installed" > "$MARKER"
        helper_restarted=1
    else
        echo "WARNING: agent-secrets-helper did not restart (systemctl --user status agent-secrets-helper); the next install retries." >&2
    fi
fi
if [ "$helper_started" -eq 1 ] || [ "$helper_restarted" -eq 1 ]; then
    if [ "$helper_started" -eq 1 ]; then how=start; else how=restart; fi
    wait_s="${AGENT_SECRETS_HELPER_SOCKET_WAIT:-10}"
    if [[ ! "$wait_s" =~ ^([0-9]+([.][0-9]+)?|[.][0-9]+)$ ]] || [[ ! "$wait_s" =~ [1-9] ]]; then
        echo "agent-secrets: AGENT_SECRETS_HELPER_SOCKET_WAIT must be a positive number of seconds; using 10 s" >&2
        wait_s=10
    fi
    # shellcheck disable=SC2016
    if ! timeout "$wait_s" bash -c 'exec 2>/dev/null; trap "exit 124" TERM; until timeout --foreground 2 "$0" sessions >/dev/null; do sleep 0.2; done' "$HELPER_BIN"; then
        echo "agent-secrets: the helper did not answer on its socket within ${wait_s} s after its ${how} (systemctl --user status agent-secrets-helper); its login state was not read"
        exit 0
    fi
fi
errfile="$(mktemp)" || errfile=""
if state="$(agent-secrets machine login-status 2>"${errfile:-/dev/null}")"; then rc=0; else rc=$?; fi
why=""
if [ -n "$errfile" ]; then why="$(<"$errfile")"; rm -f "$errfile"; fi
if [ "$rc" -ne 0 ]; then
    if [ -n "$state" ] && [ -n "$why" ]; then out="$(printf '%s\n%s' "$state" "$why")"; else out="${state}${why}"; fi
    echo "agent-secrets: machine login-status exited ${rc}: ${out}"
    if [ "$state" = none ]; then
        # shellcheck disable=SC2016
        if env -u AGENT_SECRETS_MACHINE_IDENTITY bash -c '. "$1" >/dev/null 2>&1; [ -n "${AGENT_SECRETS_MACHINE_IDENTITY-}" ]' agent-secrets-identity "${CONF_DIR}/env.local"; then
            echo "  the helper proves this machine's identity (AGENT_SECRETS_MACHINE_IDENTITY in ~/.config/agent-secrets/env.local) and holds no launcher credential from it yet: journalctl --user -u agent-secrets-helper"
        else
            echo "  run: agent-secrets-login <email>"
        fi
    fi
fi
