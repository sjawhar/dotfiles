#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

usage="usage: installers/agent-identity.sh [SERVICE_ACCOUNT_EMAIL]"
DOTFILES_DIR="${DOTFILES_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
export DOTFILES_DIR
# shellcheck source=scripts/overlay-env.sh
. "$DOTFILES_DIR/scripts/overlay-env.sh"
RELAY="${AGENT_IDENTITY_RELAY:-127.0.0.1:8170}"
UPSTREAM="${AGENTBOX_GCE_METADATA_UPSTREAM:-169.254.169.254:80}"
ACCOUNT_FILE="$HOME/.config/agent-identity/account"
APPLIED_FILE="$HOME/.config/agent-identity/applied"
ENV_FILE="$HOME/.config/environment.d/50-gce-metadata.conf"
VARS=(GCE_METADATA_HOST GCE_METADATA_ROOT GCE_METADATA_IP)

case "${1:-}" in
    -h | --help) echo "$usage"; exit 0 ;;
esac
(( $# <= 1 )) || { echo "$usage" >&2; exit 2; }
account="${1:-}"
if [[ -n "$account" && ! "$account" =~ ^[^@[:space:]]+@[^@[:space:]]+\.gserviceaccount\.com$ ]]; then
    echo "agent-identity: '$account' is not a service account email; $usage" >&2
    exit 2
fi

if ! GCE_METADATA_HOST="$UPSTREAM" "$DOTFILES_DIR/scripts/on-google-vm"; then
    echo "agent-identity: not a Google VM; nothing changed."
    exit 0
fi

if [[ -n "$account" || -s "$ACCOUNT_FILE" ]] &&
    { [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; }; then
    echo "agent-identity: this is an agent box; the host's units and shells are not here. Run it from a host shell." >&2
    exit 1
fi

# installers/gcloud-box.sh and installers/gcloud-boxid.sh, which make gcloud's configuration box and
# the box identity's own gcloud config follow the account the relay serves, are the work's: they live
# in the private overlay. A run that would switch the clients finds both first, so a machine without
# them fails before anything changes: a switch whose gcloud configurations still name the old account
# is worse than no switch.
box_installer="" boxid_installer=""
if [[ -n "$account" || -s "$ACCOUNT_FILE" ]]; then
    if ! box_installer="$(dotfiles_overlay_file installers/gcloud-box.sh)" \
        || ! boxid_installer="$(dotfiles_overlay_file installers/gcloud-boxid.sh)"; then
        dotfiles_overlay_missing "agent-identity: nothing changed. installers/gcloud-box.sh and installers/gcloud-boxid.sh, which make gcloud follow the switch,"
        exit 1
    fi
fi

old="$(tr -d '[:space:]' 2>/dev/null <"$ACCOUNT_FILE" || true)"
changed=no
if [[ -n "$account" && "$account" != "$old" ]]; then
    mkdir -p "$(dirname "$ACCOUNT_FILE")"
    backup="$(mktemp "${ACCOUNT_FILE}.previous.XXXXXX")"
    had_account=no
    gcloud_touched=no
    if [[ -e "$ACCOUNT_FILE" ]]; then
        cp -p "$ACCOUNT_FILE" "$backup"
        had_account=yes
    fi
    rollback_switch() {
        if [[ "$had_account" == yes ]]; then
            mv -f "$backup" "$ACCOUNT_FILE"
        else
            rm -f "$ACCOUNT_FILE" "$backup"
        fi
        echo "agent-identity: the run failed, so $ACCOUNT_FILE is restored (${old:-none})" >&2
        if [[ "$gcloud_touched" == yes ]]; then
            bash "$box_installer" >&2 || true
            bash "$boxid_installer" >&2 || true
        fi
    }
    trap rollback_switch EXIT
    printf '%s\n' "$account" >"$ACCOUNT_FILE.tmp.$$"
    mv -f "$ACCOUNT_FILE.tmp.$$" "$ACCOUNT_FILE"
    echo "agent-identity: $ACCOUNT_FILE: ${old:-none} -> $account"
    changed=yes
fi
if [[ ! -s "$ACCOUNT_FILE" ]]; then
    echo "agent-identity: no $ACCOUNT_FILE, so every client here acts as the VM's own account; nothing changed."
    exit 0
fi
account="$(tr -d '[:space:]' <"$ACCOUNT_FILE")"
applied="$(cat "$APPLIED_FILE" 2>/dev/null || true)"


was_active=no
systemctl --user is-active --quiet agent-identity-relay.service && was_active=yes
unit="$HOME/.config/systemd/user/agent-identity-relay.service"
if [[ -e "$unit" || -L "$unit" ]] && [[ "$was_active" == no ]] \
    && ! systemctl --user is-enabled --quiet agent-identity-relay.service; then
    echo "agent-identity: agent-identity-relay is disabled and inactive, so someone stopped it; keeping it stopped." \
        "No host client reads $account without it: systemctl --user enable --now agent-identity-relay.service, then run this again." >&2
    exit 1
fi
arm_user_service devbox agent-identity-relay || exit 1
if [[ "$account" != "$applied" && "$was_active" == yes ]]; then
    systemctl --user restart agent-identity-relay.service
    echo "agent-identity: restarted agent-identity-relay"
fi
served=""
for _ in $(seq 1 20); do
    served="$(curl -fsS -m 2 --noproxy '*' -H 'Metadata-Flavor: Google' \
        "http://$RELAY/computeMetadata/v1/instance/service-accounts/default/email" 2>/dev/null)" \
        && [[ "$served" == "$account" ]] && break
    sleep 0.5
done
[[ "$served" == "$account" ]] || {
    echo "agent-identity: the relay at $RELAY serves '${served:-nothing}', not $account (journalctl --user -u agent-identity-relay)" >&2
    exit 1
}
minted="$(curl -sS -m 30 --noproxy '*' -H 'Metadata-Flavor: Google' -w '\n%{http_code}' \
    "http://$RELAY/computeMetadata/v1/instance/service-accounts/default/token" 2>&1 || true)"
if [[ "${minted##*$'\n'}" != 200 ]]; then
    echo "agent-identity: the relay at $RELAY mints no token of $account, so no client is switched: $(sed '$d' <<<"$minted" | tail -1 | cut -c1-400)" >&2
    exit 1
fi
unset minted

if [[ "$account" != "$applied" ]]; then
    if systemctl --user is-active --quiet agentbox-imds; then
        systemctl --user restart agentbox-imds
        echo "agent-identity: restarted agentbox-imds, the agent boxes' relay, so it serves $account"
    fi
    for cache in "${XDG_RUNTIME_DIR:-/tmp}/gcloud-token/access-token" "$HOME/.kube/gke_gcloud_auth_plugin_cache"; do
        if [[ -e "$cache" ]]; then
            rm -f "$cache"
            echo "agent-identity: removed $cache, a token of the old account"
        fi
    done
fi

want="$(printf '%s\n' "${VARS[@]/%/=$RELAY}")"
if [[ "$(cat "$ENV_FILE" 2>/dev/null)" != "$want" ]]; then
    mkdir -p "$(dirname "$ENV_FILE")"
    printf '%s\n' "$want" >"$ENV_FILE.tmp.$$"
    mv -f "$ENV_FILE.tmp.$$" "$ENV_FILE"
    echo "agent-identity: $ENV_FILE -> the relay $RELAY"
fi
manager="$(systemctl --user show-environment 2>/dev/null || true)"
for line in "${VARS[@]/%/=$RELAY}"; do
    if ! grep -qxF "$line" <<<"$manager"; then
        systemctl --user set-environment "${VARS[@]/%/=$RELAY}"
        echo "agent-identity: user manager environment ${VARS[*]} -> $RELAY"
        break
    fi
done

export TMUX_TMPDIR="${TMUX_TMPDIR:-$HOME/.tmux/sockets}"
if command -v tmux >/dev/null && tmux has-session 2>/dev/null; then
    for name in "${VARS[@]}"; do
        if [[ "$(tmux show-environment -g "$name" 2>/dev/null)" != "$name=$RELAY" ]]; then
            tmux set-environment -g "$name" "$RELAY"
            echo "agent-identity: tmux global environment $name -> $RELAY"
        fi
    done
else
    echo "agent-identity: no tmux server runs; a new one's panes read .bashrc"
fi

export GCE_METADATA_HOST="$RELAY" GCE_METADATA_ROOT="$RELAY" GCE_METADATA_IP="$RELAY"
gcloud_touched=yes
bash "$box_installer"
bash "$boxid_installer"

if [[ "$account" != "$applied" ]]; then
    printf '%s\n' "$account" >"$APPLIED_FILE.tmp.$$"
    mv -fT "$APPLIED_FILE.tmp.$$" "$APPLIED_FILE"
fi
if [[ "$changed" == yes ]]; then
    trap - EXIT
    rm -f "$backup"
fi

echo "agent-identity: clients on this host act as $account through the relay $RELAY; restart each running shell, unit and session to pick it up"
