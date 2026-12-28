#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
# shellcheck disable=SC1091
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# omp (oh-my-pi) - the binary is mise-managed ("github:sjawhar/oh-my-pi" fork
# release in mise.toml, built by the fork's fork-release.yml workflow); the
# shim at shims/omp sets up the session environment. This installer wires config.

OMP_AGENT_DIR="${HOME}/.omp/agent"
mkdir -p "$OMP_AGENT_DIR"

# Agents and the other config files are canonical in dotfiles and linked.
# config.yml is not:
# shims/omp loads the committed file as a read-only PI_CONFIG_FILES overlay,
# and ~/.omp/agent/config.yml is the machine's own real file, where omp's
# runtime writes (/model picks, prompt answers) land. Converging the earlier
# layout (that path a link into the repo) copies the content in place: a
# running session re-reads this file before every subagent spawn, and one
# started under the link has no overlay to fall back on, so an empty file
# would strip its roles mid-session. The overlay wins on the duplicated keys.
# A fresh machine gets an empty mapping, so omp does not run its
# settings.json/agent.db migration into the file.
if [ -L "${OMP_AGENT_DIR}/config.yml" ]; then
    cp --remove-destination "$(readlink -f "${OMP_AGENT_DIR}/config.yml")" "${OMP_AGENT_DIR}/config.yml"
fi
[ -e "${OMP_AGENT_DIR}/config.yml" ] || echo '{}' > "${OMP_AGENT_DIR}/config.yml"
# models.yml is universal catalog patches; a machine's own provider routing
# (gateway baseUrl, apiKey) goes in the gitignored omp/models.local.yml, and
# scripts/omp-models-build merges it over the patches straight into the file omp
# reads, writing an `apiKeyFile` provider's key as a literal. A real file, not
# a link: no committed file holds the merged content, and shims/omp never
# mirrors models.yml into a named profile (a client profile must not inherit
# the default's gateway routing).
MODELS_OUT="${OMP_AGENT_DIR}/models.yml"
# Converge the earlier layout: a link to a built copy inside the repo.
[ -L "$MODELS_OUT" ] && rm "$MODELS_OUT"
rm -f "${DOTFILES_DIR}/omp/models.generated.yml"
env DOTFILES_DIR="$DOTFILES_DIR" "${DOTFILES_DIR}/scripts/omp-models-build" "$MODELS_OUT"
# mcp.json is not linked: shims/omp copies omp/mcp.<context>.json for each profile it sets up.
# A machine set up earlier keeps its link until the default profile's next launch replaces it
# with a copy.
# A dev box's omp context is `theorem`: on a machine with /etc/dev-box (the
# directory Theorem's dev-box set-up keeps the secrets broker's sign-in secret in) and no
# ${XDG_CONFIG_HOME:-$HOME/.config}/omp/context, this writes `theorem` there. A session that
# starts outside the launchers (a person's terminal, `ssh <host> omp`) now defaults to `theorem`
# even without the file; sami-devbox had no context file on 2026-12-15. A file that exists stays
# as it is, whatever it says, and so does a link.
# dev_box_omp_context MARKER: write the file when MARKER exists.
dev_box_omp_context() {
    local file="${XDG_CONFIG_HOME:-$HOME/.config}/omp/context"
    [ -e "$1" ] || return 0
    if [ -e "$file" ] || [ -L "$file" ]; then return 0; fi
    mkdir -p "${file%/*}"
    printf 'theorem\n' >"$file.new.$$" && mv -f "$file.new.$$" "$file"
}
dev_box_omp_context /etc/dev-box
# SAMI-RULES.md holds Sami's rules, .claude/CLAUDE.md, for every omp session in every directory and
# its task subagents: omp/config.yml names it in contextFiles.extra, a user-level file omp also gives
# subagents (it gives them no file named AGENTS.md). omp read the rules through CLAUDE_CONFIG_DIR
# until shims/omp stopped passing that on when its rules link is readable. The shim copies or
# links it into each named profile.
ensure_link "${DOTFILES_DIR}/.claude/CLAUDE.md" "${OMP_AGENT_DIR}/SAMI-RULES.md"
ensure_link "${DOTFILES_DIR}/omp/lsp.json"    "${OMP_AGENT_DIR}/lsp.json"
ensure_link "${DOTFILES_DIR}/omp/WATCHDOG.md" "${OMP_AGENT_DIR}/WATCHDOG.md"
ensure_link "${DOTFILES_DIR}/omp/WATCHDOG.yml" "${OMP_AGENT_DIR}/WATCHDOG.yml"
ensure_link "${DOTFILES_DIR}/omp/agents"      "${OMP_AGENT_DIR}/agents"
ensure_link "${DOTFILES_DIR}/omp/keybindings.yml" "${OMP_AGENT_DIR}/keybindings.yml"
# omp loads <agent dir>/hooks/<pre|post>/*.ts; post/jj-snapshot.ts is the one jj snapshotter.
ensure_link "${DOTFILES_DIR}/omp/hooks"       "${OMP_AGENT_DIR}/hooks"
# Standing rules: link every omp/rules/*.md. memory-graph.md is linked by
# installers/ctx-memory.sh. scripts/dotfiles-follow after a pull, and dotfiles-sync's tools step
# after a move, run this same script, so a rule added by commit goes live without a hand-run installer.
"${DOTFILES_DIR}/scripts/omp-link-rules"

