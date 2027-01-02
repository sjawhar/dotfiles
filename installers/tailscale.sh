#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

TAILSCALE_VERSION=1.106.4
TAILSCALE_DEB_SHA256=12f8cf7b1da6537686f8c0019878d1b912c064e3974d22c6826dde3534bfa8d3

((EUID == 0)) || { echo "tailscale.sh: run as root (devbox/gce-host.sh)" >&2; exit 1; }

if [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' tailscale 2>/dev/null || true)" == "installed $TAILSCALE_VERSION" ]]; then
    echo "tailscale.sh: tailscale $TAILSCALE_VERSION already installed"
else
    ts_tmp="$(mktemp -d)"
    ts_deb="$ts_tmp/tailscale_${TAILSCALE_VERSION}_amd64.deb"
    if curl -fsSL --retry 3 -o "$ts_deb" \
        "https://pkgs.tailscale.com/stable/ubuntu/pool/tailscale_${TAILSCALE_VERSION}_amd64.deb" \
        && install_checked_deb "$ts_deb" "$TAILSCALE_DEB_SHA256"; then
        rm -rf -- "$ts_tmp"
    else
        ts_status=$?
        rm -rf -- "$ts_tmp"
        exit "$ts_status"
    fi
    echo "tailscale.sh: installed tailscale $TAILSCALE_VERSION"
fi
if [[ -d /run/systemd/system ]]; then
    systemctl enable --now tailscaled.service
fi

ts_host="${TAILSCALE_HOSTNAME:-$(hostname -s)}"
ts_state="$(tailscale status --self --json 2>/dev/null \
    | jq -r '[.BackendState, .Self.HostName, ((.Self.Tags // []) | join(","))] | join(" ")' 2>/dev/null || true)"
read -r ts_backend ts_name ts_tags <<<"$ts_state"
if [[ "$ts_backend" == Running && "$ts_name" == "$ts_host" && -z "$ts_tags" ]]; then
    echo "tailscale.sh: already on the tailnet as $ts_host, untagged"
else
    ts_up=(tailscale up --hostname="$ts_host" --ssh --advertise-tags=)
    if [[ -n "$ts_tags" ]]; then
        ts_up+=(--force-reauth)
    fi
    echo "tailscale.sh: sign in at the login URL tailscale up prints below, as the account that owns this tailnet"
    "${ts_up[@]}"
    echo "tailscale.sh: joined the tailnet as $ts_host, untagged"
fi
