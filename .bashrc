# Dotfiles shell configuration
# Structure: Non-interactive safe stuff first, then interactive-only below the guard

DOTFILES_DIR="${DOTFILES_DIR:-${HOME}/.dotfiles}"

# ==============================================================================
# NON-INTERACTIVE SAFE SECTION
# Everything above the interactive guard runs for ALL shells (including
# non-interactive SSH commands like: ssh host 'some-command')
# ==============================================================================

# ------------------------------------------------------------------------------
# Shell detection (must be first - other sections depend on this)
# ------------------------------------------------------------------------------

if [ -n "${ZSH_VERSION:-}" ]; then
    DOTFILES_SHELL="zsh"
else
    DOTFILES_SHELL="bash"
fi

if [ -f "${DOTFILES_DIR}/dockerfunc" ]; then
    source "${DOTFILES_DIR}/dockerfunc"
fi

# systemd's per-user runtime dir. pam_systemd sets this for login sessions, but
# shells inside a tmux server that was itself started without it (e.g. by an
# agent over SSH) inherit the gap, which breaks systemctl --user and anything
# that looks for sockets there (forward's arming socket among them).
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

# ------------------------------------------------------------------------------
# Mise (tool version manager) - data stored in ~/.mise
# ------------------------------------------------------------------------------

export MISE_DATA_DIR="${HOME}/.mise"
# mise's trust is set in the global config (mise.toml's [settings]
# trusted_config_paths), not here: it must apply to every mise invocation, not
# only shells that source this file, because paranoid = true there turns off the
# CI auto-trust that let any checkout's config run code (dispatch://INFRA-5432).
# An env var here (precedence rank 2) would override that global setting (rank 4),
# so unset any inherited one: before the fix a tmux server and old omp sessions
# carried the old narrow value, and an inherited one makes every ~/src config read
# "not trusted". The config trusts ~/.dotfiles, ~/.worktrees and ~/src.
unset MISE_TRUSTED_CONFIG_PATHS

if [ -x "${DOTFILES_DIR}/bin/mise" ]; then
    eval "$("${DOTFILES_DIR}/bin/mise" activate --shims "$DOTFILES_SHELL")"
elif command -v mise &>/dev/null; then
    eval "$(mise activate --shims "$DOTFILES_SHELL")"
fi

# ------------------------------------------------------------------------------
# Tmux socket directory (keep out of /tmp to avoid systemd-tmpfiles cleanup)
# ------------------------------------------------------------------------------

export TMUX_TMPDIR="${HOME}/.tmux/sockets"
[ -d "$TMUX_TMPDIR" ] || mkdir -p "$TMUX_TMPDIR"

# ------------------------------------------------------------------------------
# Path additions
# ------------------------------------------------------------------------------

# NPM global packages
export NPM_CONFIG_PREFIX="${HOME}/.npm-global"
export PATH="${NPM_CONFIG_PREFIX}/bin:$PATH"

# Dotfiles paths (shims/ for wrappers, bin/ for binaries)
# Must be early to take precedence
_path=""
if [ "$DOTFILES_SHELL" = zsh ]; then
    IFS=':' read -rA _parts <<< "$PATH"
else
    IFS=':' read -ra _parts <<< "$PATH"
fi
for _p in "${_parts[@]}"; do
    [[ "$_p" != "${DOTFILES_DIR}/bin" && "$_p" != "${DOTFILES_DIR}/shims" ]] && _path="${_path:+$_path:}$_p"
done
export PATH="${DOTFILES_DIR}/shims:${DOTFILES_DIR}/bin:${DOTFILES_DIR}/scripts:$_path"
unset _path _parts _p

# ------------------------------------------------------------------------------
# Language-specific environments
# ------------------------------------------------------------------------------

# Rust/Cargo
[ ! -f "${HOME}/.cargo/env" ] || . "${HOME}/.cargo/env"

# ------------------------------------------------------------------------------
# Tool configuration (environment variables)
# ------------------------------------------------------------------------------

# jj (Jujutsu) - load config from both user-specific and shared dotfiles
export JJ_CONFIG="${HOME}/.config/jj/config.toml:${DOTFILES_DIR}/.jjconfig.toml"

