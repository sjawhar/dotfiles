#!/bin/bash
# Link the runtime DSN and proxy units for host and agentbox sessions. This installer is separate
# from install.sh and enables nothing; it prints the commands to arm the session database route.
#
# Run it on sami-devbox. The machine's Application Default Credentials must be a service account
# with roles/cloudsql.client and roles/cloudsql.instanceUser on theorem-agent-infra and an IAM
# database user on agents-postgres that may write omp_sessions (agent-infra postgres/, config
# boxWriterAccounts). On sami-devbox that account is the one the metadata server serves the host:
# dev-box@theorem-agent-infra through the host's relay once ~/.config/agent-identity/account names
# it (installers/agent-identity.sh), and the VM's attached account, dev-sjawhar@, before.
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

mkdir -p "$HOME/.config/systemd/user"
for unit in cloud-sql-proxy-agents-postgres.service omp-session-dsn.service omp-session-dsn.timer; do
    ensure_link "$HOME/.dotfiles/omp/$unit" "$HOME/.config/systemd/user/$unit"
done
systemctl --user daemon-reload
marker="${XDG_CONFIG_HOME:-$HOME/.config}/omp/session-sql-enabled"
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
