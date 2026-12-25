#!/bin/bash
set -euo pipefail

# Patched cosmic-applet-network: cosmic-applets built with nmrs's fix
# (freedesktop-rs/nmrs#635), so the network applet stops leaking system-bus
# match rules (pop-os/cosmic-applets#1648). Left running, the leak fills this
# user's system-bus quota, and the bus disconnects other clients of the user:
# on 2026-12-21 it dropped WirePlumber, which left Bluetooth headphones
# without A2DP until WirePlumber restarted.
#
# Upstream:  fixed in nmrs 2e4e5328, in no nmrs release yet; cosmic-applets
#            needs only the nmrs bump once one has it.
# Build:     laptop/build-cosmic-applet-network builds it and writes the
#            desktop entry that makes cosmic-panel run it (from the next login).
#            cosmic-applet-network-rebuild.path runs the build again after
#            each apt upgrade of cosmic-applets.
# Rollback:  systemctl --user disable --now cosmic-applet-network-rebuild.path
#            rm ~/.local/share/applications/com.system76.CosmicAppletNetwork.desktop
#            then log out and in.
#
# Once Pop's cosmic-applets locks an nmrs release with the fix (the build
# fails with a desktop notification on any nmrs but 3.5.13): do the rollback,
# then delete this installer, laptop/build-cosmic-applet-network, the two
# cosmic-applet-network-rebuild units and their lines in laptop/install.sh.

mkdir -p ~/.config/systemd/user
ensure_link "${LAPTOP_DIR}/cosmic-applet-network-rebuild.service" ~/.config/systemd/user/cosmic-applet-network-rebuild.service
ensure_link "${LAPTOP_DIR}/cosmic-applet-network-rebuild.path" ~/.config/systemd/user/cosmic-applet-network-rebuild.path
systemctl --user daemon-reload 2>/dev/null || true
if systemctl --user enable --now cosmic-applet-network-rebuild.path 2>/dev/null; then
    # Builds in the background when the build is missing or older than the package.
    systemctl --user start --no-block cosmic-applet-network-rebuild.service
else
    echo "NOTE: could not enable cosmic-applet-network-rebuild.path (no user systemd session here?); the network applet leaks system-bus match rules."
    echo "  ${LAPTOP_DIR}/build-cosmic-applet-network, then log out and in"
fi