# pup (Datadog CLI) keeps its OAuth tokens in ~/.config/pup/ at 0600, not in a keyring.
# No machine here runs a Secret Service -- gnome-keyring is not installed -- so pup falls back
# to the KERNEL keyring, which is session-scoped: the login dies with the shell that made it.
# That is why the 2026-11-06 17:59Z login left the box unauthenticated within minutes. pup reads
# this from the environment only; `token_storage: file` in ~/.config/pup/config.yml is ignored
# (measured 2026-11-07 19:20Z: with the config alone pup still warns, with this it does not).
export DD_TOKEN_STORAGE=file

# Route xdg-open through forward to the laptop browser. The daemon pins an
# absolute opener path, so this is safe on both machines.
export BROWSER="${DOTFILES_DIR}/shims/xdg-open"


# Claude Code — state lives in ${DOTFILES_DIR}/.claude/; `cld --profile NAME` uses ${DOTFILES_DIR}/.claude-profiles/NAME.
# An inherited value is kept: Claude Code's Bash tool sources this file, and under `cld --profile NAME` its shells keep the profile's directory.
export CLAUDE_CONFIG_DIR="${CLAUDE_CONFIG_DIR:-${DOTFILES_DIR}/.claude}"
export CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1
export ANTHROPIC_1M_CONTEXT=true

# Playwright's `install` deletes every browser in its browsers directory (~/.cache/ms-playwright, or
# PLAYWRIGHT_BROWSERS_PATH below on a machine with the big disk) whose .links target it cannot read,
# and the cache is shared with every agent box, whose checkouts this shell cannot see (agentbox/mounts).
# Boxes get the same setting from scripts/agentbox's session_env.
export PLAYWRIGHT_SKIP_BROWSER_GC=1

