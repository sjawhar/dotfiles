#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

YDOTOOL_VERSION="1.0.4"
# --- voxtype binary from sjawhar fork release ---
# The fork's `sami` release adds to upstream dev the Deepgram engine (#506), the
# [vocabulary] config (#539), streaming_commit (#1122), ydotool Shift+Enter,
# streaming stop fixes, and full-length phonetic codes in vocabulary correction
# (#1237: "agents" no longer becomes "agent-c"). Upstream rc/1.4.0 already
# carries #506 and #1122.
VOXTYPE_REPO="sjawhar/voxtype"
VOXTYPE_BIN="${DOTFILES_DIR}/bin/voxtype"
VOXTYPE_INSTALLED_TAG="${DOTFILES_DIR}/bin/.voxtype-tag"

# Get latest sami release tag
VOXTYPE_TAG=$(gh release list --repo "$VOXTYPE_REPO" --limit 1 --json tagName -q '.[0].tagName' 2>/dev/null || true)
if [ -z "$VOXTYPE_TAG" ]; then
    echo "WARNING: Could not fetch latest voxtype release tag from $VOXTYPE_REPO"
    echo "  Keeping existing binary (if any)."
elif [ ! -x "$VOXTYPE_BIN" ] || [ ! -f "$VOXTYPE_INSTALLED_TAG" ] || [ "$(cat "$VOXTYPE_INSTALLED_TAG")" != "$VOXTYPE_TAG" ]; then
    echo "Installing voxtype ${VOXTYPE_TAG} from ${VOXTYPE_REPO}..."
    VOXTYPE_URL="https://github.com/${VOXTYPE_REPO}/releases/download/${VOXTYPE_TAG}/voxtype-${VOXTYPE_TAG}-linux-x86_64.tar.gz"
    curl -fSL "$VOXTYPE_URL" | tar xz -C "${DOTFILES_DIR}/bin/" voxtype
    chmod +x "$VOXTYPE_BIN"
    echo "$VOXTYPE_TAG" > "$VOXTYPE_INSTALLED_TAG"
fi

# --- ydotool v1.x (from GitHub release) ---
# The apt package is v0.1.8 which lacks proper key command support.
YDOTOOL_BIN="${DOTFILES_DIR}/bin/ydotool"
YDOTOOLD_BIN="${DOTFILES_DIR}/bin/ydotoold"
if [ ! -x "$YDOTOOL_BIN" ] || [ ! -x "$YDOTOOLD_BIN" ]; then
    echo "Installing ydotool ${YDOTOOL_VERSION}..."
    ydotool_base="https://github.com/ReimuNotMoe/ydotool/releases/download/v${YDOTOOL_VERSION}"
    curl -fSL -o "$YDOTOOL_BIN" "${ydotool_base}/ydotool-release-ubuntu-latest"
    curl -fSL -o "$YDOTOOLD_BIN" "${ydotool_base}/ydotoold-release-ubuntu-latest"
    chmod +x "$YDOTOOL_BIN" "$YDOTOOLD_BIN"
fi
# --- apt dependencies ---
if ! dpkg -s gir1.2-ayatanaappindicator3-0.1 wl-clipboard &>/dev/null; then
    sudo apt-get install -y -qq gir1.2-ayatanaappindicator3-0.1 wl-clipboard >/dev/null
fi
# --- udev rule for /dev/uinput access (ydotool) ---
UDEV_RULE='KERNEL=="uinput", GROUP="input", MODE="0660"'
UDEV_FILE="/etc/udev/rules.d/99-uinput.rules"
if ! grep -qxF "$UDEV_RULE" "$UDEV_FILE" 2>/dev/null; then
    echo "$UDEV_RULE" | sudo tee "$UDEV_FILE" >/dev/null
    sudo udevadm control --reload-rules
    sudo udevadm trigger /dev/uinput 2>/dev/null || true
fi
# --- input group ---
if ! id -nG "$USER" | grep -qw input; then
    sudo usermod -aG input "$USER"
    echo "NOTE: Added $USER to input group. Reboot required for systemd to pick it up."
