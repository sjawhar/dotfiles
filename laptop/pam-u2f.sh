#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/../installers/lib.sh"

if ! grep -rq "yubico/stable" /etc/apt/sources.list.d/ 2>/dev/null; then
    echo "Adding Yubico stable PPA..."
    sudo add-apt-repository -y ppa:yubico/stable >/dev/null
fi

if ! dpkg -s libpam-u2f pamu2fcfg yubikey-manager pcscd &>/dev/null; then
    sudo apt-get install -y -qq libpam-u2f pamu2fcfg yubikey-manager pcscd >/dev/null
    sudo systemctl enable --now pcscd.socket
fi

sudo mkdir -p /etc/Yubico

PAM_U2F_LINE='auth sufficient pam_u2f.so authfile=/etc/Yubico/u2f_keys cue'
if ! grep -qxF "$PAM_U2F_LINE" /etc/pam.d/u2f 2>/dev/null; then
    echo "$PAM_U2F_LINE" | sudo tee /etc/pam.d/u2f >/dev/null
fi

U2F_INCLUDE='@include u2f'
if [ ! -s /etc/Yubico/u2f_keys ]; then
    echo "NOTE: /etc/Yubico/u2f_keys is empty — skipping PAM wiring."
    echo "  Enroll a key (see comments above), then re-run this installer."
else
    for stack in sudo cosmic-greeter; do
        [ -f "/etc/pam.d/$stack" ] || continue
        if ! grep -qxF "$U2F_INCLUDE" "/etc/pam.d/$stack"; then
            echo "Wiring pam_u2f into /etc/pam.d/$stack..."
            sudo sed -i "/^@include common-auth/i ${U2F_INCLUDE}" "/etc/pam.d/$stack"
        fi
    done
fi
