#!/bin/bash
set -euo pipefail

if ! "$(dirname "${BASH_SOURCE[0]}")/../scripts/on-google-vm"; then
    echo "gh-app-host: not a Google VM: host git keeps the user's own GitHub login; nothing changed."
    exit 0
fi

PROFILE=agent
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/git/config"
HTTPS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/github-https.gitconfig"
mkdir -p "$(dirname "$CONFIG")"

if [[ "$(git config --file "$CONFIG" --get gh-app.host-profile || true)" != "$PROFILE" ]]; then
    git config --file "$CONFIG" gh-app.host-profile "$PROFILE"
    echo "gh-app-host: $CONFIG gh-app.host-profile -> $PROFILE"
fi
if ! git config --file "$CONFIG" --get-all include.path | grep -qxF "$HTTPS"; then
    git config --file "$CONFIG" --add include.path "$HTTPS"
    echo "gh-app-host: $CONFIG includes $HTTPS"
fi
for from in git@github.com: ssh://git@github.com/; do
    if git config --file "$CONFIG" --get-all url.https://github.com/.insteadOf | grep -qxF "$from"; then
        git config --file "$CONFIG" --fixed-value --unset-all url.https://github.com/.insteadOf "$from"
        echo "gh-app-host: $CONFIG drops its own url $from -> https://github.com/, which $HTTPS holds"
    fi
done