fi
# --- Symlinks ---
mkdir -p ~/.config/voxtype
mkdir -p ~/.config/autostart
mkdir -p ~/.config/systemd/user
mkdir -p ~/.local/share/pop-launcher/plugins
ensure_link "${DOTFILES_DIR}/voxtype/config.toml"               ~/.config/voxtype/config.toml
ensure_link "${DOTFILES_DIR}/voxtype/voxtype-tray.desktop"     ~/.config/autostart/voxtype-tray.desktop
# A daemon someone disabled or masked stays off (installers/AGENTS.md). Each is checked before
# its link: linking over a mask undoes it, and a unit just linked on a new machine reads disabled.
daemons=()
for unit in voxtype ydotoold; do
    user_unit_stopped_on_purpose "$unit.service" && continue
    ensure_link "${DOTFILES_DIR}/voxtype/$unit.service" ~/.config/systemd/user/"$unit.service"
    daemons+=("$unit")
done
ensure_link "${DOTFILES_DIR}/voxtype/launcher-plugin"         ~/.local/share/pop-launcher/plugins/voxtype-history
MODEL_FILE="${XDG_DATA_HOME:-$HOME/.local/share}/voxtype/models/ggml-large-v3-turbo.bin"
if [ ! -f "$MODEL_FILE" ]; then
    echo "Downloading whisper large-v3-turbo model (~1.6 GB)..."
    voxtype setup --download --model large-v3-turbo --quiet
fi
# --- ffmpeg for meeting import (voxtype/mise-ffmpeg.toml) ---
# mise reads conf.d beside the global config, so this pin reaches only machines that run this
# installer. From $HOME and with no MISE_GLOBAL_CONFIG_FILE, as oryx/install.sh installs op, so
# mise reads the conf.d file rather than a checkout's mise.toml; under the shared install lock.
mkdir -p ~/.config/mise/conf.d
ensure_link "$HOME/.dotfiles/voxtype/mise-ffmpeg.toml" ~/.config/mise/conf.d/ffmpeg.toml
ffmpeg_rc=0
(
    cd "$HOME" || exit 1
    unset MISE_GLOBAL_CONFIG_FILE
    export MISE_DATA_DIR="${MISE_DATA_DIR:-$HOME/.mise}" MISE_CONFIG_DIR="$HOME/.config/mise"
    mkdir -p "$MISE_DATA_DIR"
    # shellcheck disable=SC2016  # the inner bash expands $? and $rc; this shell must not
    install='rc=0; mise install ffmpeg || rc=$?; [ "$rc" != 75 ] || rc=1; exit "$rc"'
    if [ -n "${DOTFILES_INSTALL_LOCK_HELD:-}" ]; then
        bash -c "$install"
    else
        DOTFILES_INSTALL_LOCK_HELD=1 flock -w 600 -E 75 "$MISE_DATA_DIR/.dotfiles-install.lock" bash -c "$install"
    fi
) || ffmpeg_rc=$?
if [ "$ffmpeg_rc" != 0 ]; then
    echo "voxtype: ffmpeg not installed (exit $ffmpeg_rc; 75 means another install held the lock for 600 s); meeting import cannot run ffmpeg" >&2
fi
# --- Services ---
systemctl --user daemon-reload
for unit in "${daemons[@]}"; do
    systemctl --user enable --now "$unit" 2>/dev/null || true
done
# The daemon reads vocabulary.json only when it starts. This path unit restarts it after the
# file changes, once it is idle (voxtype/voxtype-restart-when-idle).
if ! user_unit_stopped_on_purpose voxtype-vocabulary-reload.path "$HOME/.dotfiles/voxtype"; then
    for suffix in path service; do
        ensure_link "$HOME/.dotfiles/voxtype/voxtype-vocabulary-reload.$suffix" \
            ~/.config/systemd/user/voxtype-vocabulary-reload.$suffix
    done
    systemctl --user daemon-reload
    systemctl --user enable --now voxtype-vocabulary-reload.path 2>/dev/null \
        || echo "NOTE: could not enable voxtype-vocabulary-reload.path (no user systemd session here?)"
fi
# Recordings older than 30 days go from WAV to Opus, about a tenth of the size
# (voxtype/voxtype-recordings-compress).
arm_user_timer voxtype voxtype-recordings-compress \
    || echo "NOTE: could not arm voxtype-recordings-compress.timer"
if [ ! -f ~/.config/sops/age/keys.txt ]; then
    echo "WARNING: ~/.config/sops/age/keys.txt not found."
    echo "  The voxtype daemon needs this to decrypt the Groq API key."
    echo "  Write your age private key to this file."
fi
echo "NOTE: COSMIC keyboard shortcuts are installed via laptop/install.sh"
