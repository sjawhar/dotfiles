#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SKIP_MISE=false
for arg in "$@"; do
    case $arg in
        --skip-mise) SKIP_MISE=true ;;
    esac
done

mkdir -p ~/.config/mise
ensure_link "${DOTFILES_DIR}/mise.toml" ~/.config/mise/config.toml

mkdir -p ~/.config/environment.d
ensure_link "${DOTFILES_DIR}/mise/mise.conf" ~/.config/environment.d/mise.conf
if command -v systemctl &>/dev/null && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    systemctl --user set-environment MISE_DATA_DIR="${HOME}/.mise" \
        || echo "WARNING: no reachable systemd --user manager; MISE_DATA_DIR applies at next login" >&2
fi

MISE_VERSION=v2026.10.11
ensure_command mise "curl -fsSL https://mise.run | MISE_VERSION=${MISE_VERSION} MISE_INSTALL_PATH=\"${DOTFILES_DIR}/bin/mise\" sh"

export MISE_DATA_DIR="${MISE_DATA_DIR:-$HOME/.mise}"
[[ "$MISE_DATA_DIR" = /* ]] || MISE_DATA_DIR="$PWD/$MISE_DATA_DIR"

if [ "$SKIP_MISE" = true ]; then
    echo "Skipping mise install (--skip-mise)"
else
    echo "Installing tools via mise..."
    mkdir -p "$MISE_DATA_DIR" 2>/dev/null || true
    # shellcheck disable=SC2016
    _mise_install='rc=0; mise install || rc=$?; [ "$rc" != 75 ] || rc=1; exit "$rc"'
    for _ in {1..3}; do
        _mise_rc=0
        if [ -n "${DOTFILES_INSTALL_LOCK_HELD:-}" ]; then
            bash -c "$_mise_install" || _mise_rc=$?
        elif ! command -v flock &>/dev/null; then
            DOTFILES_INSTALL_LOCK_HELD=1 bash -c "$_mise_install" || _mise_rc=$?
        else
            DOTFILES_INSTALL_LOCK_HELD=1 flock -w 600 -E 75 "$MISE_DATA_DIR/.dotfiles-install.lock" \
                bash -c "$_mise_install" || _mise_rc=$?
        fi
        [ "$_mise_rc" != 0 ] || break
        if [ "$_mise_rc" = 75 ]; then
            echo "Another install held $MISE_DATA_DIR/.dotfiles-install.lock for 600 s; mise install did not start." >&2
        else
            echo "Some tools failed to install (may be rate-limited). Run 'mise install' later."
        fi
        sleep 1
    done
fi

eval "$(mise activate bash)"
