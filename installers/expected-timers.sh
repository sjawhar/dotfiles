#!/bin/bash
# Arm every user timer in devbox/expected-timers.txt: link its units, then `enable --now`. Disarm every
# timer whose unit file this repository has removed, and remove every service link left leading to
# a unit file this repository has removed.
#
# A linked .service is not an armed timer. This installer asks systemd to enable and start
# each user timer in the list. It is idempotent: enabling an enabled timer and starting a running
# one change nothing. A timer someone disabled and stopped stays stopped, and the run names
# it and counts it as left alone; take its line out of the list to retire it. Each timer it could
# not arm is named on a line of its own ("expected-timers: could not arm <name>: ..."), with the
# systemctl command that failed, its exit status and its stderr, before the run's count line.
#
# A timer this repository retired by deleting its unit files is still armed on a box that linked
# it: its link in ~/.config/systemd/user points at ~/.dotfiles/omp/<name>.timer or
# ~/.dotfiles/devbox/<name>.timer, which is gone. Each such timer is stopped, and its links and its
# service's are removed (disarm_user_timer), so an update that deletes a timer turns it off on the
# box. Its service follows the rule below: .wants links first, and none while the service runs.
#
# A service linked with no timer (a box watch's installer linked its .service, and `enable` a link
# in a .wants directory) is left the same way when its unit file goes. Each such link, top-level or
# in a .wants directory, that leads to ~/.dotfiles/omp/<name>.service or
# ~/.dotfiles/devbox/<name>.service, which is gone, is removed and named. A link to a unit outside
# ~/.dotfiles is not this repository's and stays. A service still running keeps its links and the
# run fails, naming it: stopping it is a person's call.
#
# The root timer is listed for the watch; its own installer, run last, installs and arms it. The
# root unit user-recover@<uid>.service (devbox/user-recover) is not a timer; its installer runs after
# that one and installs and starts it.
#
# Standalone installer, not sourced by install.sh. Run it on the host (never inside an
# agentbox, which has its own ~/.config/systemd that the host manager never reads) after a
# reset, after adding a name to the list, or whenever you want to be sure. scripts/dotfiles-sync
# runs it after every update of a dev box's ~/.dotfiles.
#
#   installers/expected-timers.sh            arm listed user timers, disarm every retired one,
#                                            remove every retired service link
#   installers/expected-timers.sh --check    say what is wrong, change nothing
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

# A unit file an update changed in place takes effect only once the manager reads it again, and a
# timer already enabled and running is counted below without being touched, so reload first: a
# timer whose schedule changed, or a service whose command did, then runs as its file now says.
if [[ "$check" == no ]]; then
    systemctl --user daemon-reload
fi

armed=0 already=0 left=0 failed=0 retired=0 services=0

# Arm the timer NAME (BASE without .timer) by the command after them: its stdout passes through and
# its stderr is kept. On success its stderr passes through too. On failure the timer is named on a
# line of its own with what the command said on stderr (each line without its "BASE: " prefix,
# joined with "; "): arm_user_timer and systemctl_reporting say which systemctl step failed, its exit
# status and its stderr. Returns the command's exit status.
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

# The retired timers first: a link that leads, however it is written (relative, or through another
# name of ~/.dotfiles), to a unit file ~/.dotfiles no longer has.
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

# Then the retired service links the timers above did not take with them. The .wants links go first:
# one that leads through the top-level link resolves to the unit file only while that link stands.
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
        # An answer that is none of systemd's states (the manager unreachable, say) keeps the link,
        # so a later run still finds it and tries again.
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
    # System timers are installed separately, not in the user manager.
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

    # Where its unit files live, if this repository has them. A timer whose units are only in
    # ~/.config/systemd/user (a lane's own) is enabled where it stands.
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
        # Links both units and proves systemd scheduled the timer.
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

for root_installer in agent-clean-timer.sh user-recover.sh; do
    root_installer="$(dirname "${BASH_SOURCE[0]}")/$root_installer"
    [[ -f "$root_installer" ]] || continue
    if [[ "$check" == yes ]]; then
        bash "$root_installer" --check || failed=$((failed + 1))
    else
        bash "$root_installer" || failed=$((failed + 1))
    fi
done

echo "expected-timers: $already already armed, $armed armed now, $left left alone, $failed could not be armed, $retired retired timers disarmed, $services retired service links removed"
[[ "$failed" -eq 0 ]]
