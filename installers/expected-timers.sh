#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

list="$HOME/.dotfiles/devbox/expected-timers.txt"
check=no
[[ "${1:-}" == "--check" ]] && check=yes

[[ -r "$list" ]] || {
    echo "expected-timers: $list is missing; advance ~/.dotfiles to a main that has it" >&2
    exit 1
}
if [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; then
    echo "expected-timers: this is an agentbox; the host systemd cannot see its ~/.config/systemd." >&2
    echo "  Run $0 from a host shell instead." >&2
    exit 1
fi

if [[ "$check" == no ]]; then
    systemctl --user daemon-reload
fi

armed=0 already=0 left=0 failed=0 retired=0 services=0

arm() {
    local name="$1" base="$2" err status=0 said="" line
    shift 2
    { err="$("$@" 2>&1 >&3 3>&-)" || status=$?; } 3>&1
    if ((status == 0)); then
        [[ -z "$err" ]] || printf '%s\n' "$err" >&2
        return 0
    fi
    while IFS= read -r line; do
        if [[ -n "$line" ]]; then said+="${said:+; }${line#"$base: "}"; fi
    done <<<"$err"
    echo "expected-timers: could not arm $name: ${said:-$1 exited $status}" >&2
    return "$status"
}

for link in "$HOME/.config/systemd/user"/*.timer; do
    [[ -L "$link" && ! -e "$link" ]] || continue
    name="${link##*/}"
    for candidate in omp devbox; do
        hit=0
        links_to "$link" "$HOME/.dotfiles/$candidate/$name" || hit=$?
        if ((hit == 2)); then
            failed=$((failed + 1))
            continue
        fi
        ((hit == 0)) || continue
        if [[ "$check" == yes ]]; then
            echo "$name: ARMED, BUT ~/.dotfiles/$candidate NO LONGER HAS ITS UNIT"
            failed=$((failed + 1))
        elif disarm_user_timer "$candidate" "${name%.timer}"; then
            retired=$((retired + 1))
        else
            failed=$((failed + 1))
        fi
    done
done

for link in "$HOME/.config/systemd/user"/*.wants/*.service "$HOME/.config/systemd/user"/*.service; do
    [[ -L "$link" && ! -e "$link" ]] || continue
    name="${link##*/}"
    for candidate in omp devbox; do
        hit=0
        links_to "$link" "$HOME/.dotfiles/$candidate/$name" || hit=$?
        if ((hit == 2)); then
            failed=$((failed + 1))
            continue
        fi
        ((hit == 0)) || continue
        if [[ "$check" == yes ]]; then
            echo "$name: LINKED, BUT ~/.dotfiles/$candidate NO LONGER HAS ITS UNIT ($link)"
            failed=$((failed + 1))
            continue
        fi
        state="$(systemctl --user is-active "$name" 2>/dev/null)" || true
        if [[ "$state" != inactive && "$state" != failed ]]; then
            echo "$name: is ${state:-unknown}, but ~/.dotfiles/$candidate no longer has its unit; $link stays until it is stopped" >&2
            failed=$((failed + 1))
            continue
        fi
        if rm -- "$link"; then
            echo "$name: removed $link (~/.dotfiles/$candidate no longer has its unit)"
            services=$((services + 1))
        else
            failed=$((failed + 1))
        fi
    done
done
if ((services)); then
    systemctl --user daemon-reload || failed=$((failed + 1))
fi

while read -r line; do
    name="${line%%#*}"
    name="${name%% *}"
    name="${name// /}"
    [[ -n "$name" ]] || continue
    fields=" ${line%%#*} "
    if [[ "$fields" =~ [[:space:]]scope=system([[:space:]]|$) ]]; then
        echo "expected-timers: skipping $name (system scope)"
        continue
    fi
    [[ "$name" == *.timer ]] || name="$name.timer"
    base="${name%.timer}"

    dir=""
    for candidate in omp devbox; do
        [[ -f "$HOME/.dotfiles/$candidate/$name" ]] && dir="$candidate" && break
    done

    if systemctl --user is-enabled --quiet "$name" 2>/dev/null \
        && systemctl --user is-active --quiet "$name" 2>/dev/null; then
        already=$((already + 1))
        continue
    fi
    if [[ "$check" == yes ]]; then
        echo "$name: NOT ARMED ($(systemctl --user is-enabled "$name" 2>&1 || true)/$(systemctl --user is-active "$name" 2>&1 || true))"
        failed=$((failed + 1))
        continue
    fi
    if user_unit_stopped_on_purpose "$name" ${dir:+"$HOME/.dotfiles/$dir"}; then
        left=$((left + 1))
        continue
    fi
    if [[ -n "$dir" ]]; then
        if arm "$name" "$base" arm_user_timer "$dir" "$base"; then
            armed=$((armed + 1))
        else
            failed=$((failed + 1))
        fi
        continue
    fi
    if ! systemctl --user cat "$name" >/dev/null 2>&1; then
        echo "expected-timers: could not arm $name: no unit file in ~/.dotfiles/omp, ~/.dotfiles/devbox or this user manager." >&2
        echo "  Its owner must put the unit back, or take the name out of $list." >&2
        failed=$((failed + 1))
        continue
    fi
    if arm "$name" "$base" systemctl_reporting "$base" --user enable --now "$name"; then
        echo "$name: armed where it stands (its units are not in ~/.dotfiles)"
        armed=$((armed + 1))
    else
        failed=$((failed + 1))
    fi
done < "$list"

root_timer="$(dirname "${BASH_SOURCE[0]}")/agent-clean-timer.sh"
if [[ -f "$root_timer" ]]; then
    if [[ "$check" == yes ]]; then
        bash "$root_timer" --check || failed=$((failed + 1))
    else
        bash "$root_timer" || failed=$((failed + 1))
    fi
fi

echo "expected-timers: $already already armed, $armed armed now, $left left alone, $failed could not be armed, $retired retired timers disarmed, $services retired service links removed"
[[ "$failed" -eq 0 ]]
