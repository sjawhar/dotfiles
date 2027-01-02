#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

marker="# Written by installers/cache-config.sh in the dotfiles. Delete this line to keep your own edits."

user="$(id -un)"
nvme_home="${CACHE_CONFIG_NVME_HOME:-/mnt/nvme/$user}"
scratch_home="${CACHE_CONFIG_SCRATCH_HOME:-/mnt/scratch/$user}"
if [ ! -d "$nvme_home" ]; then
    echo "cache-config: no $nvme_home, so the uv, pip and bun config files are left alone"
    exit 0
fi
cache_home="$nvme_home" link_mode=""
if [ -d "$scratch_home" ]; then
    cache_home="$scratch_home"
    link_mode=$'\nlink-mode = "copy"'
fi
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"

write_config() {
    local file="$1" want="$marker"$'\n'"$2" have="" first="" tmp
    if [ -e "$file" ] || [ -L "$file" ]; then
        { IFS= read -r first <"$file"; } 2>/dev/null || true
        if [ "$first" != "$marker" ]; then
            echo "WARNING: cache-config: $file was not written here, so it is left as it is; add by hand:" >&2
            printf '%s\n' "$2" | sed 's/^/    /' >&2
            return 0
        fi
        have="$(cat "$file")"
        if [ "$have" = "$want" ]; then
            echo "cache-config: $file is already up to date"
            return 0
        fi
    fi
    mkdir -p "$(dirname "$file")"
    tmp="$(mktemp "$file.XXXXXX")"
    printf '%s\n' "$want" >"$tmp"
    mv "$tmp" "$file"
    echo "cache-config: wrote $file"
}

write_config "$config_home/uv/uv.toml" "cache-dir = \"$cache_home/cache/uv\"$link_mode"
write_config "$config_home/pip/pip.conf" "[global]
cache-dir = $cache_home/cache/pip"
write_config "${XDG_CONFIG_HOME:-$HOME}/.bunfig.toml" "[install.cache]
dir = \"$nvme_home/cache/bun\""
