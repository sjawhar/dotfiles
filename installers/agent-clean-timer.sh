#!/bin/bash
# Install and arm agent-clean.timer, which runs the steps in devbox/agent-clean.service as root
# every 6 hours (devbox/box-cleanup.md).
#
# Root runs a root-owned copy, never a file in a user's checkout: the script goes to
# /usr/local/sbin/agent-clean, the two units to /etc/systemd/system, and a drop-in,
# agent-clean.service.d/50-user.conf, names the user running this as the box user. Each file is
# replaced only when it differs, in one rename, and the manager is reloaded when one changed. Then
# /etc/needrestart/conf.d/60-agent-clean.conf tells needrestart, which unattended-upgrades runs
# after each upgrade, to list agent-clean.service and never restart it (ensure_needrestart_keeps,
# installers/lib.sh). Then the timer is enabled and started. A needrestart configuration that would
# still restart the service fails the run at its end, with agent-clean installed and armed. Every
# write goes through `sudo -n`: without it nothing is installed and the run exits 1. A timer
# someone masked stays masked, and the run says so; a disabled one is enabled again (the comment
# above the masked check says why).
#
# Only on a box with /mnt/scratch/<user> (sami-devbox, where devbox/gce-disks makes it), whose size
# the floors of the steps' pass over /proc are set for; elsewhere it installs nothing and exits 0.
# devbox/install.sh runs it, and so does installers/expected-timers.sh, which scripts/dotfiles-sync
# runs after every update, so an update of the script or its units reaches the box.
#
#   installers/agent-clean-timer.sh            install what differs, then arm the timer
#   installers/agent-clean-timer.sh --check    say what differs, is not armed, or lets needrestart
#                                              restart agent-clean.service; change nothing
#
# Each copy must also be root's, root:root, with mode 0755 (the script) or 0644 (the units): one whose
# bytes match but whose owner or mode does not (a user-owned 0777 script root would run) is installed
# again. INSTALL_ROOT, empty unless a test sets it, goes before every path it reads or writes, and
# INSTALL_OWNER (uid:gid, 0:0 unless a test sets it) is the owner each copy must have.
set -euo pipefail

dotfiles="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Sourced before the first sudo or systemctl, since lib.sh puts its own directories first on PATH:
# every call then finds the same one. SUDO_NONINTERACTIVE is set after it, since sourcing lib.sh
# clears it; with it, lib.sh's root writers run `sudo -n` too (root_sudo).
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
staged=""  # a copy the loop below has written and not yet renamed over its path
# The staged copy first, and neither removal stops the other: under set -e a failed command in the
# trap ends it, and the copy root left would stay beside the live script.
trap '[[ -z "$staged" ]] || sudo -n rm -f -- "$staged" || true; rm -f -- "$dropin" || true' EXIT
# A trapped signal waits for the running child (an `install` making the staged copy) before the EXIT
# trap runs, so the trap removes a copy that exists; an untrapped HUP ran it at once, ahead of the copy.
trap 'exit 129' HUP
trap 'exit 143' TERM INT
printf '[Service]\nEnvironment=AGENT_CLEAN_USER=%s\n' "$user" >"$dropin"
files=(
    "$dotfiles/devbox/agent-clean|/usr/local/sbin/agent-clean|0755"
    "$dotfiles/devbox/agent-clean.service|/etc/systemd/system/agent-clean.service|0644"
    "$dotfiles/devbox/agent-clean.timer|/etc/systemd/system/agent-clean.timer|0644"
    "$dropin|/etc/systemd/system/agent-clean.service.d/50-user.conf|0644"
)

# needrestart, which unattended-upgrades runs after each upgrade, restarts every service that still
# maps a library the upgrade replaced: on 2026-12-25 at 06:09Z a libexpat1 update stopped a run in
# its session-tmp step. A run reads everything again when it starts, so it is never restarted; it
# picks up the new library at its next start. ensure_needrestart_keeps (installers/lib.sh) writes
# /etc/needrestart/conf.d/60-agent-clean.conf, and checks that needrestart reads it so.
needrestart_keeps=(60-agent-clean agent-clean.service)

# in_place SRC DEST MODE: true when DEST is a regular file, not a link, that holds SRC's bytes and
# has the owner and mode it must have. Another entry is never opened: a FIFO blocks its reader.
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
# Only a masked timer is left alone. installers/AGENTS.md has an installer leave a disabled,
# inactive unit alone; this one arms it again, because a first `enable --now` that fails leaves the
# timer installed and disabled, which the next run must arm
# (test_a_disabled_timer_after_a_failed_first_enable_is_armed_on_the_next_run), and a disabled
# cleaner stops the box's cleanup with no one told. To stop the timer, mask it.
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
    # A copy in the same directory, then one rename over the path (mv -T: a directory there fails the
    # rename instead of taking the file inside it). `install` onto the path unlinks the old copy before
    # it writes the new one, so a start of the service in between would run no script, or part of one;
    # dotfiles-sync runs this while a run may be going. That run's own process keeps the code it
    # loaded; each reader of /proc it starts later (read_in_child) runs the file at the path, whole.
    # The copy is named before anything makes it, so the EXIT trap knows it whenever a signal comes:
    # `staged="$(mktemp ...)"` made the file before the shell had its name. Only root writes in these
    # directories, so a name this process alone uses ($$) needs no random part.
    dir="$root${dest%/*}"
    sudo -n mkdir -p -- "$dir"
    staged="$dir/.${dest##*/}.agent-clean-timer.$$"
    if ! sudo -n install -o "${owner%%:*}" -g "${owner##*:}" -m "$mode" -- "$src" "$staged" ||
        ! sudo -n cmp -s -- "$src" "$staged" || ! sudo -n mv -fT -- "$staged" "$root$dest"; then
        echo "agent-clean-timer: could not write $root$dest" >&2
        exit 1  # the EXIT trap removes the staged copy
    fi
    staged=""
    echo "agent-clean-timer: wrote $root$dest ($owner $mode)"
    changed=yes
done
if [[ "$changed" == yes ]]; then
    sudo -n systemctl daemon-reload
fi
# needrestart's file before the timer, so a timer that fails to arm leaves the service kept from
# restarts all the same. A needrestart configuration that would still restart it (another snippet)
# does not stop the timer step either: its status is the run's, at the end.
kept=0
ensure_needrestart_keeps "${needrestart_keeps[@]}" || kept=$?
sudo -n systemctl enable --now agent-clean.timer
# Under pipefail, `grep -q` quitting at the row can SIGPIPE systemctl's footer, so read it whole.
listed="$(systemctl list-timers --all agent-clean.timer)"
if ! grep -q 'agent-clean\.timer' <<<"$listed"; then
    echo "agent-clean.timer: did not register; see systemctl status agent-clean.timer" >&2
    exit 1
fi
echo "agent-clean.timer: armed ($(systemctl show -p NextElapseUSecRealtime --value agent-clean.timer))"
exit "$kept"
