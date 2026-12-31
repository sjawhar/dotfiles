#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

user="$(id -un)"
nvme_home="${GO_ENV_NVME_HOME:-/mnt/nvme/$user}"
scratch_home="${GO_ENV_SCRATCH_HOME:-/mnt/scratch/$user}"
if [ ! -d "$nvme_home" ]; then
    echo "go-env: no $nvme_home, so Go's env file is left alone"
    exit 0
fi
build_cache="$nvme_home/gocache"
if [ -d "$scratch_home" ]; then build_cache="$scratch_home/gocache"; fi
module_cache="$nvme_home/gomodcache"

env_file="${GOENV:-${XDG_CONFIG_HOME:-$HOME/.config}/go/env}"
if [ "$env_file" = off ]; then
    echo "go-env: GOENV is off, so Go reads no env file and none is written"
    exit 0
fi

old=""
if [ -f "$env_file" ]; then old="$(cat "$env_file")"; fi
value_of() {
    local value
    value="$(printf '%s\n' "$old" | grep -E "^$1=" | tail -n 1)" || true
    if [ -n "$value" ]; then echo "${value#*=}"; else echo unset; fi
}
kept="$(printf '%s\n' "$old" | grep -v -E '^(GOCACHE|GOMODCACHE)=' | grep -v '^$')" || true
new="${kept:+$kept
}GOCACHE=$build_cache
GOMODCACHE=$module_cache"
if [ "$new" = "$old" ]; then
    echo "go-env: $env_file already names GOCACHE=$build_cache and GOMODCACHE=$module_cache"
    exit 0
fi

mkdir -p "$(dirname "$env_file")"
tmp="$(mktemp "$env_file.XXXXXX")"
printf '%s\n' "$new" >"$tmp"
mv "$tmp" "$env_file"
echo "go-env: $env_file: GOCACHE $(value_of GOCACHE) -> $build_cache, GOMODCACHE $(value_of GOMODCACHE) -> $module_cache"
