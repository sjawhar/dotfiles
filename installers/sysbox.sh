#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SYSBOX_VERSION=0.7.2
SYSBOX_DEB_SHA256=50cde0e1124c2f028792ca66ab6b3949730ec38768dca1ef93d669802275ddd9

((EUID == 0)) || { echo "sysbox.sh: run as root (devbox/gce-host.sh)" >&2; exit 1; }

ensure_needrestart_keeps 50-sysbox sysbox containerd

if [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' sysbox-ce 2>/dev/null || true)" == "installed ${SYSBOX_VERSION}".* ]]; then
    echo "sysbox.sh: sysbox-ce $SYSBOX_VERSION already installed"
else
    command -v docker >/dev/null || { echo "sysbox.sh: install Docker first (installers/docker.sh)" >&2; exit 1; }
    sb_tmp="$(mktemp -d)"
    sb_deb="$sb_tmp/sysbox-ce_${SYSBOX_VERSION}.linux_amd64.deb"
    if curl -fsSL --retry 3 -o "$sb_deb" \
        "https://github.com/nestybox/sysbox/releases/download/v${SYSBOX_VERSION}/sysbox-ce_${SYSBOX_VERSION}.linux_amd64.deb" \
        && install_checked_deb "$sb_deb" "$SYSBOX_DEB_SHA256"; then
        rm -rf -- "$sb_tmp"
    else
        sb_status=$?
        rm -rf -- "$sb_tmp"
        exit "$sb_status"
    fi
    echo "sysbox.sh: installed sysbox-ce $SYSBOX_VERSION"
fi
sysbox-runc --version
