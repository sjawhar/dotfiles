#!/bin/bash
set -euo pipefail

mkdir -p ~/.config/cosmic
for component in CosmicTheme.Mode CosmicAppletTime CosmicNotifications CosmicIdle CosmicAudio; do
    ensure_link "${LAPTOP_DIR}/cosmic/com.system76.${component}" ~/.config/cosmic/"com.system76.${component}"
done
mkdir -p ~/.config/cosmic/com.system76.CosmicComp/v1
ensure_link "${LAPTOP_DIR}/cosmic/com.system76.CosmicComp/v1/xkb_config" \
    ~/.config/cosmic/com.system76.CosmicComp/v1/xkb_config
