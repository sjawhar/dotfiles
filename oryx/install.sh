#!/bin/bash
set -euo pipefail
# shellcheck source=oryx/../installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../installers/lib.sh"

if [[ $# -eq 0 ]]; then
    run_all=true
elif [[ $# -eq 1 && $1 == op ]]; then
    run_all=false
else
    echo "usage: bash oryx/install.sh [op]" >&2
    exit 2
fi

if [[ "$(hostname -s)" != oryx ]]; then
    echo "oryx/install.sh: this installer runs only on oryx" >&2
    exit 1
fi

install_op() {
    export MISE_DATA_DIR="${MISE_DATA_DIR:-$HOME/.mise}"
    [[ "$MISE_DATA_DIR" = /* ]] || MISE_DATA_DIR="$PWD/$MISE_DATA_DIR"

    mkdir -p "$HOME/.config/mise/conf.d"
    ensure_link "$HOME/.dotfiles/oryx/mise-op.toml" "$HOME/.config/mise/conf.d/op.toml"
    mkdir -p "$MISE_DATA_DIR"

    local lock="$MISE_DATA_DIR/.dotfiles-install.lock" rc=0
    (
        cd "$HOME" || exit 1
        unset MISE_GLOBAL_CONFIG_FILE
        export MISE_CONFIG_DIR="$HOME/.config/mise"
        # shellcheck disable=SC2016
        install='rc=0; mise install op || rc=$?; [ "$rc" != 75 ] || rc=1; exit "$rc"'
        if [ -n "${DOTFILES_INSTALL_LOCK_HELD:-}" ]; then
            bash -c "$install"
        else
            DOTFILES_INSTALL_LOCK_HELD=1 flock -w 600 -E 75 "$lock" bash -c "$install"
        fi
    ) || rc=$?

    if [ "$rc" = 75 ]; then
        echo "oryx/install.sh: another install held $lock for 600 s; op not installed" >&2
    fi
    [ "$rc" = 0 ] || return "$rc"
    echo "oryx/install.sh: op: linked ~/.config/mise/conf.d/op.toml and installed the pinned op"
}

install_op

if "$run_all"; then
    arm_user_timer devbox dotfiles-follow
fi
