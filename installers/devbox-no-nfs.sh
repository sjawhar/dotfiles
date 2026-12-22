#!/bin/bash
# Install the devbox module policy without loading or unloading any modules.
set -euo pipefail

dotfiles="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$dotfiles/devbox/modprobe.d/devbox-no-nfs.conf"
dest="${INSTALL_ROOT:-}/etc/modprobe.d/devbox-no-nfs.conf"
owner="${INSTALL_OWNER:-0:0}"

if [[ ! -L "$dest" ]] && cmp -s -- "$src" "$dest" &&
    [[ "$(stat -c '%u:%g %a' -- "$dest")" == "$owner 644" ]]; then
    exit 0
fi
sudo -n install -D -T -o "${owner%%:*}" -g "${owner##*:}" -m 0644 -- "$src" "$dest"
