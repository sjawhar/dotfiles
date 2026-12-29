#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
# shellcheck disable=SC1091
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

mkdir -p "$HOME/.agent-browser"
ensure_link "${DOTFILES_DIR}/agent-browser/config.json" "$HOME/.agent-browser/config.json"

agent-browser install

if [[ -z "${AGENTBOX_BOX:-}" ]] &&
    [[ "$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null)" == 1 ]]; then
    profile=/etc/apparmor.d/agent-browser-chrome
    wanted="$(cat <<'EOF'
# Written by ~/.dotfiles/installers/agent-browser.sh. Lets the Chrome for
# Testing build agent-browser downloads create its sandbox's user namespace.
abi <abi/4.0>,
include <tunables/global>

profile agent-browser-chrome @{HOME}/.agent-browser/browsers/chrome-*/chrome flags=(unconfined) {
  userns,

  include if exists <local/agent-browser-chrome>
}
EOF
)"
    if [[ "$(cat "$profile" 2>/dev/null)" != "$wanted" ]]; then
        echo "agent-browser: installing AppArmor profile $profile"
        printf '%s\n' "$wanted" | sudo tee "$profile" >/dev/null
        sudo apparmor_parser -r "$profile"
    fi
fi
