# shellcheck shell=bash disable=SC2034 # the scripts that source this file read leak_check_why
# Sourced by scripts/leak-check-pre-push and scripts/public-text-gate: how both find the shared public
# leak check, run it under a deadline, and what they do when it cannot finish. A finding (exit 3)
# refuses the push or the gh call. Anything else that is not a pass lets it go, with one line on
# stderr and one record, because a check that cannot finish must never block a write:
#   LEAK CHECK DID NOT FINISH: <why>. <This push to X | This gh call> went out unchecked.
# and a JSON line {"time","mode","destination","why"} appended to
# ${XDG_STATE_HOME:-$HOME/.local/state}/public-leak-check/misses.jsonl.

# leak_check_find [installed]: sets leak_check to the check. The installed check is the path written in
# ${XDG_CONFIG_HOME:-$HOME/.config}/public-leak-check/path, a file per machine that is never committed,
# because no committed file here may hold an absolute path (devbox/leak-check-install writes it). Where
# that file exists, it alone names the check. Where it does not, an image's check is
# $PUBLIC_LEAK_CHECK, then public-leak-check.sh on PATH; with `installed` (a host push) there is none.
# When nothing names an executable file it returns 1 and sets leak_check_why to what it read.
leak_check_find() {
    local pointer="${XDG_CONFIG_HOME:-$HOME/.config}/public-leak-check/path" read=1
    leak_check=""
    if [[ -e "$pointer" || -L "$pointer" ]]; then
        # Only a readable regular file is read: a FIFO there would block before the deadline starts.
        if [[ ! -f "$pointer" || ! -r "$pointer" ]]; then
            leak_check_why="the pointer $pointer is not a readable regular file"
            return 1
        fi
        { leak_check="$(< "$pointer")"; } 2> /dev/null || read=0
        if ((!read)) || [[ -z "$leak_check" ]]; then
            leak_check_why="the pointer $pointer cannot be read or names nothing"
            return 1
        fi
    elif [[ "${1:-}" != installed ]]; then
        leak_check="${PUBLIC_LEAK_CHECK:-}"
        [[ -n "$leak_check" ]] || leak_check="$(command -v public-leak-check.sh 2> /dev/null)" || leak_check=""
    fi
    [[ -n "$leak_check" && -f "$leak_check" && -x "$leak_check" ]] && return 0
    if [[ -n "$leak_check" ]]; then
        leak_check_why="the leak check $leak_check is not an executable file"
    elif [[ "${1:-}" == installed ]]; then
        leak_check_why="no leak check is installed ($pointer does not exist)"
    else
        leak_check_why="no leak check is installed ($pointer does not exist, PUBLIC_LEAK_CHECK is unset, and public-leak-check.sh is not on PATH)"
    fi
    return 1
}

# leak_check_json TEXT: TEXT as the inside of a JSON string.
leak_check_json() {
    local s="$1"
    s="${s//\\/\\\\}" s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}" s="${s//$'\t'/\\t}" s="${s//$'\r'/\\r}"
    printf '%s' "${s//[[:cntrl:]]/}"
}

# leak_check_unchecked MODE DESTINATION WHY: the warning line and the record of a write that went out
# unchecked. MODE is pre-push or gh-guard; DESTINATION is the push's OWNER/REPO, or empty. A record
# that cannot be written is left out. Returns 0.
leak_check_unchecked() {
    local mode="$1" destination="$2" why="$3" what="This gh call" dir
    [[ "$mode" != pre-push ]] || what="This push${destination:+ to $destination}"
    printf 'LEAK CHECK DID NOT FINISH: %s. %s went out unchecked.\n' "$why" "$what" >&2
    dir="${XDG_STATE_HOME:-$HOME/.local/state}/public-leak-check"
    {
        mkdir -p -- "$dir" &&
            printf '{"time":"%s","mode":"%s","destination":"%s","why":"%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
                "$mode" "$(leak_check_json "$destination")" "$(leak_check_json "$why")" >> "$dir/misses.jsonl"
    } 2> /dev/null || true
    return 0
}

# leak_check_reap RUN: kills, by exact pid, each process of this user whose environment holds
# PUBLIC_LEAK_CHECK_RUN=RUN: what a check left running when it ended. One grep, itself bounded at 5 s,
# reads every /proc/<pid>/environ this user may read; the verdict of the check is kept whatever it finds.
leak_check_reap() {
    local file pid
    while IFS= read -r file; do
        pid="${file#/proc/}" pid="${pid%/environ}"
        [[ "$pid" =~ ^[0-9]+$ && "$pid" != "$$" ]] && kill -KILL "$pid" 2> /dev/null
    done < <(timeout 5 grep -lzxF -- "PUBLIC_LEAK_CHECK_RUN=$1" /proc/[0-9]*/environ 2> /dev/null)
    return 0
}

# leak_check_run MODE DESTINATION ARGS…: runs "$leak_check" ARGS…, with the caller's stdin, and
# returns 0 for a pass, 3 for a finding, and 4 when gh-guard asks for the call's stdin. Every other
# end, an exit of any other status or no exit within the deadline, goes to leak_check_unchecked and
# returns 0.
# The check's stdout and stderr are held in a private file and printed, on stderr, only for those three
# ends, which are the check's own verdicts; for any other end they are dropped, because a check that
# failed may have echoed what it was reading.
# The whole run takes at most PUBLIC_LEAK_CHECK_DEADLINE seconds (60 when unset). The check is told a
# second less, so one that stops itself says so in its own words first. `timeout` runs the check in a
# process group of its own and kills that whole group; without `timeout` the check does not run. Every
# process the check starts carries PUBLIC_LEAK_CHECK_RUN, a token of this run, in its environment; once
# the check has ended, however it ended, whatever still carries it (a child that left the group with
# setsid) is killed too (leak_check_reap).
leak_check_run() {
    local mode="$1" destination="$2" deadline="${PUBLIC_LEAK_CHECK_DEADLINE:-60}" rc=0 err run
    shift 2
    [[ "$deadline" =~ ^[0-9]{1,5}$ ]] && ((10#$deadline > 0)) || deadline=60
    deadline=$((10#$deadline))
    if ! command -v timeout > /dev/null 2>&1; then
        leak_check_unchecked "$mode" "$destination" "timeout is not installed, so the leak check cannot be bounded"
        return 0
    fi
    if ! err="$(mktemp 2> /dev/null)"; then
        leak_check_unchecked "$mode" "$destination" "cannot make a private file for the leak check's diagnostics"
        return 0
    fi
    run="$$.$RANDOM$RANDOM.$(date +%s%N)"
    PUBLIC_LEAK_CHECK_RUN="$run" PUBLIC_LEAK_CHECK_DEADLINE=$((deadline > 1 ? deadline - 1 : 1)) \
        timeout --kill-after=1 "$deadline" "$leak_check" "$@" > "$err" 2>&1 || rc=$?
    leak_check_reap "$run"
    case "$mode:$rc" in
        *:0 | *:3 | gh-guard:4)
            cat -- "$err" >&2
            rm -f -- "$err"
            return "$rc"
            ;;
        *:124 | *:137) leak_check_unchecked "$mode" "$destination" "the leak check $leak_check did not finish within $deadline s" ;;
        *) leak_check_unchecked "$mode" "$destination" "the leak check $leak_check exited $rc" ;;
    esac
    rm -f -- "$err"
}
