#!/bin/bash
# Sysbox CE, the container runtime every agent box runs under (scripts/agentbox, RUNTIME
# sysbox-runc): root in a box is an unprivileged user namespace on the host, and the box runs its
# own dockerd.
#
# Root-level role installer: devbox/gce-host.sh sources it with sudo, after Docker, because the
# package registers sysbox-runc in /etc/docker/daemon.json and can restart dockerd.
# Upgrading also restarts the Sysbox services. Drain running Sysbox containers first.
#
# Idempotent: installs unless the pinned version is fully installed (dpkg status `installed`; a
# held package counts), and writes needrestart's file only when it differs.
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# Checksum of the amd64 Debian package in the upstream release notes.
SYSBOX_VERSION=0.7.2
SYSBOX_DEB_SHA256=50cde0e1124c2f028792ca66ab6b3949730ec38768dca1ef93d669802275ddd9

((EUID == 0)) || { echo "sysbox.sh: run as root (devbox/gce-host.sh)" >&2; exit 1; }

# needrestart, which apt runs after every upgrade, restarted sysbox.service (sysbox-fs and
# sysbox-mgr with it) and containerd.service under 43 running agent boxes on sami-devbox on
# 2026-12-24, after unattended-upgrades took a libc6 update at 06:32Z. Sysbox cannot take running
# containers back (nestybox/sysbox#227): from 06:56Z `docker exec` into every box failed (exit 128,
# "unsafe procfs detected"), and in each box /proc/uptime read "Transport endpoint is not
# connected". needrestart already leaves Docker alone (its own default, qr(^docker) => 0). Now it
# lists these two and restarts neither: restart them by hand, after draining the boxes.
ensure_needrestart_keeps 50-sysbox sysbox containerd

# The installed package version adds a suffix, for example 0.7.2.linux.
if [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' sysbox-ce 2>/dev/null || true)" == "installed ${SYSBOX_VERSION}".* ]]; then
    echo "sysbox.sh: sysbox-ce $SYSBOX_VERSION already installed"
else
    command -v docker >/dev/null || { echo "sysbox.sh: install Docker first (installers/docker.sh)" >&2; exit 1; }
    sb_tmp="$(mktemp -d)"
    sb_deb="$sb_tmp/sysbox-ce_${SYSBOX_VERSION}.linux_amd64.deb"
    # The checked file itself, never apt's copy of it (install_checked_deb, installers/lib.sh).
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
