# shellcheck shell=bash

mount_below() {
    local table="${MOUNTINFO:-/proc/self/mountinfo}"
    [[ -r "$table" ]] || return 2
    DIR="${1%/}" awk '
        BEGIN { dir = ENVIRON["DIR"] }
        {
            point = $5
            gsub(/\\040/, " ", point); gsub(/\\011/, "\t", point); gsub(/\\012/, "\n", point)
            gsub(/\\134/, "\\", point)
            if (point == dir || index(point, dir "/") == 1) { print point; found = 1; exit }
        }
        END { exit !found }' "$table"
}
