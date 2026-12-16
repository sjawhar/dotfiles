# shellcheck shell=bash
# Sourced, never run: `machine_broker_route` prints this machine's secrets-broker route
# (AGENTC-393) as `NAME=VALUE` lines, one a line, for a caller that must hand it to a session, a
# box or a command whose own environment has none. The rule for WHERE the route is read is
# written here and nowhere else; agent-secrets/broker-url.sh holds the rule for the broker's URL,
# and a caller that wants the URL sources that file.
#
# The route is the broker's address and the identity this machine can prove, with the variables
# that identity kind needs, and the sign-in client. A client with the address but no identity
# trades nothing and says nothing about it (`brokerRouteConfigured`,
# packages/envoy-client/src/broker-credential.ts in sjawhar/legion), so a request it makes
# carries no token at all.
#
# Two files can hold it:
#   - ~/.config/agent-secrets/env.local, this machine's own uncommitted file, when it exists;
#   - else /etc/profile.d/agent-secrets.sh, which machine provisioning writes. Only a LOGIN shell
#     reads that directory, so a tmux server started before the file, a systemd user unit, and
#     every shell under them have none of the route, while a login shell beside them has all of
#     it. That split is why a launcher reads the file itself rather than trusting what it
#     inherited.
# A file the caller cannot read, or that fails while it runs, gives no route.
#
# The file is read in a clean child shell: no value of this process reaches it (a route is read
# from the file, never from what the caller happened to inherit), and nothing it sets reaches
# this process. Each value is trimmed as JavaScript's `trim()` does, since the client that reads
# it is TypeScript; one value holding a control character drops the whole route, because neither
# an environment variable nor an HTTP header can carry one. An unset or empty value is left out.
#
# DOTFILES_AGENT_SECRETS_ENV_LOCAL and DOTFILES_AGENT_SECRETS_PROFILE name the two files for the
# tests alone. They carry the DOTFILES_ prefix, as DOTFILES_AGENT_SECRETS_URL does: the
# agent-secrets exec form drops every AGENT_SECRETS_ variable from its child's environment except
# the session's own.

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
    # The broker, the identity, and every variable an identity kind of its own needs
    # (AGENT_SECRETS_MACHINE_IDENTITY takes kubernetes, metadata, pool, github-actions or
    # device-login), with the sign-in client the person's login uses.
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
    # Expand the names in the clean shell, not in this one.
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
    # Short of one value a name: the file could not be sourced, or a value holds a control
    # character and the child stopped there. Either way this machine has no route to give.
    (( ${#values[@]} == ${#names[@]} )) || return 0
    for i in "${!names[@]}"; do
        if [[ -n "${values[i]}" ]]; then
            printf '%s=%s\n' "${names[i]}" "${values[i]}"
        fi
    done
    return 0
}
