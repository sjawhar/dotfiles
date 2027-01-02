#!/bin/bash
set -euo pipefail

mkdir -p ~/.config/systemd/user
ensure_link "${LAPTOP_DIR}/cosmic-applet-network-rebuild.service" ~/.config/systemd/user/cosmic-applet-network-rebuild.service
ensure_link "${LAPTOP_DIR}/cosmic-applet-network-rebuild.path" ~/.config/systemd/user/cosmic-applet-network-rebuild.path
systemctl --user daemon-reload 2>/dev/null || true
if systemctl --user enable --now cosmic-applet-network-rebuild.path 2>/dev/null; then
    systemctl --user start --no-block cosmic-applet-network-rebuild.service
else
    echo "NOTE: could not enable cosmic-applet-network-rebuild.path (no user systemd session here?); the network applet leaks system-bus match rules."
    echo "  ${LAPTOP_DIR}/build-cosmic-applet-network, then log out and in"
fi
