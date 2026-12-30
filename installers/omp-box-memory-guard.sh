#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

DOTFILES_DIR="${DOTFILES_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

SWAP_DIR="${OMP_SWAP_DIR:-/mnt/nvme/swap}"
SWAP_FILE="${SWAP_DIR}/swapfile"
SLICE_DROPIN=/etc/systemd/system/user-.slice.d/60-omp-memory-guard.conf
SESSION_DROPIN=/etc/systemd/system/session-.scope.d/60-omp-memory-guard.conf
SESSION_DROPIN_MIN_KB=$((512 * 1024 * 1024))
SYSCTL_FILE=/etc/sysctl.d/70-omp-memory-guard.conf

mem_total_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)

[ -r /sys/fs/cgroup/cgroup.controllers ] || {
    echo "omp-box-memory-guard: no cgroup v2 at /sys/fs/cgroup" >&2
    exit 1
}
earlyoom_swap_ok() {
    systemctl is-active -q earlyoom.service 2>/dev/null || return 0
    local args
    args=$(tr '\0' ' ' < "/proc/$(systemctl show -p MainPID --value earlyoom.service)/cmdline" 2>/dev/null) || return 1
    [[ "$args" == *" -s 100,"* || "$args" == *" -s 100 "* ]]
}
swap_wanted=1
if ! earlyoom_swap_ok; then
    swap_wanted=
    echo "omp-box-memory-guard: earlyoom is running without an '-s 100,...' that keeps it armed" >&2
    echo "  with swap; NOT creating swap (it would disarm earlyoom). Give earlyoom.service '-s 100,...'" >&2
    echo "  in its arguments on this box first, then re-run. The slice memory.max and the guard still install." >&2
fi

if [ -n "$swap_wanted" ] && [ -e /etc/systemd/system/gce-disks.service ]; then
    echo "omp-box-memory-guard: swap is devbox/gce-disks' (/mnt/scratch/swapfile); no swap file here"
    swapon --show
elif [ -n "$swap_wanted" ] && [ -d "$(dirname "$SWAP_DIR")" ]; then
    if ! swapon --show=NAME --noheadings | grep -qxF "$SWAP_FILE"; then
        if ! sudo test -f "$SWAP_FILE"; then
            free_kb=$(df --output=avail -k "$(dirname "$SWAP_DIR")" | tail -n1)
            want_gib=64
            quarter_gib=$((free_kb / 1024 / 1024 / 4))
            [ "$quarter_gib" -lt "$want_gib" ] && want_gib="$quarter_gib"
            if [ "$want_gib" -lt 8 ]; then
                echo "omp-box-memory-guard: only ${quarter_gib} GiB of swap would fit under $SWAP_DIR; skipping swap" >&2
            else
                echo "Creating ${want_gib} GiB of swap at ${SWAP_FILE}..."
                sudo mkdir -p "$SWAP_DIR"
                sudo chmod 700 "$SWAP_DIR"
                sudo dd if=/dev/zero of="$SWAP_FILE" bs=1M count=$((want_gib * 1024)) status=none
                sudo chmod 600 "$SWAP_FILE"
                sudo mkswap "$SWAP_FILE" >/dev/null
            fi
        fi
        if sudo test -f "$SWAP_FILE"; then
            sudo swapon "$SWAP_FILE"
        fi
    fi
    if sudo test -f "$SWAP_FILE" && ! grep -qF "$SWAP_FILE" /etc/fstab; then
        echo "Recording ${SWAP_FILE} in /etc/fstab..."
        printf '%s none swap sw,nofail 0 0\n' "$SWAP_FILE" | sudo tee -a /etc/fstab >/dev/null
    fi
elif [ -n "$swap_wanted" ]; then
    echo "omp-box-memory-guard: $(dirname "$SWAP_DIR") is not on this machine; no swap file" >&2
fi

min_free_kb=$((mem_total_kb * 4 / 1000))
[ "$min_free_kb" -gt 1048576 ] && min_free_kb=1048576
current_min_free=$(sysctl -n vm.min_free_kbytes)
[ "$min_free_kb" -lt "$current_min_free" ] && min_free_kb="$current_min_free"
sysctl_tmp=$(mktemp)
sed "s/@MIN_FREE_KB@/${min_free_kb}/" "${DOTFILES_DIR}/devbox/sysctl-memory-guard.conf" > "$sysctl_tmp"
if ! sudo diff -q "$sysctl_tmp" "$SYSCTL_FILE" >/dev/null 2>&1; then
    echo "Installing ${SYSCTL_FILE} (vm.min_free_kbytes=${min_free_kb})..."
    sudo install -m 0644 "$sysctl_tmp" "$SYSCTL_FILE"
    sudo sysctl -q -p "$SYSCTL_FILE"
