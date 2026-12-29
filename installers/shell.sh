#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

DOTFILES_SOURCE_LINE='[ ! -f "${HOME}/.dotfiles/.bashrc" ] || . "${HOME}/.dotfiles/.bashrc"'
if [ ! -f ~/.bashrc ]; then
    printf '%s\n\n' "$DOTFILES_SOURCE_LINE" > ~/.bashrc
elif [ "$(sed -n '1p' ~/.bashrc)" != "$DOTFILES_SOURCE_LINE" ]; then
    { grep -vF '.dotfiles/.bashrc' ~/.bashrc || true; } > ~/.bashrc.tmp
    { printf '%s\n\n' "$DOTFILES_SOURCE_LINE"; cat ~/.bashrc.tmp; } > ~/.bashrc.tmp2
    mv ~/.bashrc.tmp2 ~/.bashrc
    rm -f ~/.bashrc.tmp
fi
. "${DOTFILES_DIR}/.bashrc"

ensure_link "${DOTFILES_DIR}/.gitconfig" ~/.gitconfig



if ! infocmp xterm-ghostty >/dev/null 2>&1 && command -v tic >/dev/null; then
    tic -x "${DOTFILES_DIR}/ghostty/xterm-ghostty.terminfo"
fi
