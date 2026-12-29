#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

if ! command -v tmux &>/dev/null; then
    sudo apt-get install -y -qq tmux >/dev/null
fi

ensure_link "${DOTFILES_DIR}/.tmux.conf" ~/.tmux.conf

if command -v tmux &>/dev/null; then
    ensure_clone https://github.com/tmux-plugins/tpm "${HOME}/.tmux/plugins/tpm"
    ensure_clone https://github.com/tmux-plugins/tmux-sensible "${HOME}/.tmux/plugins/tmux-sensible"
    ensure_clone https://github.com/tmux-plugins/tmux-resurrect "${HOME}/.tmux/plugins/tmux-resurrect"
    ensure_clone https://github.com/tmux-plugins/tmux-continuum "${HOME}/.tmux/plugins/tmux-continuum"
fi

ensure_command inotifywait "sudo apt-get install -y -qq inotify-tools >/dev/null"
