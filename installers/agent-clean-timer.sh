#!/bin/bash
# Install and arm agent-clean.timer: the root timer that runs devbox/agent-clean's docker-volumes,
# session-tmp, scratch-mktemp and stale-tmp steps every 6 hours (devbox/box-cleanup.md).
#
# Root runs a root-owned copy, never a file in a user's checkout: the script goes to
# /usr/local/sbin/agent-clean, the two units to /etc/systemd/system, and a drop-in,
# agent-clean.service.d/50-user.conf, names the user running this as the box user. Each file is
# replaced only when it differs; the manager is reloaded when one changed; then the timer is
# enabled and started. Every write goes through `sudo -n`: without it nothing is installed and the
# run exits 1. A timer someone masked stays masked, and the run says so.
#
# Only on a box with /mnt/scratch/<user> (sami-devbox, where devbox/gce-disks makes it), whose size
# the floors of the steps' pass over /proc are set for; elsewhere it installs nothing and exits 0.
# devbox/install.sh runs it, and so does installers/expected-timers.sh, which scripts/dotfiles-sync
# runs after every update, so an update of the script or its units reaches the box.
#
#   installers/agent-clean-timer.sh            install what differs, then arm the timer
#   installers/agent-clean-timer.sh --check    say what differs or is not armed, change nothing
#
# Each copy must also be root's, root:root, with mode 0755 (the script) or 0644 (the units): one whose
# bytes match but whose owner or mode does not (a user-owned 0777 script root would run) is installed
# again. INSTALL_ROOT, empty unless a test sets it, goes before every path it reads or writes, and
# INSTALL_OWNER (uid:gid, 0:0 unless a test sets it) is the owner each copy must have.
set -euo pipefail

dotfiles="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
user="$(id -un)"
root="${INSTALL_ROOT:-}"
owner="${INSTALL_OWNER:-0:0}"
check=no
[[ "${1:-}" == "--check" ]] && check=yes

if [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; then
    echo "agent-clean-timer: this is an agentbox, whose systemd is not the host's; run $0 from a host shell" >&2
    exit 1
fi
if [[ ! -d "$root/mnt/scratch/$user" ]]; then
    echo "agent-clean-timer: no /mnt/scratch/$user here; agent-clean.timer not installed"
    exit 0
fi

dropin="$(mktemp)"
trap 'rm -f "$dropin"' EXIT
printf '[Service]\nEnvironment=AGENT_CLEAN_USER=%s\n' "$user" >"$dropin"
files=(
    "$dotfiles/devbox/agent-clean|/usr/local/sbin/agent-clean|0755"
    "$dotfiles/devbox/agent-clean.service|/etc/systemd/system/agent-clean.service|0644"
    "$dotfiles/devbox/agent-clean.timer|/etc/systemd/system/agent-clean.timer|0644"
    "$dropin|/etc/systemd/system/agent-clean.service.d/50-user.conf|0644"
)

# in_place SRC DEST MODE: true when DEST holds SRC's bytes and has the owner and mode it must have.
in_place() {
    cmp -s -- "$1" "$2" && [[ "$(stat -c '%u:%g %a' -- "$2" 2>/dev/null)" == "$owner ${3#0}" ]]
}

state="$(systemctl is-enabled agent-clean.timer 2>/dev/null || true)"
if [[ "$check" == yes ]]; then
    wrong=0
    for entry in "${files[@]}"; do
        IFS='|' read -r src dest mode <<<"$entry"
        in_place "$src" "$root$dest" "$mode" || { echo "agent-clean-timer: $root$dest differs from $src, or is not $owner $mode"; wrong=1; }
    done
    active="$(systemctl is-active agent-clean.timer 2>/dev/null || true)"
    [[ "$state" == enabled && "$active" == active ]] || { echo "agent-clean.timer: NOT ARMED ($state/$active)"; wrong=1; }
    exit "$wrong"
fi
if [[ "$state" == masked || "$state" == masked-runtime ]]; then
    echo "agent-clean.timer: masked on purpose; left alone"
    exit 0
fi
if ! sudo -n true 2>/dev/null; then
    echo "agent-clean-timer: sudo -n failed; agent-clean.timer not installed or updated" >&2
    exit 1
fi

changed=no
for entry in "${files[@]}"; do
    IFS='|' read -r src dest mode <<<"$entry"
    in_place "$src" "$root$dest" "$mode" && continue
    sudo -n install -D -o "${owner%%:*}" -g "${owner##*:}" -m "$mode" -- "$src" "$root$dest"
    echo "agent-clean-timer: wrote $root$dest ($owner $mode)"
    changed=yes
done
if [[ "$changed" == yes ]]; then
    sudo -n systemctl daemon-reload
fi
sudo -n systemctl enable --now agent-clean.timer
# Under pipefail, `grep -q` quitting at the row can SIGPIPE systemctl's footer, so read it whole.
listed="$(systemctl list-timers --all agent-clean.timer)"
if ! grep -q 'agent-clean\.timer' <<<"$listed"; then
    echo "agent-clean.timer: did not register; see systemctl status agent-clean.timer" >&2
    exit 1
fi
echo "agent-clean.timer: armed ($(systemctl show -p NextElapseUSecRealtime --value agent-clean.timer))"
