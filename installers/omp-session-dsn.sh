#!/bin/bash
set -euo pipefail
# shellcheck source=SCRIPTDIR/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

case "$(hostname -s)" in
    sami-devbox) ;;
    *)
        echo "omp-session-dsn: only sami-devbox writes omp_sessions this way today; not installing here" >&2
        exit 1
        ;;
esac
[ -x "$HOME/.local/bin/cloud-sql-proxy" ] || {
    echo "omp-session-dsn: no ~/.local/bin/cloud-sql-proxy, which the proxy unit runs." >&2
    echo "  agent-infra omp-session-sql/install.sh installs it, pinned and checked against its published sha256." >&2
    exit 1
}

proxy_unit="$HOME/.config/systemd/user/cloud-sql-proxy-agents-postgres.service"
if [[ -L "$proxy_unit" || ! -f "$proxy_unit" ]]; then
    echo "omp-session-dsn: $proxy_unit is missing or a link; agent-infra omp-session-sql/install.sh writes it." >&2
    echo "  Run that install.sh, then this installer again." >&2
    exit 1
fi
if ! grep -q -e ' --psc ' "$proxy_unit"; then
    echo "omp-session-dsn: $proxy_unit has no --psc, so it is the old unit, which needs the subnet routes that INFRA-7414 turns off." >&2
    echo "  Run agent-infra omp-session-sql/install.sh from main, which writes --psc on a Google VM, then this installer again." >&2
    exit 1
fi

mkdir -p "$HOME/.config/systemd/user"
for unit in omp-session-dsn.service omp-session-dsn.timer; do
    ensure_link "$HOME/.dotfiles/omp/$unit" "$HOME/.config/systemd/user/$unit"
done
systemctl --user daemon-reload
marker="$HOME/.omp/session-sql-enabled"
mkdir -p "${marker%/*}"
[[ -f "$marker" ]] || install -m 600 /dev/null "$marker"

cat << 'EOF'
omp-session-dsn: units linked and SQL storage selected for this machine. This script does not
start or enable units. To arm the route on a machine where it is not running yet:

  systemctl --user enable --now cloud-sql-proxy-agents-postgres.service
  systemctl --user enable --now omp-session-dsn.timer
  systemctl --user start omp-session-dsn.service

Then prove the login, which needs no password:

  psql "$(cat "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/omp-session-sql/dsn")" -Atc 'select current_user, current_database()'

Host launches use this file directly. New agentbox containers get the same file and proxy
through a read-only bind and a loopback relay. For resumes of old file-backed sessions, keep
the importer from agent-infra's omp-session-sql/install.sh installed. Keep the import sweep
disabled: it can replace a newer SQL transcript with the stale file left by adoption.
EOF
