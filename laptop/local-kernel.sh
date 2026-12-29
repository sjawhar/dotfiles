#!/bin/bash
set -euo pipefail

local_kernel=$("${LAPTOP_DIR}/build-kernel" --release)
pop_kernel=$(dpkg-query -W -f='${Version}' linux-system76 2>/dev/null || true)

if [[ -n $pop_kernel ]] && dpkg --compare-versions "$pop_kernel" ge 7.3.5; then
    if [[ $(uname -r) == "$local_kernel" ]]; then
        echo "NOTE: Pop's kernel $pop_kernel has AMD's DDC fix and starts at the next boot; then remove the local kernel $local_kernel (see laptop/local-kernel.sh)."
    elif dpkg -s "linux-image-$local_kernel" &>/dev/null; then
        echo "NOTE: Pop's kernel $pop_kernel has AMD's DDC fix; remove the local kernel $local_kernel (see laptop/local-kernel.sh)."
    fi
elif ! dpkg -s "linux-image-$local_kernel" &>/dev/null; then
    echo "NOTE: Pop's kernel lacks AMD's DDC fix and the local kernel $local_kernel is not installed; undocking can freeze the display."
    echo "  ${LAPTOP_DIR}/build-kernel && ${LAPTOP_DIR}/build-kernel --install, then reboot"
elif [[ $(uname -r) != "$local_kernel" ]]; then
    echo "NOTE: the local kernel $local_kernel is installed but $(uname -r) is running; reboot into $local_kernel."
fi
