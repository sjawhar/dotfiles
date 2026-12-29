# shellcheck shell=bash

machine_broker_route() {
    local env_local="${DOTFILES_AGENT_SECRETS_ENV_LOCAL:-$HOME/.config/agent-secrets/env.local}"
    local profile="${DOTFILES_AGENT_SECRETS_PROFILE:-/etc/profile.d/agent-secrets.sh}"
    local file=""
    if [[ -f "$env_local" ]]; then
        file="$env_local"
    elif [[ -f "$profile" ]]; then
        file="$profile"
    else
        return 0
    fi
    local names=(
        AGENT_SECRETS_URL
        AGENT_SECRETS_MACHINE_IDENTITY
        AGENT_SECRETS_MACHINE_AUDIENCE
        AGENT_SECRETS_MACHINE_TOKEN_FILE
        AGENT_SECRETS_POOL_AUDIENCE
        AGENT_SECRETS_POOL_ACCOUNT
        AGENT_SECRETS_DEVICE_LOGIN_FILE
        AGENT_SECRETS_SIGNIN_CLIENT_ID
        AGENT_SECRETS_SIGNIN_CLIENT_SECRET_FILE
        ACTIONS_ID_TOKEN_REQUEST_URL
        ACTIONS_ID_TOKEN_REQUEST_TOKEN
    )
    local values=() i
    # shellcheck disable=SC2016
    mapfile -d '' -t values < <(env -i HOME="$HOME" DOTFILES_DIR="${DOTFILES_DIR:-}" PATH="$PATH" \
        LC_ALL=C.UTF-8 bash -c '
        . "$1" >/dev/null 2>&1 || exit 0
        shift
        # Match JavaScript trim(); keep this set in sync with check_envoy_inbound in scripts/agentbox.
        printf -v whitespace "%b" " \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
        for name; do
            value=${!name-}
            value=${value#"${value%%[!"$whitespace"]*}"}
            value=${value%"${value##*[!"$whitespace"]}"}
            [[ "$value" != *[[:cntrl:]]* ]] || exit 0
            printf "%s\0" "$value"
        done' _ "$file" "${names[@]}" 2>/dev/null)
    (( ${#values[@]} == ${#names[@]} )) || return 0
    for i in "${!names[@]}"; do
        if [[ -n "${values[i]}" ]]; then
            printf '%s=%s\n' "${names[i]}" "${values[i]}"
        fi
    done
    return 0
}
