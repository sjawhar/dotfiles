DOTFILES_DIR="${DOTFILES_DIR:-${HOME}/.dotfiles}"

if [ -n "${ZSH_VERSION:-}" ]; then
    DOTFILES_SHELL="zsh"
else
    DOTFILES_SHELL="bash"
fi

if [ -f "${DOTFILES_DIR}/dockerfunc" ]; then
    source "${DOTFILES_DIR}/dockerfunc"
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

export MISE_DATA_DIR="${HOME}/.mise"
unset MISE_TRUSTED_CONFIG_PATHS

if [ -x "${DOTFILES_DIR}/bin/mise" ]; then
    eval "$("${DOTFILES_DIR}/bin/mise" activate --shims "$DOTFILES_SHELL")"
elif command -v mise &>/dev/null; then
    eval "$(mise activate --shims "$DOTFILES_SHELL")"
fi

export TMUX_TMPDIR="${HOME}/.tmux/sockets"
[ -d "$TMUX_TMPDIR" ] || mkdir -p "$TMUX_TMPDIR"

export NPM_CONFIG_PREFIX="${HOME}/.npm-global"
export PATH="${NPM_CONFIG_PREFIX}/bin:$PATH"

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

[ ! -f "${HOME}/.cargo/env" ] || . "${HOME}/.cargo/env"

. "${DOTFILES_DIR}/scripts/overlay-env.sh"

export JJ_CONFIG="${HOME}/.config/jj/config.toml:${DOTFILES_DIR}/.jjconfig.toml"
if _jj_overlay="$(dotfiles_overlay_file jj/config.toml)"; then
    JJ_CONFIG="${JJ_CONFIG}:${_jj_overlay}"
elif [[ $- == *i* ]]; then
    dotfiles_overlay_missing "jj's config for the work identity"
fi
unset _jj_overlay

export DD_TOKEN_STORAGE=file

export BROWSER="${DOTFILES_DIR}/shims/xdg-open"


export CLAUDE_CONFIG_DIR="${CLAUDE_CONFIG_DIR:-${DOTFILES_DIR}/.claude}"
export CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1
export ANTHROPIC_1M_CONTEXT=true

export PLAYWRIGHT_SKIP_BROWSER_GC=1