# Language caches on the big disk, where a machine has one (/mnt/nvme/$USER, as on the devboxes):
# uv's cache (20 GB) and Go's module cache (9 GB) otherwise grow on a root disk shared with every
# session (dispatch://INFRA-6). Go's build cache is one directory for every session and lane;
# devbox/gocache-cap holds it, any GOCACHE a lane names under /mnt/scratch/$USER or /mnt/nvme/$USER,
# and Go's default ~/.cache/go-build under one size cap together. A venv on the root disk can no
# longer hardlink from uv's cache, so uv falls back to copying.
# Guarded on the directory, so an agent box, which does not mount it, keeps the home defaults;
# a value the caller already has wins.
# On sami-devbox the losable part goes to the local-SSD scratch, /mnt/scratch/$USER, made at
# every boot with the same layout by devbox/gce-disks (dispatch://INFRA-993, "Shape and disks"):
# TMPDIR, GOTMPDIR, the Go build cache and the uv and pip caches. A machine without that
# directory (sami-rocqperf) keeps all of it on /mnt/nvme.
if [ -d "/mnt/nvme/${USER:-$(id -un)}" ]; then
    _scratch="/mnt/nvme/${USER:-$(id -un)}"
    [ -d "/mnt/scratch/${USER:-$(id -un)}" ] && _scratch="/mnt/scratch/${USER:-$(id -un)}"
    export UV_CACHE_DIR="${UV_CACHE_DIR:-$_scratch/cache/uv}"
    # A venv on the state disk cannot hardlink from a cache on scratch; say copy, or uv warns at
    # every install that it fell back to it.
    case "$UV_CACHE_DIR" in /mnt/scratch/*) export UV_LINK_MODE="${UV_LINK_MODE:-copy}" ;; esac
    export GOMODCACHE="${GOMODCACHE:-/mnt/nvme/${USER:-$(id -un)}/gomodcache}"
    export GOCACHE="${GOCACHE:-$_scratch/gocache}"
    # The rest of the big caches, in the same shape: a model hub (4.5 GB), Playwright's and
    # Puppeteer's browser downloads (2.2 GB and 0.7 GB), mise's version lists (1 GB), pip's wheels
    # (0.5 GB) and bun's install cache (11 GB) all sat on the root disk when it ran out on
    # 2026-10-30. Each tool creates its own directory, and a value the caller already has wins.
    # devbox/nvme-cache-cap.md records how each variable was proved and what caps them.
    export HF_HOME="${HF_HOME:-/mnt/nvme/${USER:-$(id -un)}/cache/huggingface}"
    export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/mnt/nvme/${USER:-$(id -un)}/cache/ms-playwright}"
    export MISE_CACHE_DIR="${MISE_CACHE_DIR:-/mnt/nvme/${USER:-$(id -un)}/cache/mise}"
    export PUPPETEER_CACHE_DIR="${PUPPETEER_CACHE_DIR:-/mnt/nvme/${USER:-$(id -un)}/cache/puppeteer}"
    export PIP_CACHE_DIR="${PIP_CACHE_DIR:-$_scratch/cache/pip}"
    # Only bun's install cache moves; its binaries and global link store stay in ~/.bun.
    export BUN_INSTALL_CACHE_DIR="${BUN_INSTALL_CACHE_DIR:-/mnt/nvme/${USER:-$(id -un)}/cache/bun}"
    # Scratch too. Anything honouring TMPDIR (Go's build tree, cargo, mktemp) otherwise writes
    # into /tmp or /var/tmp on the root disk, which every session shares: 31 GB of build trees
    # were sitting in /var/tmp with root at 95% on 2026-10-29 (dispatch://INFRA-6). Go reads
    # GOTMPDIR first and TMPDIR only as its fallback, so both are set. The directory is made and
    # tested for writability before anything points at it, and a value the caller already has
    # wins: an agent session's own per-session scratch (scripts/agent-session) and an explicitly
    # exported TMPDIR both keep their value. Empty tmp* dirs left here are pruned daily
    # (devbox/tmp-empty-prune, a step of devbox/box-cleanup).
    _nvme_tmp="$_scratch/tmp"
    if [ -z "${TMPDIR:-}" ] && mkdir -p "$_nvme_tmp" 2>/dev/null && [ -w "$_nvme_tmp" ]; then
        export TMPDIR="$_nvme_tmp"
    fi
    _nvme_gotmp="$_scratch/gotmp"
    if [ -z "${GOTMPDIR:-}" ] && mkdir -p "$_nvme_gotmp" 2>/dev/null && [ -w "$_nvme_gotmp" ]; then
        export GOTMPDIR="$_nvme_gotmp"
    fi
    unset _nvme_tmp _nvme_gotmp _scratch
fi

# YubiKey PC/SC: forward serve owns ~/.pcscd/pcscd.comm on machines with the marker dir (devbox: forward's pcsc channel to the laptop; oryx: forward's pcsc channel through forward-oryx).
if [ -d "${HOME}/.pcscd" ]; then
    export PCSCLITE_CSOCK_NAME="${HOME}/.pcscd/pcscd.comm"
fi

# Remote audio: forward serve owns $XDG_RUNTIME_DIR/forward/pulse.sock on serve-role
# machines (pulse channel to the laptop's pipewire-pulse). Explicit opt-in only —
# deliberately not PulseAudio's default path — so clients size buffers for a network
# round trip. When the channel is down, audio tools see a connection failure rather
# than "no audio system", which is the more honest error.
if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -e "${HOME}/.config/systemd/user/forward-serve.service" ]; then
    export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/forward/pulse.sock"
fi

# Agent secrets (AGENTC-393). The broker's address: every machine carries it (the CLI's secret
# commands need it; the helper socket below exists only where the helper is installed). A URL the
# caller chose wins; one a dotfiles load recorded follows broker.env (agent-secrets/broker-url.sh).
. "${DOTFILES_DIR}/agent-secrets/broker-url.sh"
# A host session gets its broker proofs from the agent-secrets helper over this socket
# (installers/agent-secrets.sh; the agent launchers register each session through
# scripts/agent-secrets-session). Agent boxes have a key dir instead: scripts/agentbox sets
# AGENT_SECRETS_KEY_DIR and never mounts this socket. Present only where the helper is installed,
# like PULSE_SERVER above; a value the caller already has wins.
if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -e "${HOME}/.config/systemd/user/agent-secrets-helper.service" ]; then
    export AGENT_SECRETS_HELPER_SOCK="${AGENT_SECRETS_HELPER_SOCK:-${XDG_RUNTIME_DIR}/agent-secrets/helper.sock}"
fi

# The team memory graph (sjawhar/ctx-memory). `ctx`, pinned in mise.toml, runs every command on
# the graph's server over the tailnet, which names the caller by its Tailscale login, so a shell
# needs no clone and no credential. A value the caller already has wins; agent boxes get the same
# from scripts/agentbox's session_env.
export CTX_SERVER="${CTX_SERVER:-http://ctx-memory.tail12ec1c.ts.net}"

# Google's metadata server through this host's relay, once installers/agent-identity.sh has pointed
# the machine's clients at it: GCE_METADATA_HOST (scripts, google-auth, Go), GCE_METADATA_ROOT
# (gcloud) and GCE_METADATA_IP (google-auth's probe), read from the environment.d file it writes for
# the systemd user units, so a login shell, a command sshd runs and a unit read one value. Only
# where that file exists; a value the caller already has wins (an agent box has its own relay,
# scripts/agentbox).
if [ -r "${HOME}/.config/environment.d/50-gce-metadata.conf" ]; then
    while IFS='=' read -r _gce_name _gce_value; do
        case "$_gce_name" in
            GCE_METADATA_HOST) export GCE_METADATA_HOST="${GCE_METADATA_HOST:-$_gce_value}" ;;
            GCE_METADATA_ROOT) export GCE_METADATA_ROOT="${GCE_METADATA_ROOT:-$_gce_value}" ;;
            GCE_METADATA_IP) export GCE_METADATA_IP="${GCE_METADATA_IP:-$_gce_value}" ;;
        esac
    done <"${HOME}/.config/environment.d/50-gce-metadata.conf"
    unset _gce_name _gce_value
fi


# ==============================================================================
# INTERACTIVE GUARD
# Everything below this point only runs for interactive shells
# ==============================================================================

[[ $- == *i* ]] || return 0

# Re-activate mise with hooks for interactive shells — ensures upgrades
# take effect without needing a new shell (--shims above handles non-interactive)
if [ -x "${DOTFILES_DIR}/bin/mise" ]; then
    eval "$("${DOTFILES_DIR}/bin/mise" activate "$DOTFILES_SHELL")"
elif command -v mise &>/dev/null; then
    eval "$(mise activate "$DOTFILES_SHELL")"
fi

# Mise activation registers a PROMPT_COMMAND hook that re-prepends its tool
# install dirs to PATH every prompt, which would shadow our shims (e.g. the
# gh wrapper that sets up GitHub App auth). Append our own hook so shims
# always end up first, regardless of what mise just did.
_ensure_dotfiles_shims_first() {
    local p _newpath="" _parts
    IFS=':' read -ra _parts <<< "$PATH"
    for p in "${_parts[@]}"; do
        [[ "$p" != "${DOTFILES_DIR}/shims" ]] && _newpath="${_newpath:+$_newpath:}$p"
    done
    export PATH="${DOTFILES_DIR}/shims:$_newpath"
}
_ensure_dotfiles_shims_first
PROMPT_COMMAND="${PROMPT_COMMAND:+$PROMPT_COMMAND$'\n'}_ensure_dotfiles_shims_first"

# ==============================================================================
# INTERACTIVE-ONLY SECTION
# Completions, prompts, aliases, functions - things that need a terminal
# ==============================================================================

# ------------------------------------------------------------------------------
# Completions
# ------------------------------------------------------------------------------

for completion in "${DOTFILES_DIR}/completions.d"/*."${DOTFILES_SHELL}"; do
    [ -f "$completion" ] && . "$completion" || true
done

# ------------------------------------------------------------------------------
# Starship prompt
# ------------------------------------------------------------------------------

export STARSHIP_CONFIG="${DOTFILES_DIR}/starship.toml"
if command -v starship &>/dev/null; then
    eval "$(starship init "$DOTFILES_SHELL")"
fi

# ------------------------------------------------------------------------------
# FZF (fuzzy finder)
# ------------------------------------------------------------------------------

if command -v fzf &>/dev/null; then
    eval "$(fzf --"$DOTFILES_SHELL")"
fi

# ------------------------------------------------------------------------------
# Zoxide (smart directory jumping)
# ------------------------------------------------------------------------------

if command -v zoxide &>/dev/null; then
    eval "$(zoxide init "$DOTFILES_SHELL")"
fi

# ------------------------------------------------------------------------------
# Modern CLI aliases
# ------------------------------------------------------------------------------

# eza (modern ls with colors and git status)
if command -v eza &>/dev/null; then
    alias ls='eza'
    alias ll='eza -l'
    alias la='eza -la'
    alias lt='eza --tree'
fi

# bat (cat with syntax highlighting)
if command -v bat &>/dev/null; then
    alias cat='bat --paging=never'
fi

# ------------------------------------------------------------------------------
# Python development (UV-based)
# ------------------------------------------------------------------------------

alias ulint='uv run ruff format && uv run ruff check --fix'
alias ucheck='uv run ruff format && uv run ruff check --fix && uv run basedpyright'

# ------------------------------------------------------------------------------
# Tmux session management (Harper Reed workflow)
# ------------------------------------------------------------------------------

# Attach to main session (creates if doesn't exist), like: mosh server -- tm
alias tm='tmux attach -t main || tmux new -s main'
alias s='secrets'

# ------------------------------------------------------------------------------
# AWS profile management
# ------------------------------------------------------------------------------

# AWS profile switcher with tab completion
aprof() {
    if [ -z "$1" ]; then
        echo "Current: ${AWS_PROFILE:-<not set>}"
        echo "Available profiles:"
        grep '^\[profile ' ~/.aws/config 2>/dev/null | sed 's/\[profile \(.*\)\]/  \1/'
        return
    fi
    export AWS_PROFILE="$1"
    echo "AWS_PROFILE=$AWS_PROFILE"
}

# Tab completion for aprof (bash and zsh)
if [ -n "${ZSH_VERSION:-}" ]; then
    _aprof_complete() {
        local profiles
        profiles=($(grep '^\[profile ' ~/.aws/config 2>/dev/null | sed 's/\[profile \(.*\)\]/\1/'))
        _describe 'AWS profile' profiles
    }
    compdef _aprof_complete aprof
else
    _aprof_complete() {
        local profiles
        profiles=$(grep '^\[profile ' ~/.aws/config 2>/dev/null | sed 's/\[profile \(.*\)\]/\1/')
        COMPREPLY=($(compgen -W "$profiles" -- "${COMP_WORDS[COMP_CWORD]}"))
    }
    complete -F _aprof_complete aprof
fi

# Copy text to system clipboard via OSC 52 (works through SSH + tmux)
osc-copy() {
    local seq
    seq=$(printf '\033]52;c;%s\a' "$(printf '%s' "$1" | base64)")
    [ -n "$TMUX" ] && seq=$(printf '\033Ptmux;\033%s\033\\' "$seq")
    printf '%s' "$seq" > /dev/tty
}

# AWS SSO login: device-code flow opens the pre-filled code on the laptop;
# any printed code is still OSC 52 copied as the tunnel-down fallback.
alog() {
    aws sso login --use-device-code "$@" 2>&1 | while IFS= read -r line; do
        printf '%s\n' "$line"
        if [[ "$line" =~ ([A-Z]{4}-[A-Z]{4}) ]]; then
            osc-copy "${BASH_REMATCH[1]}"
        fi
    done
}

# AWS sign-in pages open in the browser that holds the account's login
# (laptop/aws-signin): personal in Brave, the trajectorylabs sso-session in its
# Chrome profile. Without a display, aws runs unchanged.
aws() {
    "$DOTFILES_DIR/laptop/aws-signin" aws "$@"
}

# ------------------------------------------------------------------------------
# GNOME keyring / Secret Service unlock (headless boxes)
# ------------------------------------------------------------------------------

# On a headless SSH box PAM never receives a login password (public-key auth),
# so the Secret Service "login" keyring loads locked and keyring clients fail.
# This unlocks it with the password you type. It follows the unlock-keyring
# skill (plugins/sjawhar/skills/unlock-keyring/SKILL.md), which holds the
# failure modes: --unlock unlocks only a daemon it starts, so the stock units
# stop first, and a failed run needs that skill's recovery, not a bare retry.
unlock-keyring() {
    local pw locked
    # A machine without gnome-keyring has no login keyring to unlock (sami-rocqperf has never had
    # the package): say so instead of failing on units that do not exist.
    if ! command -v gnome-keyring-daemon >/dev/null 2>&1; then
        echo 'unlock-keyring: gnome-keyring is not installed on this machine, so there is no keyring to unlock' >&2
        return 1
    fi
    systemctl --user stop gnome-keyring-daemon.service gnome-keyring-daemon.socket || return
    read -rsp 'Keyring password: ' pw; echo
    printf '%s' "$pw" | gnome-keyring-daemon --unlock --components=pkcs11,secrets --daemonize >/dev/null
    unset pw
    locked=$(busctl --user get-property org.freedesktop.secrets \
        /org/freedesktop/secrets/collection/login org.freedesktop.Secret.Collection Locked)
    if [[ "$locked" == 'b false' ]]; then
        echo 'keyring unlocked'
    else
        echo "keyring still locked (Locked: ${locked:-unreadable}); follow the unlock-keyring skill's recovery" >&2
        return 1
    fi
}

# ------------------------------------------------------------------------------
# Environment file loading
# ------------------------------------------------------------------------------

# Load .env file (defaults to .env in current directory)
loadenv() {
    local envfile="${1:-.env}"
    if [ -f "$envfile" ]; then
        set -a
        source "$envfile"
        set +a
        echo "Loaded $envfile"
    else
        echo "File not found: $envfile" >&2
        return 1
    fi
}

# ------------------------------------------------------------------------------
# File concatenation utility
# ------------------------------------------------------------------------------

# Concatenate files with path headers and separators
# Usage: codecat [files/globs...] > output.txt
codecat() {
    local first=1
    for file in "$@"; do
        [ -f "$file" ] || continue
        [ "$first" -eq 1 ] || echo "---"
        first=0
        echo "# $file"
        cat "$file"
    done
}

# ------------------------------------------------------------------------------
# jj (Jujutsu) workspace utilities
# ------------------------------------------------------------------------------

# Refresh all jj workspaces (update-stale + status snapshot)
# With --rebase: also fetch and rebase each workspace onto a base branch
# Usage: jj-refresh [--rebase [BRANCH]]
jj-refresh() {
    local rebase=false base_branch="main" root_path ws path

    # Parse args
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --rebase)
                rebase=true; shift
                if [[ $# -gt 0 && "$1" != -* ]]; then
                    base_branch="$1"; shift
                fi
                ;;
            *) echo "Usage: jj-refresh [--rebase [BRANCH]]" >&2; return 1 ;;
        esac
    done

    # Get root workspace path
    root_path=$(jj workspace root 2>/dev/null) || return 1
    [ -f "$root_path/.jj/repo" ] && root_path="$(cd "$root_path/.jj" && realpath "$(cat repo)")" && root_path="${root_path%/.jj/repo}"

    # Fetch if rebasing
    if [ "$rebase" = true ]; then
        jj -R "$root_path" git fetch --remote origin --branch "$base_branch" || return 1
    fi

    # Process all workspaces. `default` has no recorded path (it is the root);
    # any other workspace whose path cannot be resolved is reported and skipped,
    # never silently refreshed as if it were the root.
    jj -R "$root_path" workspace list -T 'name ++ "\n"' --ignore-working-copy 2>/dev/null | while IFS= read -r ws; do
        if [ "$ws" = default ]; then
            path="$root_path"
        elif ! path=$(jj -R "$root_path" --ignore-working-copy workspace root --name "$ws" 2>&1); then
            echo "Skipping workspace $ws: ${path#Error: }" >&2
            continue
        fi
        echo "Refreshing workspace $path..."
        # Snapshot; recover only when jj itself says the working copy is stale.
        # Any other failure is shown, not swallowed.
        if ! err=$(jj -R "$path" st 2>&1 >/dev/null); then
            if [[ "$err" == *"working copy is stale"* ]]; then
                jj -R "$path" workspace update-stale >/dev/null
            else
                echo "$err" >&2
            fi
        fi
        if [ "$rebase" = true ]; then
            echo "  Rebasing onto $base_branch..."
            (cd "$path" && jj rebase -d "$base_branch")
        fi
    done
}

# Sync a bookmark from upstream to origin and push tags
jj-sync-upstream() {
    local bookmark="$1"

    # Verify upstream remote exists
    jj git remote list 2>/dev/null | grep -q '^upstream ' || {
        echo "Error: no 'upstream' remote configured" >&2
        return 1
    }

    # Auto-detect bookmark: explicit arg > dev@upstream > main
    if [ -z "$bookmark" ]; then
        if jj log -r 'dev@upstream' --no-graph --limit 1 &>/dev/null; then
            bookmark="dev"
        else
            bookmark="main"
        fi
    fi

    jj git fetch --all-remotes || return 1
    jj bookmark set "$bookmark" --to "${bookmark}@upstream" || return 1
    jj git push --bookmark "$bookmark" || return 1
    git push --tags
}

# ------------------------------------------------------------------------------
# Security: idle shell timeout (skip inside tmux)
# ------------------------------------------------------------------------------

if [ -n "${SSH_CONNECTION:-}" ] && [ -z "${TMUX:-}" ]; then
    TMOUT=900
fi

# ------------------------------------------------------------------------------
# Security: reboot-required notification
# ------------------------------------------------------------------------------

if [ -f /var/run/reboot-required ]; then
    printf '\033[1;33m*** System restart required ***\033[0m\n'
    if [ -f /var/run/reboot-required.pkgs ]; then
        cat /var/run/reboot-required.pkgs | sed 's/^/    /'
    fi
fi

# ------------------------------------------------------------------------------
# Kubernetes pod monitoring
# ------------------------------------------------------------------------------

# Start ephemeral storage monitor (for k8s pods)
# Script handles single-instance via PID file
if [ -d /var/run/secrets/kubernetes.io/serviceaccount ]; then
    if [ -n "${DOTFILES_DIR:-}" ] && [ -x "${DOTFILES_DIR}/scripts/ephemeral-monitor" ]; then
        nohup "${DOTFILES_DIR}/scripts/ephemeral-monitor" >/dev/null 2>&1 &
        disown 2>/dev/null || true
    fi
fi

# ------------------------------------------------------------------------------
# PATH: shims first, after every other prompt hook
# ------------------------------------------------------------------------------

# `starship init bash` ASSIGNS PROMPT_COMMAND rather than appending to it, so it
# discards both mise's hook and the _ensure_dotfiles_shims_first registered above
# it. Measured 2026-10-29: `PROMPT_COMMAND=_mine; eval "$(starship init bash)"`
# leaves PROMPT_COMMAND="starship_precmd", and a live agent pane read
# "starship_precmd;__zoxide_hook" with neither hook in it. The symptom is a
# session started from such a pane whose PATH finds mise's omp install dir before
# ~/.dotfiles/shims: it then runs omp with no config overlay (no model roles, so
# AskGate refuses its Dispatch writes) and no GIT_CONFIG_* (so a push goes as the
# user instead of the repo's GitHub App). Two agent sessions were in that state on
# 2026-10-29. Re-register the hook here, last, so nothing after it can drop it.
if [[ $- == *i* ]] && declare -F _ensure_dotfiles_shims_first >/dev/null; then
    case "${PROMPT_COMMAND:-}" in
    *_ensure_dotfiles_shims_first*) ;;
    *) PROMPT_COMMAND="${PROMPT_COMMAND:+$PROMPT_COMMAND$'\n'}_ensure_dotfiles_shims_first" ;;
    esac
    _ensure_dotfiles_shims_first
fi
