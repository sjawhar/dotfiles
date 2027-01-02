#!/bin/bash
set -euo pipefail

[[ -n "${AGENTBOX_ENVOY_FORWARDER:-}" ]] || { echo "agentbox: AGENTBOX_ENVOY_FORWARDER is not set" >&2; exit 1; }
[[ -n "${AGENTBOX_USER:-}" ]] || { echo "agentbox: AGENTBOX_USER is not set" >&2; exit 1; }

if [ "$(getent passwd "$AGENTBOX_USER" | cut -d: -f6)" != "$HOME" ]; then
    usermod -d "$HOME" "$AGENTBOX_USER"
fi

ownership_paths="$(mktemp /tmp/agentbox-ownership.XXXXXX)"
if ! findmnt --json --list --output TARGET | /usr/bin/python3 -c '
import json, os, sys
try:
    targets = [row["target"] for row in json.load(sys.stdin)["filesystems"]]
    if not targets or any(not isinstance(target, str) or "\0" in target for target in targets):
        raise ValueError()
    for target in targets:
        sys.stdout.buffer.write(os.fsencode(target) + b"\0")
except (KeyError, TypeError, ValueError, UnicodeError):
    sys.exit("agentbox: invalid mount target JSON")
' >"$ownership_paths"; then
    rm -f "$ownership_paths"
    echo "agentbox: cannot enumerate host mounts; no ownership changes made" >&2
    exit 1
fi
home_find=("$HOME" -xdev)
while IFS= read -r -d '' mounted; do
    [[ "$mounted" == "$HOME/"* ]] || continue
    home_find+=(-samefile "$mounted" -prune -o)
done <"$ownership_paths"
if ! find "${home_find[@]}" -type d -print0 >"$ownership_paths"; then
    rm -f "$ownership_paths"
    echo "agentbox: cannot enumerate private home directories; no ownership changes made" >&2
    exit 1
fi
while IFS= read -r -d '' dir; do
    chown "$AGENTBOX_USER:$AGENTBOX_USER" "$dir"
done <"$ownership_paths"
rm -f "$ownership_paths"

