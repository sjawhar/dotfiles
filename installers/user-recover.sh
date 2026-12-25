#!/bin/bash
# Install and start user-recover@<uid>.service, which brings this user's systemd user manager, agentbox
# relays, workspace tmux server and omp sessions back after an outage, as root (devbox/user-recover).
#
# Root runs a root-owned copy, never a file in a user's checkout: the script goes to
# /usr/local/sbin/user-recover and the unit template to /etc/systemd/system. Each file is replaced
# only when it differs; the manager is reloaded when one changed; then the instance of the user
# running this is enabled and started, and restarted when its script or unit changed so the new copy
# runs. Every write goes through `sudo -n`: without it nothing is installed and the run exits 1. An
# instance someone masked stays masked, and one someone disabled and stopped stays so (installers/
# AGENTS.md), and the run says so.
#
# Only for a user who lingers (/var/lib/systemd/linger/<user>): the unit starts the user manager of a
# lingering user alone, so elsewhere it would do nothing, and the run installs nothing and exits 0.
# devbox/install.sh runs it, and so does installers/expected-timers.sh, which scripts/dotfiles-sync
# runs after every update, so an update of the script or its unit reaches the box.
#
#   installers/user-recover.sh            install what differs, then enable and start the instance
#   installers/user-recover.sh --check    say what differs or is not running, change nothing
#
# Each copy must also be root's, root:root, with mode 0755 (the script) or 0644 (the unit): one whose
# bytes match but whose owner or mode does not is installed again. INSTALL_ROOT, empty unless a test
# sets it, goes before every path it reads or writes, and INSTALL_OWNER (uid:gid, 0:0 unless a test
# sets it) is the owner each copy must have.
set -euo pipefail

dotfiles="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
user="$(id -un)"
uid="$(id -u)"
root="${INSTALL_ROOT:-}"
owner="${INSTALL_OWNER:-0:0}"
unit="user-recover@${uid}.service"
check=no
[[ "${1:-}" == "--check" ]] && check=yes

if [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; then
    echo "user-recover: this is an agentbox, whose systemd is not the host's; run $0 from a host shell" >&2
    exit 1
fi
if [[ ! -e "$root/var/lib/systemd/linger/$user" ]]; then
    echo "user-recover: $user does not linger here; $unit not installed"
    exit 0
fi

files=(
    "$dotfiles/devbox/user-recover|/usr/local/sbin/user-recover|0755"
    "$dotfiles/devbox/user-recover@.service|/etc/systemd/system/user-recover@.service|0644"
)

# in_place SRC DEST MODE: true when DEST holds SRC's bytes and has the owner and mode it must have.
in_place() {
    cmp -s -- "$1" "$2" && [[ "$(stat -c '%u:%g %a' -- "$2" 2>/dev/null)" == "$owner ${3#0}" ]]
}

state="$(systemctl is-enabled "$unit" 2>/dev/null || true)"
active="$(systemctl is-active "$unit" 2>/dev/null || true)"
if [[ "$check" == yes ]]; then
    wrong=0
    for entry in "${files[@]}"; do
        IFS='|' read -r src dest mode <<<"$entry"
        in_place "$src" "$root$dest" "$mode" || { echo "user-recover: $root$dest differs from $src, or is not $owner $mode"; wrong=1; }
    done
    [[ "$state" == enabled && "$active" == active ]] || { echo "$unit: NOT RUNNING ($state/$active)"; wrong=1; }
    exit "$wrong"
fi
if [[ "$state" == masked || "$state" == masked-runtime ]]; then
    echo "$unit: masked on purpose; left alone"
    exit 0
fi
if [[ "$state" == disabled && "$active" != active && -e "$root/etc/systemd/system/user-recover@.service" ]]; then
    echo "$unit: disabled and stopped on purpose; left alone"
    exit 0
fi
if ! sudo -n true 2>/dev/null; then
    echo "user-recover: sudo -n failed; $unit not installed or updated" >&2
    exit 1
fi

changed=no
for entry in "${files[@]}"; do
    IFS='|' read -r src dest mode <<<"$entry"
    in_place "$src" "$root$dest" "$mode" && continue
    sudo -n install -D -o "${owner%%:*}" -g "${owner##*:}" -m "$mode" -- "$src" "$root$dest"
    echo "user-recover: wrote $root$dest ($owner $mode)"
    changed=yes
done
if [[ "$changed" == yes ]]; then
    sudo -n systemctl daemon-reload
fi
sudo -n systemctl enable "$unit"
if [[ "$changed" == yes ]]; then
    sudo -n systemctl restart "$unit"
else
    sudo -n systemctl start "$unit"
fi
active="$(systemctl is-active "$unit" 2>/dev/null || true)"
if [[ "$active" != active ]]; then
    echo "$unit: did not start ($active); see systemctl status $unit" >&2
    exit 1
fi
echo "$unit: running"
