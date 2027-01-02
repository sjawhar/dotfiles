#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
export DOTFILES_DIR
# shellcheck source=scripts/overlay-env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../scripts/overlay-env.sh"

_mailbox_config="$(dotfiles_overlay_file mailbox.toml)" || {
    _mailbox_config="${DOTFILES_DIR}/mailbox.toml"
    dotfiles_overlay_missing "mailbox's work account"
}
mkdir -p ~/.config/mailbox
ensure_link "$_mailbox_config" ~/.config/mailbox/config.toml
chmod 600 "$_mailbox_config" || echo "mailbox installer: chmod 600 $_mailbox_config failed; mailbox reads it with the mode it has" >&2
unset _mailbox_config

for var in GWS_ACCOUNT MAILBOX_BROKER MAILBOX_SECRETS_REEXEC; do
    if grep -RIn --exclude-dir=.git "export ${var}=" "$DOTFILES_DIR" >/dev/null 2>&1; then
        echo "mailbox installer: stale export of ${var} found in dotfiles — remove it" >&2
        exit 1
    fi
done
