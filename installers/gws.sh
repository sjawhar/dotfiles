#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

mkdir -p ~/.config/gws
ensure_link "${DOTFILES_DIR}/gws/accounts.json" ~/.config/gws/accounts.json