if [ -d "/mnt/nvme/${USER:-$(id -un)}" ]; then
    _scratch="/mnt/nvme/${USER:-$(id -un)}"
    [ -d "/mnt/scratch/${USER:-$(id -un)}" ] && _scratch="/mnt/scratch/${USER:-$(id -un)}"
    export UV_CACHE_DIR="${UV_CACHE_DIR:-$_scratch/cache/uv}"
    case "$UV_CACHE_DIR" in /mnt/scratch/*) export UV_LINK_MODE="${UV_LINK_MODE:-copy}" ;; esac
    export GOMODCACHE="${GOMODCACHE:-/mnt/nvme/${USER:-$(id -un)}/gomodcache}"
    export GOCACHE="${GOCACHE:-$_scratch/gocache}"
    export HF_HOME="${HF_HOME:-/mnt/nvme/${USER:-$(id -un)}/cache/huggingface}"
    export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/mnt/nvme/${USER:-$(id -un)}/cache/ms-playwright}"
    export MISE_CACHE_DIR="${MISE_CACHE_DIR:-/mnt/nvme/${USER:-$(id -un)}/cache/mise}"
    export PUPPETEER_CACHE_DIR="${PUPPETEER_CACHE_DIR:-/mnt/nvme/${USER:-$(id -un)}/cache/puppeteer}"
    export PIP_CACHE_DIR="${PIP_CACHE_DIR:-$_scratch/cache/pip}"
    export BUN_INSTALL_CACHE_DIR="${BUN_INSTALL_CACHE_DIR:-/mnt/nvme/${USER:-$(id -un)}/cache/bun}"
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

if [ -d "${HOME}/.pcscd" ]; then
    export PCSCLITE_CSOCK_NAME="${HOME}/.pcscd/pcscd.comm"
fi

if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -e "${HOME}/.config/systemd/user/forward-serve.service" ]; then
    export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/forward/pulse.sock"
fi

. "${DOTFILES_DIR}/agent-secrets/broker-url.sh" || true
if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -e "${HOME}/.config/systemd/user/agent-secrets-helper.service" ]; then
    export AGENT_SECRETS_HELPER_SOCK="${AGENT_SECRETS_HELPER_SOCK:-${XDG_RUNTIME_DIR}/agent-secrets/helper.sock}"
fi

[ -n "${CTX_SERVER:-}" ] || CTX_SERVER="$(dotfiles_overlay_value CTX_SERVER)" || unset CTX_SERVER
[ -z "${CTX_SERVER:-}" ] || export CTX_SERVER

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


[[ $- == *i* ]] || return 0

if [ -x "${DOTFILES_DIR}/bin/mise" ]; then
    eval "$("${DOTFILES_DIR}/bin/mise" activate "$DOTFILES_SHELL")"
elif command -v mise &>/dev/null; then
    eval "$(mise activate "$DOTFILES_SHELL")"
fi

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

for completion in "${DOTFILES_DIR}/completions.d"/*."${DOTFILES_SHELL}"; do
    [ -f "$completion" ] && . "$completion" || true
done

export STARSHIP_CONFIG="${DOTFILES_DIR}/starship.toml"
if command -v starship &>/dev/null; then
    eval "$(starship init "$DOTFILES_SHELL")"
fi

if command -v fzf &>/dev/null; then
    eval "$(fzf --"$DOTFILES_SHELL")"
fi

if command -v zoxide &>/dev/null; then
    eval "$(zoxide init "$DOTFILES_SHELL")"
fi

if command -v eza &>/dev/null; then
    alias ls='eza'
    alias ll='eza -l'
    alias la='eza -la'
    alias lt='eza --tree'
fi

if command -v bat &>/dev/null; then
    alias cat='bat --paging=never'
fi

alias ulint='uv run ruff format && uv run ruff check --fix'
alias ucheck='uv run ruff format && uv run ruff check --fix && uv run basedpyright'

alias tm='tmux attach -t main || tmux new -s main'
alias s='secrets'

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

osc-copy() {
    local seq
    seq=$(printf '\033]52;c;%s\a' "$(printf '%s' "$1" | base64)")
    [ -n "$TMUX" ] && seq=$(printf '\033Ptmux;\033%s\033\\' "$seq")
    printf '%s' "$seq" > /dev/tty
}

alog() {
    aws sso login --use-device-code "$@" 2>&1 | while IFS= read -r line; do
        printf '%s\n' "$line"
        if [[ "$line" =~ ([A-Z]{4}-[A-Z]{4}) ]]; then
            osc-copy "${BASH_REMATCH[1]}"
        fi
    done
}

aws() {
    "$DOTFILES_DIR/laptop/aws-signin" aws "$@"
}

unlock-keyring() {
    local pw locked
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

jj-refresh() {
    local rebase=false base_branch="main" root_path ws path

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

    root_path=$(jj workspace root 2>/dev/null) || return 1
    [ -f "$root_path/.jj/repo" ] && root_path="$(cd "$root_path/.jj" && realpath "$(cat repo)")" && root_path="${root_path%/.jj/repo}"

    if [ "$rebase" = true ]; then
        jj -R "$root_path" git fetch --remote origin --branch "$base_branch" || return 1
    fi

    jj -R "$root_path" workspace list -T 'name ++ "\n"' --ignore-working-copy 2>/dev/null | while IFS= read -r ws; do
        if [ "$ws" = default ]; then
            path="$root_path"
        elif ! path=$(jj -R "$root_path" --ignore-working-copy workspace root --name "$ws" 2>&1); then
            echo "Skipping workspace $ws: ${path#Error: }" >&2
            continue
        fi
        echo "Refreshing workspace $path..."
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

jj-sync-upstream() {
    local bookmark="$1"

    jj git remote list 2>/dev/null | grep -q '^upstream ' || {
        echo "Error: no 'upstream' remote configured" >&2
        return 1
    }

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

if [ -n "${SSH_CONNECTION:-}" ] && [ -z "${TMUX:-}" ]; then
    TMOUT=900
fi

if [ -f /var/run/reboot-required ]; then
    printf '\033[1;33m*** System restart required ***\033[0m\n'
    if [ -f /var/run/reboot-required.pkgs ]; then
        cat /var/run/reboot-required.pkgs | sed 's/^/    /'
    fi
fi

if [ -d /var/run/secrets/kubernetes.io/serviceaccount ]; then
    if [ -n "${DOTFILES_DIR:-}" ] && [ -x "${DOTFILES_DIR}/scripts/ephemeral-monitor" ]; then
        nohup "${DOTFILES_DIR}/scripts/ephemeral-monitor" >/dev/null 2>&1 &
        disown 2>/dev/null || true
    fi
fi

if [[ $- == *i* ]] && declare -F _ensure_dotfiles_shims_first >/dev/null; then
    case "${PROMPT_COMMAND:-}" in
    *_ensure_dotfiles_shims_first*) ;;
    *) PROMPT_COMMAND="${PROMPT_COMMAND:+$PROMPT_COMMAND$'\n'}_ensure_dotfiles_shims_first" ;;
    esac
    _ensure_dotfiles_shims_first
fi
