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
# Build:     laptop/build-cosmic-applet-network, then pkill -fx cosmic-applet-network
#            (cosmic-panel starts the applet again, from the new build). Not
#            pkill -x: the kernel cuts process names to 15 characters, and
#            cosmic-applet-notifications has the same first 15.
# Rollback:  rm ~/.local/bin/cosmic-applet-network; pkill -fx cosmic-applet-network
#
# Once Pop's cosmic-applets locks an nmrs release with the fix (the build
# script refuses any nmrs but 3.5.13): delete this installer,
# laptop/build-cosmic-applet-network, their line in laptop/install.sh, and
# ~/.local/bin/cosmic-applet-network.

applet_bin=~/.local/libexec/cosmic-applets
applet_link=~/.local/bin/cosmic-applet-network

# cosmic-panel starts each applet by name from its PATH, where ~/.local/bin
# comes before /usr/bin, and the multicall binary picks the applet from that
# name. Only the network applet is linked; the others keep Pop's binary. The
# link is made only once the build exists: a link to a missing binary would
# leave the panel without a network applet.
if [[ -x $applet_bin ]]; then
    mkdir -p ~/.local/bin
    ensure_link "$applet_bin" "$applet_link"
    if [[ "$(cat "$applet_bin.pkgver" 2>/dev/null)" != "$(dpkg-query -W -f='${Version}' cosmic-applets)" ]]; then
        echo "NOTE: cosmic-applets was updated, but the network applet runs the patched build of an older version."
        echo "  ${LAPTOP_DIR}/build-cosmic-applet-network"
        echo "  pkill -fx cosmic-applet-network"
    fi
else
    echo "NOTE: the patched cosmic-applet-network is not built; the network applet leaks system-bus match rules."
    echo "  ${LAPTOP_DIR}/build-cosmic-applet-network, then re-run laptop/install.sh"
fi
