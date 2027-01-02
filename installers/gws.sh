#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
export DOTFILES_DIR
# shellcheck source=scripts/overlay-env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../scripts/overlay-env.sh"

_gws_accounts="$(dotfiles_overlay_file gws/accounts.json)" || {
    _gws_accounts="${DOTFILES_DIR}/gws/accounts.json"
    dotfiles_overlay_missing "gws's work account"
}
mkdir -p ~/.config/gws
ensure_link "$_gws_accounts" ~/.config/gws/accounts.json
unset _gws_accounts
