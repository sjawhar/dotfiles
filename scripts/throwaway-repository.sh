# shellcheck shell=bash disable=SC2034

throwaway="" throwaway_remotes="" throwaway_common="" throwaway_root="" throwaway_found="" throwaway_path=""
throwaway_roots=()
throwaway_roots_read=0

throwaway_read_roots() {
    local user root
    local -a resolved=()
    ((throwaway_roots_read)) && return 0
    throwaway_roots_read=1
    user="$(id -un 2> /dev/null)" || user=""
    mapfile -d '' -t resolved < <(realpath -ez -- ${TMPDIR:+"$TMPDIR"} /tmp /var/tmp \
        ${user:+"/mnt/nvme/$user/session-tmp" "/mnt/scratch/$user/session-tmp"} 2> /dev/null)
    for root in ${resolved[@]+"${resolved[@]}"}; do
        if [[ "$root" == /* && "$root" != / ]]; then throwaway_roots+=("$root"); fi
    done
    return 0
}

throwaway_under_root() {
    local root
    throwaway_found=""
    throwaway_read_roots
    for root in ${throwaway_roots[@]+"${throwaway_roots[@]}"}; do
        if [[ "$1" == "$root"/* ]]; then
            throwaway_found="$root"
            return 0
        fi
    done
    return 1
}

throwaway_temporary_root() {
    local path
    path="$(realpath -m -- "$1" 2> /dev/null)" || return 1
    throwaway_under_root "$path"
}

throwaway_local_path() {
    local url="$1"
    throwaway_path=""
    if [[ "$url" == file://* ]]; then
        url="${url#file://}"
        [[ "$url" != *%* ]] || return 1
    fi
    [[ "$url" == /* && "$url" != *::* && "$url" != *://* ]] || return 1
    throwaway_path="$url"
}

throwaway_repository() {
    local remotes name push urls url code=0 path common
    local -a paths=() resolved=()
    throwaway="" throwaway_remotes="no remote" throwaway_common="" throwaway_root=""
    if ! remotes="$("$@" remote 2> /dev/null)"; then
        throwaway="remote-unread"
        return 1
    fi
    if [[ -n "$remotes" ]]; then
        while IFS= read -r name; do
            for push in "" --push; do
                if ! urls="$("$@" remote get-url ${push:+"$push"} --all -- "$name" < /dev/null 2> /dev/null)"; then
                    throwaway="remote-unread"
                    return 1
                fi
                while IFS= read -r url; do
                    if ! throwaway_local_path "$url"; then
                        throwaway="remote"
                        return 1
                    fi
                    paths+=("$throwaway_path")
                done <<< "$urls"
            done
        done <<< "$remotes"
        "$@" config --get-regexp '^remote\..*\.vcs$' > /dev/null 2>&1 || code=$?
        case "$code" in
            0) throwaway="remote"; return 1 ;;
            1) ;;
            *) throwaway="remote-unread"; return 1 ;;
        esac
        mapfile -d '' -t resolved < <(realpath -ez -- "${paths[@]}" 2> /dev/null)
        if ((${#resolved[@]} != ${#paths[@]})); then
            throwaway="remote"
            return 1
        fi
        for path in "${resolved[@]}"; do
            if ! throwaway_under_root "$path"; then
                throwaway="remote"
                return 1
            fi
        done
        throwaway_remotes="only remotes under a temporary root"
    fi
    if ! common="$("$@" rev-parse --path-format=absolute --git-common-dir 2> /dev/null)" ||
        ! common="$(realpath -e -- "$common" 2> /dev/null)"; then
        throwaway="common-unread"
        return 1
    fi
    throwaway_common="$common"
    if throwaway_under_root "$common"; then
        throwaway_root="$throwaway_found"
        throwaway="yes"
        return 0
    fi
    throwaway="no-root"
    return 1
}
