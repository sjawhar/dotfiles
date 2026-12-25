# shellcheck shell=bash disable=SC2034 # the scripts that source this file read leak_check_why
# Sourced by scripts/leak-check-pre-push and scripts/public-text-gate: how both find the shared public
# leak check, run it under a deadline, and what they do when it cannot finish. A finding (exit 3)
# refuses the push or the gh call. Anything else that is not a pass lets it go, with one line on
# stderr and one record, because a check that cannot finish must never block a write:
#   LEAK CHECK DID NOT FINISH: <why>. <This push to X | This gh call> went out unchecked.
# and a JSON line {"time","mode","destination","why"} appended to
# ${XDG_STATE_HOME:-$HOME/.local/state}/public-leak-check/misses.jsonl.

# leak_check_find: sets leak_check to the check, found in this order: $PUBLIC_LEAK_CHECK, then
# public-leak-check.sh on PATH, then the path written in
# ${XDG_CONFIG_HOME:-$HOME/.config}/public-leak-check/path. That file is per machine and never
# committed, because no committed file here may hold an absolute path (devbox/sami-devbox-provision,
# step leakcheck, writes it). When none of them names an executable file it returns 1 and sets
# leak_check_why to what it read.
leak_check_find() {
    local pointer="${XDG_CONFIG_HOME:-$HOME/.config}/public-leak-check/path"
    leak_check="${PUBLIC_LEAK_CHECK:-}"
    [[ -n "$leak_check" ]] || leak_check="$(command -v public-leak-check.sh 2> /dev/null)" || leak_check=""
    if [[ -z "$leak_check" && -s "$pointer" ]]; then
        { leak_check="$(< "$pointer")"; } 2> /dev/null || leak_check=""
    fi
    [[ -n "$leak_check" && -f "$leak_check" && -x "$leak_check" ]] && return 0
    if [[ -n "$leak_check" ]]; then
        leak_check_why="the leak check $leak_check is not an executable file"
    else
        leak_check_why="no leak check is installed (PUBLIC_LEAK_CHECK is unset, public-leak-check.sh is not on PATH, and $pointer names none)"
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

# leak_check_run MODE DESTINATION ARGS…: runs "$leak_check" ARGS…, with the caller's stdin and stderr,
# and returns 0 for a pass, 3 for a finding, and 4 when gh-guard asks for the call's stdin. Every
# other end, an exit of any other status or no exit within the deadline, goes to leak_check_unchecked
# and returns 0. The check stops itself after PUBLIC_LEAK_CHECK_DEADLINE seconds (60 when unset); the
# bound here, 10 s later, covers a check too old to do that, or one that hangs. `timeout` runs the
# check in a process group of its own and signals that whole group.
leak_check_run() {
    local mode="$1" destination="$2" deadline="${PUBLIC_LEAK_CHECK_DEADLINE:-60}" rc=0
    shift 2
    [[ "$deadline" =~ ^[0-9]{1,5}$ ]] && ((10#$deadline > 0)) || deadline=60
    deadline=$((10#$deadline + 10))
    if command -v timeout > /dev/null 2>&1; then
        timeout --kill-after=5 "$deadline" "$leak_check" "$@" || rc=$?
    else
        "$leak_check" "$@" || rc=$?
    fi
    case "$mode:$rc" in
        *:0 | *:3 | gh-guard:4) return "$rc" ;;
        *:124 | *:137) leak_check_unchecked "$mode" "$destination" "the leak check $leak_check did not finish within $deadline s" ;;
        *) leak_check_unchecked "$mode" "$destination" "the leak check $leak_check exited $rc" ;;
    esac
}
