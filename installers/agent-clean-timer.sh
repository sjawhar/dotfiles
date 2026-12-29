#!/bin/bash
set -euo pipefail

dotfiles="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=installers/lib.sh
source "$dotfiles/installers/lib.sh"
SUDO_NONINTERACTIVE=yes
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

needrestart_keeps=(60-agent-clean agent-clean.service)

in_place() {
    [[ -f "$2" && ! -L "$2" ]] && cmp -s -- "$1" "$2" &&
        [[ "$(stat -c '%u:%g %a' -- "$2" 2>/dev/null)" == "$owner ${3#0}" ]]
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
    ensure_needrestart_keeps --check "${needrestart_keeps[@]}" || wrong=1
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
kept=0
ensure_needrestart_keeps "${needrestart_keeps[@]}" || kept=$?
sudo -n systemctl enable --now agent-clean.timer
listed="$(systemctl list-timers --all agent-clean.timer)"
if ! grep -q 'agent-clean\.timer' <<<"$listed"; then
    echo "agent-clean.timer: did not register; see systemctl status agent-clean.timer" >&2
    exit 1
fi
echo "agent-clean.timer: armed ($(systemctl show -p NextElapseUSecRealtime --value agent-clean.timer))"
exit "$kept"
