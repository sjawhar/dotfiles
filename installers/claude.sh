#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

ensure_command claude "curl -fsSL https://claude.ai/install.sh | bash"

[ -L "${DOTFILES_DIR}/.claude/agents" ] && rm "${DOTFILES_DIR}/.claude/agents"
if [ -d "${DOTFILES_DIR}/.claude/skills" ] && [ ! -L "${DOTFILES_DIR}/.claude/skills" ]; then
    rm -rf "${DOTFILES_DIR}/.claude/skills"
fi

private_skills="${DOTFILES_DIR}/.secrets/dotfiles/skills"
if [ -d "$private_skills" ]; then
    mkdir -p "$HOME/.claude/skills"
    for skill in "$private_skills"/*/; do
        [ -f "${skill}SKILL.md" ] || continue
        ensure_link "${skill%/}" "$HOME/.claude/skills/$(basename "$skill")"
    done
fi

envoy_json="${XDG_CONFIG_HOME:-$HOME/.config}/legion/envoy.json"
if [ -f "$envoy_json" ]; then
    ensure_link "$envoy_json" "${DOTFILES_DIR}/.claude/envoy.json"
fi

case "$(uname -s)" in
    Darwin) managed="/Library/Application Support/ClaudeCode/managed-settings.json" ;;
    *) managed=/etc/claude-code/managed-settings.json ;;
esac
channel='{"marketplace": "legion-plugins", "plugin": "claude-envoy"}'
current='{}'
[ -f "$managed" ] && current=$(jq . "$managed")
if ! jq -e --argjson c "$channel" '.channelsEnabled == true and any((.allowedChannelPlugins // [])[]; . == $c)' \
    <<<"$current" >/dev/null; then
    sudo mkdir -p "$(dirname "$managed")"
    jq --argjson c "$channel" '.channelsEnabled = true | .allowedChannelPlugins = ((.allowedChannelPlugins // []) + [$c] | unique)' \
        <<<"$current" | sudo tee "$managed" >/dev/null
    sudo chmod 644 "$managed"
    echo "Wrote $managed: Claude Code channels on, claude-envoy@legion-plugins allowlisted."
fi

if [ -t 0 ]; then
    echo
    echo "If you haven't installed the sjawhar plugin in Claude Code yet, run:"
    echo "  /plugin install sjawhar@sjawhar"
    echo "from inside a Claude Code session. The sjawhar marketplace is already declared by"
    echo "${DOTFILES_DIR}/.claude-plugin/marketplace.json."
fi
