#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
# shellcheck disable=SC1091
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

OMP_AGENT_DIR="${HOME}/.omp/agent"
mkdir -p "$OMP_AGENT_DIR"

omp_config_copy() {
    if [ -L "$1" ]; then
        cp "$(readlink -f "$1")" "$1.new.$$"
        mv -f "$1.new.$$" "$1"
    fi
    [ -e "$1" ] || echo '{}' >"$1"
}
omp_config_copy "${OMP_AGENT_DIR}/config.yml"
MODELS_OUT="${OMP_AGENT_DIR}/models.yml"
[ -L "$MODELS_OUT" ] && rm "$MODELS_OUT"
rm -f "${DOTFILES_DIR}/omp/models.generated.yml"
env DOTFILES_DIR="$DOTFILES_DIR" "${DOTFILES_DIR}/scripts/omp-models-build" "$MODELS_OUT"
dev_box_omp_context() {
    local file="${XDG_CONFIG_HOME:-$HOME/.config}/omp/context"
    [ -e "$1" ] || return 0
    if [ -e "$file" ] || [ -L "$file" ]; then return 0; fi
    mkdir -p "${file%/*}"
    printf 'theorem\n' >"$file.new.$$" && mv -f "$file.new.$$" "$file"
}
dev_box_omp_context /etc/dev-box
ensure_link "${DOTFILES_DIR}/.claude/CLAUDE.md" "${OMP_AGENT_DIR}/SAMI-RULES.md"
ensure_link "${DOTFILES_DIR}/omp/lsp.json"    "${OMP_AGENT_DIR}/lsp.json"
ensure_link "${DOTFILES_DIR}/omp/WATCHDOG.md" "${OMP_AGENT_DIR}/WATCHDOG.md"
ensure_link "${DOTFILES_DIR}/omp/WATCHDOG.yml" "${OMP_AGENT_DIR}/WATCHDOG.yml"
ensure_link "${DOTFILES_DIR}/omp/agents"      "${OMP_AGENT_DIR}/agents"
ensure_link "${DOTFILES_DIR}/omp/keybindings.yml" "${OMP_AGENT_DIR}/keybindings.yml"
ensure_link "${DOTFILES_DIR}/omp/hooks"       "${OMP_AGENT_DIR}/hooks"
"${DOTFILES_DIR}/scripts/omp-link-rules"

if [ -L "${OMP_AGENT_DIR}/extensions" ]; then rm "${OMP_AGENT_DIR}/extensions"; fi
mkdir -p "${OMP_AGENT_DIR}/extensions"
rm -f "${OMP_AGENT_DIR}/extensions/jj-snapshot.ts"
omp_viewport_link() {
    if [ "$(uname -s)" = Darwin ]; then
        ensure_link "${DOTFILES_DIR}/omp/extensions/viewport.ts" "$1/viewport.ts"
    else
        rm -f "$1/viewport.ts"
    fi
}
omp_viewport_link "${OMP_AGENT_DIR}/extensions"
ensure_link "${DOTFILES_DIR}/omp/extensions/session-env.ts" "${OMP_AGENT_DIR}/extensions/session-env.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/session-project.ts" "${OMP_AGENT_DIR}/extensions/session-project.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/compaction-reminder.ts" "${OMP_AGENT_DIR}/extensions/compaction-reminder.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/attention-queue.ts" "${OMP_AGENT_DIR}/extensions/attention-queue.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/refusal-cooldown.ts" "${OMP_AGENT_DIR}/extensions/refusal-cooldown.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/running-script-guard.ts" "${OMP_AGENT_DIR}/extensions/running-script-guard.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/span-account.ts" "${OMP_AGENT_DIR}/extensions/span-account.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/experiments/index.ts" "${OMP_AGENT_DIR}/extensions/experiments.ts"
ensure_link "${DOTFILES_DIR}/omp/plugins" "${HOME}/.omp/plugins"
(cd "${DOTFILES_DIR}/omp/plugins" && bun install --frozen-lockfile) \
    || echo "omp: plugin install failed (git auth, or package.json and bun.lock disagree: fix the pin in a commit)" >&2
