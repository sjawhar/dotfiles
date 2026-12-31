#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../installers/lib.sh"

echo "--- Driver quirks ---"

if lspci -n 2>/dev/null | grep -q '14c3:7925'; then
    echo "MediaTek MT7925 detected — applying driver quirks..."

    POWERSAVE_CONF="/etc/NetworkManager/conf.d/default-wifi-powersave-on.conf"
    if [ -f "$POWERSAVE_CONF" ] && grep -q 'wifi.powersave = 3' "$POWERSAVE_CONF" 2>/dev/null; then
        echo "  Disabling WiFi power save..."
        sudo sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' "$POWERSAVE_CONF"
        sudo systemctl restart NetworkManager
    fi

    if ! grep -q 'mt7925e.disable_aspm=1' /proc/cmdline 2>/dev/null; then
        if command -v kernelstub &>/dev/null; then
            echo "  Adding mt7925e.disable_aspm=1 kernel parameter (fixes Bluetooth)..."
            sudo kernelstub -a "mt7925e.disable_aspm=1"
            echo "  NOTE: Reboot required for Bluetooth fix to take effect."
        fi
    fi
fi

WEBCAM_RULES="/etc/udev/rules.d/99-webcam-format.rules"
if lsusb -d 04f2:b840 &>/dev/null; then
    if ! diff -q "${LAPTOP_DIR}/99-webcam-format.rules" "$WEBCAM_RULES" &>/dev/null; then
        echo "Installing webcam format udev rule..."
        sudo cp "${LAPTOP_DIR}/99-webcam-format.rules" "$WEBCAM_RULES"
        sudo udevadm control --reload-rules
    fi
fi