# Extensions: dotfiles-owned sources are linked here; everything else is an OMP
# plugin installed from GitHub or npm. The pins live in the committed omp/plugins/package.json and
# bun.lock, and they change only by a commit: edit them in ~/.dotfiles in place, install, then
# `jj commit` them by name and run scripts/dotfiles-publish (the root AGENTS.md); every machine pulls.
# This installer installs exactly what they pin and writes no tracked file: `bun install
# --frozen-lockfile` never rewrites bun.lock, and the marketplace step puts the committed
# omp-plugins.lock.json back. On 2026-11-03 a hand upgrade that rewrote the pin in a following
# machine's checkout (sami-devbox) and was never committed stopped scripts/dotfiles-follow there.
# jj snapshotting is omp/hooks/post/jj-snapshot.ts alone (its header says so);
# a stale extension copy is pruned so no second, awaited snapshotter loads.
if [ -L "${OMP_AGENT_DIR}/extensions" ]; then rm "${OMP_AGENT_DIR}/extensions"; fi
mkdir -p "${OMP_AGENT_DIR}/extensions"
rm -f "${OMP_AGENT_DIR}/extensions/jj-snapshot.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/session-env.ts" "${OMP_AGENT_DIR}/extensions/session-env.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/session-project.ts" "${OMP_AGENT_DIR}/extensions/session-project.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/compaction-reminder.ts" "${OMP_AGENT_DIR}/extensions/compaction-reminder.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/viewport.ts" "${OMP_AGENT_DIR}/extensions/viewport.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/attention-queue.ts" "${OMP_AGENT_DIR}/extensions/attention-queue.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/refusal-cooldown.ts" "${OMP_AGENT_DIR}/extensions/refusal-cooldown.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/running-script-guard.ts" "${OMP_AGENT_DIR}/extensions/running-script-guard.ts"
ensure_link "${DOTFILES_DIR}/omp/extensions/span-account.ts" "${OMP_AGENT_DIR}/extensions/span-account.ts"
# The experiments extension: several session features, each behind its own gate (omp/extensions/experiments/index.ts).
# Only the entry is linked; its sibling modules resolve from the link's real path.
ensure_link "${DOTFILES_DIR}/omp/extensions/experiments/index.ts" "${OMP_AGENT_DIR}/extensions/experiments.ts"
ensure_link "${DOTFILES_DIR}/omp/plugins" "${HOME}/.omp/plugins"
(cd "${DOTFILES_DIR}/omp/plugins" && bun install --frozen-lockfile) \
    || echo "omp: plugin install failed (git auth, or package.json and bun.lock disagree: fix the pin in a commit)" >&2