rm -rf "${DOTFILES_DIR}/omp/plugins/node_modules/legion"
marketplace_version_text() {
    jq -r 'if . == null or . == "" then empty
        elif type == "string" and test("\\A[0-9]+(\\.[0-9]+)*\\z") then .
        elif type == "string" then "str:" + tojson
        else "json:" + tojson end'
}
marketplace_plugin_version() {
    jq -S -c --arg p "$1" '.plugins[$p][0].version' \
        "${DOTFILES_DIR}/omp/plugins/installed_plugins.json" 2>/dev/null | marketplace_version_text || true
}
marketplace_lock_version() {
    jq -S -c --arg n "$1" '.plugins[$n].version' \
        "${DOTFILES_DIR}/omp/plugins/omp-plugins.lock.json" | marketplace_version_text
}
marketplace_version_at_least() {
    local numeric='^[0123456789]+(\.[0123456789]+)*$' h w i n
    if [ -z "$1" ] || [ -z "$2" ]; then
        return 1
    fi
    if ! [[ $1 =~ $numeric && $2 =~ $numeric ]]; then
        [ "$1" = "$2" ]
        return
    fi
    local -a have want
    IFS=. read -ra have <<< "$1"
    IFS=. read -ra want <<< "$2"
    n=$(( ${#have[@]} > ${#want[@]} ? ${#have[@]} : ${#want[@]} ))
    for (( i = 0; i < n; i++ )); do
        h=${have[i]:-0} w=${want[i]:-0}
        h=${h#"${h%%[!0]*}"} w=${w#"${w%%[!0]*}"}
        if (( ${#h} != ${#w} )); then
            (( ${#h} > ${#w} ))
            return
        fi
        if [[ $h != "$w" ]]; then
            [[ $h > "$w" ]]
            return
        fi
    done
    return 0
}
install_marketplace_plugin() {
    local marketplace="$1" plugin="$2" lock="${DOTFILES_DIR}/omp/plugins/omp-plugins.lock.json" want have
    local skip="${XDG_CONFIG_HOME:-$HOME/.config}/omp/skip-marketplaces"
    if [ -f "$skip" ] && awk -v m="$marketplace" '{ sub(/#.*/, ""); gsub(/^[ \t]+|[ \t]+$/, "") } $0 == m { found = 1 } END { exit !found }' "$skip"; then
        echo "omp: ${plugin} not installed: ${skip} names ${marketplace}"
        return 0
    fi
    local lock_fd
    if ! exec {lock_fd}<"${lock%/*}"; then
        echo "omp: cannot open ${lock%/*} for marketplace updates" >&2
        return 1
    fi
    if ! flock -n "$lock_fd"; then
        exec {lock_fd}<&-
        echo "omp: another marketplace update holds ${lock%/*}" >&2
        return 1
    fi
    omp plugin marketplace list | grep -q "$marketplace" || omp plugin marketplace add "$marketplace"
    want=$(marketplace_lock_version "${plugin%@*}")
    have=$(marketplace_plugin_version "$plugin")
    local saved rc=0
    saved="$(mktemp)"
    cp "$lock" "$saved"
    if [ -z "$have" ]; then
        jq --arg name "${plugin%@*}" 'del(.plugins[$name])' "$saved" > "$lock"
        omp plugin install "$plugin" || rc=$?
    elif [ -n "$want" ] && ! marketplace_version_at_least "$have" "$want"; then
        { omp plugin marketplace update "${plugin#*@}" && omp plugin upgrade "$plugin"; } || rc=$?
    else
        omp plugin marketplace update "${plugin#*@}" >/dev/null 2>&1 \
            || echo "omp: marketplace ${plugin#*@} no longer resolves; ${plugin} is pinned at ${have#str:} and cannot be upgraded" >&2
    fi
    cp "$saved" "$lock"
    rm -f "$saved"
    (( rc == 0 )) || echo "omp: ${plugin}: omp plugin exited $rc" >&2
    have=$(marketplace_plugin_version "$plugin")
    if [ -z "$have" ]; then
        echo "omp: installing ${plugin} failed" >&2
    elif [ -n "$want" ] && ! marketplace_version_at_least "$have" "$want"; then
        if [[ $have == json:* ]]; then
            echo "omp: ${plugin} is recorded as ${have#json:}, which is not a version string" >&2
        elif [[ $want == json:* ]]; then
            echo "omp: omp-plugins.lock.json records ${want#json:} for ${plugin}, which is not a version string" >&2
        else
            echo "omp: ${plugin} is ${have#str:}, below ${want#str:}, the lowest version omp-plugins.lock.json records" >&2
        fi
    fi
    exec {lock_fd}<&-
}
install_team_catalog() {
    "${DOTFILES_DIR}/scripts/dotfiles-follow" --team-catalog --installer --repo "$DOTFILES_DIR" \
        || echo "omp: the team catalog step exited $?; verification, tasks, engineering or dev-infra may be missing or below the lock (the lines above name each step that failed)" >&2
}
install_team_catalog
install_marketplace_plugin theorem-labs/core-ops core-ops@core-ops
install_marketplace_plugin anthropics/claude-plugins-official slack@claude-plugins-official

[ -d "${HOME}/.omp/agent/skills" ] && find "${HOME}/.omp/agent/skills" -maxdepth 1 -type l -delete

ensure_vendor https://github.com/sjawhar/compound-engineering-plugin.git compound-engineering bd850f13cfe5e55618dc7bbcd8718891ff636353
if [ -d "${DOTFILES_DIR}/vendor/compound-engineering/.git" ]; then
    git -C "${DOTFILES_DIR}/vendor/compound-engineering" remote get-url upstream &>/dev/null || \
        git -C "${DOTFILES_DIR}/vendor/compound-engineering" remote add upstream https://github.com/EveryInc/compound-engineering-plugin.git
fi
ensure_vendor https://github.com/EveryInc/compound-writing.git compound-writing 90f043ca8c1b7dc86974babc0305cbc64b320e4f
ensure_vendor https://github.com/github/gh-stack.git gh-stack 2a49e6751238633db504655d8a8eba3e433e827d
ensure_vendor https://github.com/DataDog/pup.git pup
find "${DOTFILES_DIR}/vendor/pup/skills" -mindepth 1 -maxdepth 1 -type d -name 'dd-*' ! -name 'dd-pup' -exec rm -rf {} +
ensure_vendor https://github.com/getsentry/sentry-for-ai.git sentry-for-ai 2c34b9a2ecff03005d381e60013d7d5849801a62
ensure_vendor https://github.com/getsentry/cli.git sentry-cli 33028c2ac93e027ce3faa9045efc91d895deae1a
ensure_vendor https://github.com/typesafe-ai/skills.git typesafe-ai 65a39f393687675ce170e6094757de20370365b9
ensure_vendor https://github.com/pulumi/agent-skills.git pulumi-agent-skills ed5c8c34dc0dc24dad2a82cb605641402f41b146

GH_SKILL_PIN="9171e63e7e6028db976bd064d9f65ce62c93d2ff"
GH_SKILL_FILE="${HOME}/.agents/skills/gh/SKILL.md"
if command -v gh &>/dev/null; then
    gh_skill_present=0
    if gh skill list 2>/dev/null | awk -F'\t' '$1=="gh"{f=1} END{exit !f}'; then
        gh_skill_present=1
    fi
    gh_skill_pinned=""
    if [ -f "$GH_SKILL_FILE" ]; then
        gh_skill_pinned=$(grep -m1 '^\s*github-pinned:' "$GH_SKILL_FILE" | awk '{print $2}') || true
    fi
    if [ "$gh_skill_present" != "1" ] || [ "$gh_skill_pinned" != "$GH_SKILL_PIN" ]; then
        gh skill install cli/cli gh --agent universal --scope user --pin "$GH_SKILL_PIN" --force || true
    fi
fi

AGENT_C_GLOBAL_SKILLS="${HOME}/src/agent-c/.claude/skills"
OMP_AGENT_C_FARM="${HOME}/.omp/skill-farms/agent-c"
# shellcheck disable=SC2043
for global_skill in maintaining-inspect; do
    if [ -d "${AGENT_C_GLOBAL_SKILLS}/${global_skill}" ]; then
        mkdir -p "${OMP_AGENT_C_FARM}"
        ensure_link "${AGENT_C_GLOBAL_SKILLS}/${global_skill}" "${OMP_AGENT_C_FARM}/${global_skill}"
    else
        [ -L "${OMP_AGENT_C_FARM}/${global_skill}" ] && rm "${OMP_AGENT_C_FARM}/${global_skill}"
    fi
done


if [ -d "${OMP_AGENT_DIR}/prompts" ] && [ ! -L "${OMP_AGENT_DIR}/prompts" ]; then
    find "${OMP_AGENT_DIR}/prompts" -maxdepth 1 -type l -delete
    rmdir "${OMP_AGENT_DIR}/prompts" 2> /dev/null \
        || echo "omp: ${OMP_AGENT_DIR}/prompts still has real files; move them and re-run to adopt the symlink" >&2
fi
ensure_link "${DOTFILES_DIR}/plugins/sjawhar/commands" "${OMP_AGENT_DIR}/prompts"
