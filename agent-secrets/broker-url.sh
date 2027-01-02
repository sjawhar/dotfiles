# shellcheck shell=sh
if [ -z "${AGENT_SECRETS_URL:-}" ] || [ "$AGENT_SECRETS_URL" = "${DOTFILES_AGENT_SECRETS_URL:-}" ]; then
    # shellcheck source=SCRIPTDIR/broker.env
    . "${DOTFILES_DIR:-$HOME/.dotfiles}/agent-secrets/broker.env"
    # shellcheck source=/dev/null
    [ ! -f "$HOME/.config/agent-secrets/env.local" ] || . "$HOME/.config/agent-secrets/env.local"
    DOTFILES_AGENT_SECRETS_URL="${AGENT_SECRETS_URL:-}"
    export DOTFILES_AGENT_SECRETS_URL
fi
export AGENT_SECRETS_URL