# The envoy and Legion extensions install from npm (@sjawhar/pi-envoy, @sjawhar/pi-legion). The old
# git-pinned legion monorepo entry is gone from package.json, but bun install
# does not prune its leftover directory — and OMP discovers extensions by
# walking node_modules for omp.extensions, so a leftover copy double-loads the
# extension and delivers every envoy message twice.
rm -rf "${DOTFILES_DIR}/omp/plugins/node_modules/legion"
# Marketplace plugins install at user scope. Each marketplace entry of the committed
# omp-plugins.lock.json is the lowest version a machine must have: omp installs a catalog plugin
# only at the version its catalog resolves now, so no machine can go back to an older entry. A
# plugin at or above its entry gets no upgrade and no version warning. A plugin below it refreshes
# the marketplace catalog and upgrades; it gets a version warning only when it is still below
# afterward, and a failed omp command is reported whatever the version. Dotted-number strings
# compare as numbers. Any other pair satisfies the entry only when the two are equal JSON values of
# the same type; object key order does not matter. An empty or missing version is handled as it
# was before this rule.
# The install record (installed_plugins.json) is machine-local; the lock entry is not, and omp
# refuses to install a plugin whose name the lock already holds ("Runtime package name ...
# conflicts"), exiting 1 at the pinned version. So on a machine without the install, the stale lock
# entry is dropped first, and after the omp calls the committed bytes are put back, whatever omp
# wrote, so the checkout stays clean. The lock changes only by a commit. This installer and
# scripts/dotfiles-follow judge whether an install took by installed_plugins.json, whatever omp's
# exit status.
# Null, missing, and empty-string values print nothing. A dotted-number string prints raw. Another
# string has a str: prefix and its JSON text; a non-string has a json: prefix and its JSON text.
# The prefix keeps the value's kind clear, and JSON text keeps command substitution from cutting a
# trailing newline.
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
# Succeeds when installed version $1 satisfies lock entry $2. It returns 1 for empty values, as
# before. Dotted numbers compare component by component as integers (0.3.10 is above 0.3.9; 1.2
# equals 1.2.0; 0.3.09 equals 0.3.9), as digit strings without leading zeros, so no component is
# read as octal or overflows $(( )).
# Digits are ASCII 0-9 alone, listed one by one, since in a UTF-8 locale bash's [0-9] also matches
# other digits (U+0661, U+FF11), which dotfiles-follow does not. Any other pair must be equal JSON
# values of the same type, represented by sorted compact JSON text; object key order does not
# matter. Call it only in a condition.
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
# A machine skips every plugin of a marketplace that its ${XDG_CONFIG_HOME:-$HOME/.config}/omp/skip-marketplaces
# names, one owner/repo per line (`#` starts a comment). The laptop lists theorem-labs/verification-skills
# and theorem-labs/core-ops: Sami wants no skill of either on it (dispatch://HOME-383). A skipped
# plugin that is already installed stays installed; `omp plugin uninstall` removes it.
install_marketplace_plugin() {
    local marketplace="$1" plugin="$2" lock="${DOTFILES_DIR}/omp/plugins/omp-plugins.lock.json" want have
    local skip="${XDG_CONFIG_HOME:-$HOME/.config}/omp/skip-marketplaces"
    if [ -f "$skip" ] && awk -v m="$marketplace" '{ sub(/#.*/, ""); gsub(/^[ \t]+|[ \t]+$/, "") } $0 == m { found = 1 } END { exit !found }' "$skip"; then
        echo "omp: ${plugin} not installed: ${skip} names ${marketplace}"
        return 0
    fi
    # Share dotfiles-follow's directory lock while reading, changing and restoring the pin file.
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
    # The saved copy lives outside the checkout, and a failed omp call does not stop the restore
    # (set -e), so no run leaves the lock changed or a stray file in the tracked tree.
    local saved rc=0
    saved="$(mktemp)"
    cp "$lock" "$saved"
    if [ -z "$have" ]; then
        jq --arg name "${plugin%@*}" 'del(.plugins[$name])' "$saved" > "$lock"
        omp plugin install "$plugin" || rc=$?
    elif [ -n "$want" ] && ! marketplace_version_at_least "$have" "$want"; then
        { omp plugin marketplace update "${plugin#*@}" && omp plugin upgrade "$plugin"; } || rc=$?
    else
        # The catalog is updated even when the plugin needs no upgrade (it is at or above the
        # lock's entry, or the lock has none), so a catalog that stopped resolving is reported on
        # every machine, not only on one that needs an upgrade. A failure is reported, not fatal.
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
# theorem-labs/verification-skills: the team catalog. All four of its plugins are installed
# because the fleet uses skills from each: validation-loop (verification); designing-tasks and
# running-task-qa (tasks); running-heavy-jobs, which sends heavy work to the cluster
# (dispatch://INFRA-898), maintaining-prover-forks, using-transcript-store and
# calling-the-model-gateway (engineering); setting-up-a-dev-box-for-agents (dev-infra). Taking
# fewer would drop skills in daily use. Four skills of the same daily work are not in this catalog:
# verification-before-completion is a skill of the superpowers plugin, and opening-a-pr,
# landing-a-pr and finding-dropped-work are this repository's own skills, in
# plugins/sjawhar/skills/.
#
# team_catalog_step in scripts/dotfiles-follow does the work; follow's own run and dotfiles-sync's
# tools step run the same step without --installer. With it, the step fetches the catalog once in
# each run, reads the catalog's name from the registration that fetch leaves (Oh My Pi names it
# after the catalog), installs each of the four missing under that name and upgrades one below its
# lock entry. When the name changed, it moves the four: it uninstalls them under the old name,
# installs them under the new one, and removes the old registration last, only once all four are
# under the new name, so a run that fails half way leaves that registration to mark the move for
# the next run. `omp plugin marketplace update` refuses a rename, so the step reads the name from
# the refreshed registration. Before installing or upgrading a manifest-only engineering or
# dev-infra release, it installs or updates and enables agent-infra. It retains the old plugin
# IDs. The machine's skip-marketplaces list can skip the step without changing installed plugins.
# Stop before the other marketplaces when the follower reports unresolved recovery, a signal
# interrupts it, or a failed invocation leaves a switch reference that another run must settle.
team_cutover_pending() {
    local config="${PI_CONFIG_DIR-.omp}" root registry dir name suffix
    if [[ -n ${OMP_CONFIG_ROOT:-} ]]; then
        root=$OMP_CONFIG_ROOT
    elif [[ $config == /* ]]; then
        root=$config
    else
        root="$HOME/$config"
    fi
    [[ $root == /* ]] || root="$PWD/$root"
    if [[ ! -e $root && ! -L $root ]]; then
        local ancestor=$root
        while [[ ! -e $ancestor && ! -L $ancestor ]]; do
            ancestor=${ancestor%/*}
            ancestor=${ancestor:-/}
        done
        [[ -d $ancestor && -x $ancestor ]] || return 0
        return 1
    fi
    registry=$(readlink -f -- "$root/marketplaces.json") || return 0
    dir=${registry%/*} name=${registry##*/}
    [[ -r ${dir:-/} && -x ${dir:-/} ]] || return 0
    for suffix in "" .preparing .settled; do
        local reference="$dir/.$name.dotfiles-follow-cutover$suffix"
        [[ ! -L $reference && ! -e $reference ]] || return 0
    done
    return 1
}
install_team_catalog() {
    local rc=0
    "${DOTFILES_DIR}/scripts/dotfiles-follow" --team-catalog --installer --repo "$DOTFILES_DIR" || rc=$?
    if (( rc != 0 )) && team_cutover_pending; then
        (echo "omp: the team catalog step exited $rc and a marketplace switch may still be pending. Stopping before other marketplace commands." >&2) || :
        return 3
    fi
    if (( rc == 3 || rc > 128 )); then
        return "$rc"
    fi
    if (( rc != 0 )); then
        (echo "omp: the team catalog step exited $rc; verification, tasks, engineering or dev-infra may be missing or below the lock (the lines above name each step that failed)" >&2) || :
    fi
}
install_team_catalog
# theorem-labs/core-ops: the company's operations skills, for the documents a customer reads.
install_marketplace_plugin theorem-labs/core-ops core-ops@core-ops
# slack@claude-plugins-official brings the Slack skills (slack-messaging, slack-search, ...) written
# for the tools of the slack server in omp/mcp.theorem.json. Claude Code installs it from .claude/settings.json.
# omp reads Claude Code's plugin registry only where Claude's user root is opted in: enabledProviders
# lists claude or claude-plugins, or CLAUDE_CONFIG_DIR is set. .bashrc sets that variable for Claude
# Code, and with it omp loaded the registry's stale plugin copies as duplicate skills, so shims/omp
# starts omp without it and omp holds its own install.
install_marketplace_plugin anthropics/claude-plugins-official slack@claude-plugins-official

# Skills: pools are listed in skills.customDirectories in omp/config.yml, which omp reads at
# every skill discovery. omp/extensions/dotfiles-skills.ts fed them through resources_discover
# until 2026-11-28, and omp's rediscovery for an unknown skill:// name drops those directories
# (dispatch://HOME-380); scripts/omp-link-rules (below, and after every pull) removes its leftover
# link. The old flat symlink farm (scripts/omp-sync-skills -> ~/.omp/agent/skills) is
# retired: live sessions snapshotted farm paths, so every re-sync prune broke
# them mid-flight.
# Convergence: prune leftover farm symlinks on machines that predate the
# retirement (real user-authored skill dirs in ~/.omp/agent/skills survive).
[ -d "${HOME}/.omp/agent/skills" ] && find "${HOME}/.omp/agent/skills" -maxdepth 1 -type l -delete

# Vendor checkouts behind the skill pools in omp/config.yml.
# Our fork of compound-engineering: `sami` branch = the compound-engineering-v*
# release tag plus fork-local patches (ce-simplify-code reviews on the `sol`
# agent, a top-tier GPT model, not the Sonnet class; ce-babysit-pr's pr-snapshot reads a stack its
# token cannot read as no stack; ce-test-browser waits on text with agent-browser
# 0.45.0). This pins compound-engineering-v3.41.0 with those changes. For an upstream version bump,
# rebase the release on its new tag, run `bun run test`, publish, and re-pin here.
# Check that skills.ignoredSkills in omp/config.yml still names shipped skills
# and compare the skill catalogs before adopting the new tag.
ensure_vendor https://github.com/sjawhar/compound-engineering-plugin.git compound-engineering bd850f13cfe5e55618dc7bbcd8718891ff636353
if [ -d "${DOTFILES_DIR}/vendor/compound-engineering/.git" ]; then
    git -C "${DOTFILES_DIR}/vendor/compound-engineering" remote get-url upstream &>/dev/null || \
        git -C "${DOTFILES_DIR}/vendor/compound-engineering" remote add upstream https://github.com/EveryInc/compound-engineering-plugin.git
fi
# Every's Compound Writing: 33 cw-* writing skills, entry skill cw-scribe.
# Pinned to upstream HEAD 90f043ca (2026-11-19; adopted at 8fd0ec88, 2026-10-30). Bump: re-pin
# here and diff the skill set for new arrivals and name collisions with the
# ce-* and plugins/sjawhar skills.
ensure_vendor https://github.com/EveryInc/compound-writing.git compound-writing 90f043ca8c1b7dc86974babc0305cbc64b320e4f
# gh-stack v0.3.0, the clone this box already runs: an unpinned vendor never moves after its clone.
ensure_vendor https://github.com/github/gh-stack.git gh-stack 2a49e6751238633db504655d8a8eba3e433e827d
ensure_vendor https://github.com/DataDog/pup.git pup
# pup ships ~11 dd-* skills (plus 50 agents, pruned from omp/agents); only
# dd-pup is wanted — the rest swamp session context. Converge fresh clones.
find "${DOTFILES_DIR}/vendor/pup/skills" -mindepth 1 -maxdepth 1 -type d -name 'dd-*' ! -name 'dd-pup' -exec rm -rf {} +
# Pinned: upstreams restructured after these commits (skills moved under
# packages/); omp/config.yml expects this layout.
ensure_vendor https://github.com/getsentry/sentry-for-ai.git sentry-for-ai 2c34b9a2ecff03005d381e60013d7d5849801a62
ensure_vendor https://github.com/getsentry/cli.git sentry-cli 33028c2ac93e027ce3faa9045efc91d895deae1a
# typesafe-ai/skills is a 2-commit, single-skill repo (skills/typesafe-ai/SKILL.md);
# pinned so reflect's jev-turn-label.py (plugins/sjawhar/skills/reflect/) keeps the
# API reference its design decisions cite, not whatever the docs say later. Bump:
# re-pin here and re-check jev-turn-label.py's criteria against the live docs.
ensure_vendor https://github.com/typesafe-ai/skills.git typesafe-ai 65a39f393687675ce170e6094757de20370365b9
# Pulumi's own agent skills (vendor skill for tool facts, dispatch://INFRA-26).
ensure_vendor https://github.com/pulumi/agent-skills.git pulumi-agent-skills ed5c8c34dc0dc24dad2a82cb605641402f41b146

# GitHub CLI's own "gh" skill (reference for driving `gh`, dispatch://INFRA-26).
# `gh skill install` places it in ~/.agents/skills (user scope), which OMP's
# built-in "agents" discovery provider already reads natively (on by default) -
# no customDirectories entry needed. This block only materializes/pins it:
# pinned to the cli/cli v2.106.1 tag commit, matching mise.toml's
# `gh = "2.106.1"` pin (a newer skill documents flags, e.g. `--attach`, that an
# older installed `gh` rejects) - re-pin here whenever mise.toml's gh version
# moves. Non-fatal when `gh` is absent (agent boxes without it) or `gh skill`
# is unavailable.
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

# agent-c skills required by instructions that apply outside agent-c, linked
# per-skill into the farm omp/config.yml names (pointing at agent-c's whole
# skills directory would publish ~100 skills). Linked only where agent-c is checked out.
AGENT_C_GLOBAL_SKILLS="${HOME}/src/agent-c/.claude/skills"
OMP_AGENT_C_FARM="${HOME}/.omp/skill-farms/agent-c"
# shellcheck disable=SC2043 # a list of one today; another skill is one more word here
for global_skill in maintaining-inspect; do
    if [ -d "${AGENT_C_GLOBAL_SKILLS}/${global_skill}" ]; then
        mkdir -p "${OMP_AGENT_C_FARM}"
        ensure_link "${AGENT_C_GLOBAL_SKILLS}/${global_skill}" "${OMP_AGENT_C_FARM}/${global_skill}"
    else
        [ -L "${OMP_AGENT_C_FARM}/${global_skill}" ] && rm "${OMP_AGENT_C_FARM}/${global_skill}"
    fi
done


# Prompt templates (slash commands). OMP loads them from exactly two hardcoded
# dirs (prompt-templates.ts loadPromptTemplates: agentDir/prompts and
# cwd/.omp/prompts) with no settings key and no plugin hook, and Bun.Glob does
# not descend into symlinked subdirs — so the files must physically sit in one
# directory. Linking the whole dir to the single command source means a new
# command is live immediately, with no sync step to forget. The retired
# scripts/omp-sync-prompts farmed per-file links from three namespaces; legion
# is headless orchestration where a user-only command is incoherent, and the
# sentry commands were unwanted, so one source is all there is.
# Converge machines still carrying the farm: drop its symlinks, then rmdir —
# which fails harmlessly if a real user-authored prompt file is in there.
if [ -d "${OMP_AGENT_DIR}/prompts" ] && [ ! -L "${OMP_AGENT_DIR}/prompts" ]; then
    find "${OMP_AGENT_DIR}/prompts" -maxdepth 1 -type l -delete
    rmdir "${OMP_AGENT_DIR}/prompts" 2> /dev/null \
        || echo "omp: ${OMP_AGENT_DIR}/prompts still has real files; move them and re-run to adopt the symlink" >&2
fi
ensure_link "${DOTFILES_DIR}/plugins/sjawhar/commands" "${OMP_AGENT_DIR}/prompts"
