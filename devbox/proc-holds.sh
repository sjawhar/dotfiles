# shellcheck shell=bash
# shellcheck disable=SC2154

stream() {
    local limit=$1 delim=$2 rc=0
    shift 2
    exec 2>/dev/null
    if ((limit > 0)); then
        timeout -s KILL "$limit" "$@" || rc=$?
    else
        rc=137
    fi
    printf '\1end\t%d%b' "$rc" "$delim"
}

next_record() {
    local wait=$((deadline - EPOCHSECONDS)) rc=0
    stream_end=deadline
    ((wait > 0)) || return 1
    IFS= read -r -d "$1" -t "$wait" record || rc=$?
    if ((rc != 0)); then
        ((rc > 128)) || stream_end=lost
        return 1
    fi
    if [[ "$record" == $'\1end\t'* ]]; then
        stream_end="${record#*$'\t'}"
        return 1
    fi
}

proc_holds_read() {
    local want
    if ((EPOCHSECONDS >= deadline)); then
        stream_end=deadline
        return 1
    fi
    for want in "$@"; do
        [[ "$stream_end" == "$want" ]] && return 0
    done
    return 1
}

proc_holds() {
    local proc="$1" root="$2" callback="$3" link target pid kind value saw_self="" vars
    shift 3
    while next_record $'\n'; do
        link="${record%%$'\t'*}"
        target="${record#*$'\t'}"
        pid="${link#"$proc"/}"
        pid="${pid%%/*}"
        [[ "$pid" == "$$" ]] && saw_self=1
        [[ "$target" == "$root" || "$target" == "$root"/* ]] || continue
        kind="${link##*/}"
        [[ "$kind" =~ ^[0-9]+$ ]] && kind="an open file"
        "$callback" "$pid" "$kind" "$target"
    done < <(printf '%s\0' "$proc"/[0-9]*/fd "$proc"/[0-9]*/cwd "$proc"/[0-9]*/exe "$proc"/[0-9]*/root |
        stream "$((deadline - EPOCHSECONDS))" '\n' \
            find -files0-from - -maxdepth 1 -ignore_readdir_race -type l -printf '%p\t%l\n')
    proc_holds_read 0 1 || return 1
    if [[ -d "$proc/$$" && -z "$saw_self" ]]; then
        stream_end="blind: the scan of $proc did not list this process ($$)"
        return 1
    fi

    while next_record $'\n'; do
        pid="${record#"$proc"/}"
        pid="${pid%%/*}"
        "$callback" "$pid" "a mapped file" "${record#*:}"
    done < <(printf '%s\0' "$proc"/[0-9]*/maps |
        stream "$((deadline - EPOCHSECONDS))" '\n' xargs -0 grep -Ho -- "${root}/[^[:space:]]*")
    proc_holds_read 0 123 || return 1

    while next_record ''; do
        pid="${record#"$proc"/}"
        pid="${pid%%/*}"
        value="${record#*:}"
        [[ "$value" == "$root" || "$value" == "$root"/* ]] || continue
        "$callback" "$pid" "an argument" "$value"
    done < <(printf '%s\0' "$proc"/[0-9]*/cmdline |
        stream "$((deadline - EPOCHSECONDS))" '\0' xargs -0 grep -zaoH -- "${root}\(/.*\)\?$")
    proc_holds_read 0 123 || return 1

    (($#)) || return 0
    vars="$(
        IFS='|'
        printf '%s' "$*"
    )"
    while next_record ''; do
        pid="${record#"$proc"/}"
        pid="${pid%%/*}"
        value="${record#*:}"
        "$callback" "$pid" "${value%%=*}" "${value#*=}"
    done < <(printf '%s\0' "$proc"/[0-9]*/environ |
        stream "$((deadline - EPOCHSECONDS))" '\0' xargs -0 grep -zaoH -E -- "(${vars})=${root}/[^[:space:]]*")
    proc_holds_read 0 123
}