fi
rm -f "$sysctl_tmp"

if ! sudo diff -q "${DOTFILES_DIR}/devbox/user-slice-memory-guard.conf" "$SLICE_DROPIN" >/dev/null 2>&1; then
    echo "Installing ${SLICE_DROPIN}..."
    sudo mkdir -p "$(dirname "$SLICE_DROPIN")"
    sudo install -m 0644 "${DOTFILES_DIR}/devbox/user-slice-memory-guard.conf" "$SLICE_DROPIN"
    sudo systemctl daemon-reload
fi
slice_max=$(systemctl show "user-$(id -u).slice" -p MemoryMax --value 2>/dev/null || echo unknown)
echo "user-$(id -u).slice: MemoryMax=${slice_max}"
if [ "$slice_max" = infinity ] || [ "$slice_max" = unknown ]; then
    echo "omp-box-memory-guard: the slice did not take its MemoryMax; check ${SLICE_DROPIN}" >&2
    exit 1
fi

session_cap_over=
if [ "$mem_total_kb" -ge "$SESSION_DROPIN_MIN_KB" ]; then
    session_cap=$(awk -F= '/^MemoryMax=/ {print $2}' "${DOTFILES_DIR}/devbox/session-scope-memory-guard.conf")
    session_cap_bytes=$(numfmt --from=iec "$session_cap")
    while read -r scope; do
        [ -n "$scope" ] || continue
        current=$(systemctl show "$scope" -p MemoryCurrent --value 2>/dev/null || true)
        [[ "$current" =~ ^[0-9]+$ ]] || continue
        if [ "$current" -gt "$session_cap_bytes" ]; then
            session_cap_over="${session_cap_over}  ${scope}: $((current / 1073741824)) GiB"$'\n'
        fi
    done < <(systemctl list-units --type=scope --all --plain --no-legend 'session-*.scope' 2>/dev/null | awk '{print $1}')
fi
if [ "$mem_total_kb" -lt "$SESSION_DROPIN_MIN_KB" ]; then
    echo "omp-box-memory-guard: $((mem_total_kb / 1048576)) GiB of RAM; no session-scope cap here"
elif [ -n "$session_cap_over" ]; then
    echo "omp-box-memory-guard: NOT installing ${SESSION_DROPIN}." >&2
    echo "  A live login session is already over the ${session_cap} ceiling, and daemon-reload would" >&2
    echo "  apply it to that running scope at once, OOM-killing the work inside it:" >&2
    printf '%s' "$session_cap_over" >&2
    echo "  Find what is holding the memory there, get it under ${session_cap}, then re-run this." >&2
elif ! sudo diff -q "${DOTFILES_DIR}/devbox/session-scope-memory-guard.conf" "$SESSION_DROPIN" >/dev/null 2>&1; then
    echo "Installing ${SESSION_DROPIN}..."
    sudo mkdir -p "$(dirname "$SESSION_DROPIN")"
    sudo install -m 0644 "${DOTFILES_DIR}/devbox/session-scope-memory-guard.conf" "$SESSION_DROPIN"
    sudo systemctl daemon-reload
fi
if [ "$mem_total_kb" -ge "$SESSION_DROPIN_MIN_KB" ] && [ -z "$session_cap_over" ]; then
    session_scope=$(awk -F/ '/^0::/ {for (i = 1; i <= NF; i++) if ($i ~ /^session-[0-9]+\.scope$/) print $i}' /proc/self/cgroup)
    if [ -n "$session_scope" ]; then
        echo "$session_scope: MemoryMax=$(systemctl show "$session_scope" -p MemoryMax --value 2>/dev/null || echo unknown) (every live session scope takes this at the daemon-reload above, not at its next login)"
    fi
fi

if [ -n "${container:-}" ] || [ -f /.dockerenv ]; then
    exit 0
fi
retired_link="$HOME/.config/systemd/user/omp-box-memory-guard.service"
if [ -L "$retired_link" ] || [ -e "$retired_link" ]; then
    systemctl --user disable --now omp-box-memory-guard.service >/dev/null 2>&1 || true
    rm -f "$retired_link"
    systemctl --user daemon-reload
    echo "omp-box-memory-guard: removed the retired shed daemon's unit link ${retired_link}"
fi
