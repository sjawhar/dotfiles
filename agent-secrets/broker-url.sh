# shellcheck shell=sh
# shellcheck source=SCRIPTDIR/../scripts/overlay-env.sh
. "${DOTFILES_DIR:-$HOME/.dotfiles}/scripts/overlay-env.sh"
if [ -z "${AGENT_SECRETS_URL:-}" ] || [ "$AGENT_SECRETS_URL" = "${DOTFILES_AGENT_SECRETS_URL:-}" ]; then
    AGENT_SECRETS_URL="$(dotfiles_overlay_value AGENT_SECRETS_URL)" || AGENT_SECRETS_URL=""
    # shellcheck source=/dev/null
    [ ! -f "$HOME/.config/agent-secrets/env.local" ] || . "$HOME/.config/agent-secrets/env.local"
    DOTFILES_AGENT_SECRETS_URL="${AGENT_SECRETS_URL:-}"
    export DOTFILES_AGENT_SECRETS_URL
fi
export AGENT_SECRETS_URL
if [ -z "$AGENT_SECRETS_URL" ]; then
    dotfiles_overlay_missing "AGENT_SECRETS_URL, the secrets broker's address, is set neither by the caller nor by ~/.config/agent-secrets/env.local, so agent-secrets cannot reach a broker. The address"
    return 1 2>/dev/null || exit 1
fi