# Every --dir the launcher named must really be the HOST's directory in here.
if [[ -n "${AGENTBOX_DIRS:-}" ]]; then
    unbound_fatal=() unbound_warn=() dir_index=0
    while IFS= read -r box_dir; do
        [[ -n "$box_dir" ]] || continue
        dir_index=$((dir_index + 1))
        on="$(findmnt -T "$box_dir" -n -o TARGET 2>/dev/null)" || on=""
        [[ -n "$on" && "$on" == "/" ]] || continue
        if (( dir_index == 1 )) || [[ -z "${AGENTBOX_DROP_GONE_DIRS:-}" ]]; then
            unbound_fatal+=("$box_dir")
        else
            unbound_warn+=("$box_dir")
        fi
    done < <(printf '%s\n' "${AGENTBOX_DIRS//:/$'\n'}")
    for box_dir in ${unbound_warn[@]+"${unbound_warn[@]}"}; do
        echo "agentbox: --dir '$box_dir' is NOT bound into this box: it is this box's own empty" \
             "disk at that path, and anything written there dies with the box. This resume goes" \
             "on without it." >&2
    done
    if (( ${#unbound_fatal[@]} )); then
        {
            echo "agentbox: these --dir paths are NOT bound into this box. Each one exists here," \
                 "is writable and is EMPTY, because it is the box's own disk and not the host's" \
                 "directory, so a session working in one loses everything it writes:"
            printf '  %s\n' "${unbound_fatal[@]}"
            echo "Nothing was started. Check each on the host with: findmnt -T <path>"
        } >&2
        exit 1
    fi
fi

mkdir -p /var/log
dockerd --host=unix:///var/run/docker.sock >/var/log/dockerd.log 2>&1 &
for _ in $(seq 1 60); do
    docker --host=unix:///var/run/docker.sock info >/dev/null 2>&1 && break
    sleep 0.5
done
if ! docker --host=unix:///var/run/docker.sock info >/dev/null 2>&1; then
    echo "agentbox: inner dockerd did not start within 30s" >&2
    tail -30 /var/log/dockerd.log >&2
    exit 1
fi
chmod 666 /var/run/docker.sock

envoy_port="${AGENTBOX_ENVOY_FORWARDER##*:}"
# shellcheck disable=SC2016
setsid setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups --reset-env \
    bash -c 'while :; do socat "TCP4-LISTEN:$1,bind=127.0.0.1,fork,reuseaddr" "TCP4:$2"; sleep 1; done' \
    envoy-relay "$envoy_port" "$AGENTBOX_ENVOY_FORWARDER" </dev/null >>/var/log/envoy-relay.log 2>&1 &
envoy_relay_up() { [[ "$(ss -Hltn "sport = :$envoy_port")" == *"127.0.0.1:$envoy_port"* ]]; }
for _ in $(seq 1 20); do
    envoy_relay_up && break
    sleep 0.25
done
envoy_relay_up || echo "agentbox: no Envoy relay on 127.0.0.1:$envoy_port (/var/log/envoy-relay.log); this box's sessions cannot reach Envoy" >&2

forward_gateway="${AGENTBOX_ENVOY_FORWARDER%:*}"
forward_channels="${AGENTBOX_FORWARD_CHANNELS:-}"
for channel in ${forward_channels//,/ }; do
    channel_port="${channel##*:}"
    # shellcheck disable=SC2016
    setsid setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups --reset-env \
        bash -c 'while :; do socat "TCP4-LISTEN:$2,bind=$1,fork,reuseaddr" "TCP4:$3:$2"; sleep 1; done' \
        forward-relay "${channel%:*}" "$channel_port" "$forward_gateway" \
        </dev/null >>/var/log/forward-relay.log 2>&1 &
done

# Private agent-c images: keep any host route copied into the box. Only a
# shellcheck disable=SC2016
if ! setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups --reset-env \
        env -C / HOME="$HOME" PATH="$PATH" MISE_DATA_DIR="${MISE_DATA_DIR:-}" MISE_GLOBAL_CONFIG_FILE="${MISE_GLOBAL_CONFIG_FILE:-}" \
        sh -c 'c="$HOME/.docker/config.json"; jq -e '\''.auths["ghcr.io"] != null or .credHelpers["ghcr.io"] != null or ((.credsStore // "") != "")'\'' "$c" >/dev/null 2>&1 && exit 0; secrets GHCR_PULL_TOKEN -- sh -c "printf %s \"\$GHCR_PULL_TOKEN\" | docker login ghcr.io -u trajectory-labs-pbc --password-stdin" >/dev/null 2>&1'; then
    echo "agentbox: ghcr.io login failed; private image pulls will fail until it is fixed" >&2
fi

# shellcheck disable=SC2016
if ! setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups --reset-env \
        env -C / HOME="$HOME" PATH="$PATH" MISE_DATA_DIR="${MISE_DATA_DIR:-}" MISE_GLOBAL_CONFIG_FILE="${MISE_GLOBAL_CONFIG_FILE:-}" \
        HELPERS='{"dhi.io": "secretsd", "https://index.docker.io/v1/": "secretsd"}' \
        sh -c 'c="$HOME/.docker/config.json"; mkdir -p "$HOME/.docker" && { [ -s "$c" ] || echo "{}" > "$c"; } && jq --argjson h "$HELPERS" ". as \$c | .credHelpers = ((if (.credsStore // \"\") != \"\" then {} else \$h | with_entries(select(.key as \$k | ((\$c.auths // {}) | has(\$k) | not))) end) + (.credHelpers // {}))" "$c" > "$c.tmp" && mv "$c.tmp" "$c"'; then
    echo "agentbox: docker credHelpers not written; Docker Hub pulls stay anonymous" >&2
fi

# shellcheck disable=SC2016
cred_helpers_merge='
c="$HOME/.docker/config.json"
ok=""
for v in $(printf %s "$CRED_HELPERS" | jq -r "[.[]] | unique | .[]"); do
    if command -v "docker-credential-$v" >/dev/null 2>&1; then
        ok="$ok $v"
    else
        echo "agentbox: docker-credential-$v is not on PATH; the registries the host routes to it stay unauthenticated" >&2
    fi
done
mkdir -p "$HOME/.docker" && { [ -s "$c" ] || echo "{}" > "$c"; } &&
    jq --argjson h "$CRED_HELPERS" --arg ok "$ok" ". as \$c | .credHelpers = ((if (.credsStore // \"\") != \"\" then {} else \$h | with_entries(select(.value as \$v | \$ok | split(\" \") | any(. == \$v))) | with_entries(select(.key as \$k | ((\$c.auths // {}) | has(\$k) | not))) end) + (.credHelpers // {}))" "$c" > "$c.tmp" &&
    mv "$c.tmp" "$c"
'
if [ -n "${AGENTBOX_CRED_HELPERS:-}" ] && [ "$AGENTBOX_CRED_HELPERS" != "{}" ]; then
    if ! setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups --reset-env \
            env -C / HOME="$HOME" PATH="$PATH" MISE_DATA_DIR="${MISE_DATA_DIR:-}" MISE_GLOBAL_CONFIG_FILE="${MISE_GLOBAL_CONFIG_FILE:-}" \
            CRED_HELPERS="$AGENTBOX_CRED_HELPERS" \
            sh -c "$cred_helpers_merge"; then
        echo "agentbox: registry credHelpers not written; ECR and Artifact Registry pulls will fail unauthenticated" >&2
    fi
fi


# A mounted host SSH directory is shared state. Generate defaults only in the box.
ssh_shared=0
mountpoint -q "$HOME/.ssh" && ssh_shared=1
AGENTBOX_SSH_SHARED="$ssh_shared" /usr/local/bin/box-ssh-config "$HOME" "$AGENTBOX_USER" || \
    echo "agentbox: no ssh config written; \`ssh <host>\` from this box to another machine may be refused" >&2

# mise trusts this box's own directory (AGENTBOX_WORKSPACE), which holds the clones `agentbox new
if [[ -z "${AGENTBOX_WORKSPACE:-}" ]]; then
    echo "agentbox: AGENTBOX_WORKSPACE is not set, so mise trusts no clone in this box" >&2
elif ! mise_trust="$(setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups --reset-env \
        env -C / HOME="$HOME" PATH="$PATH" MISE_DATA_DIR="${MISE_DATA_DIR:-}" MISE_GLOBAL_CONFIG_FILE="${MISE_GLOBAL_CONFIG_FILE:-}" \
        mise settings add trusted_config_paths "$AGENTBOX_WORKSPACE" 2>&1)"; then
    echo "agentbox: mise does not trust $AGENTBOX_WORKSPACE, so a mise config in this box's clones reads 'not trusted' and an omp started there exits: $mise_trust" >&2
fi

# The session's HOME starts empty, and omp's bash tool reads its functions from ~/.bashrc alone:
[[ -e "$HOME/.bashrc" ]] || install -m 0644 -o "$AGENTBOX_USER" -g "$AGENTBOX_USER" /opt/agentbox/bashrc "$HOME/.bashrc"

# The session runs as the mounted directories' owner with the launcher's
exec setpriv --reuid="$AGENTBOX_USER" --regid="$AGENTBOX_USER" --init-groups "$@"
