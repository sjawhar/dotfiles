#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SKIP_MISE=false
for arg in "$@"; do
    case $arg in
        --skip-mise) SKIP_MISE=true ;;
    esac
done

mkdir -p ~/.config/mise
ensure_link "${DOTFILES_DIR}/mise.toml" ~/.config/mise/config.toml

# A command that a test runs with a HOME of its own still finds this home's
# ~/.config/mise/config.toml when its working directory is under this home: mise looks for
# project config in each parent directory, and loads that file as a project config that is not
# trusted there, so every mise shim exits 1. A ceiling at this home ends that search below it.
# mise still loads the file as the global config. It reads ~/.miserc.toml, without trust, from
# any directory under this home when the caller's HOME is outside this home. mise compares the
# ceiling with the working directory's real path, so the ceiling is this home's real path.
miserc_marker="# Written by installers/mise.sh in the dotfiles. Delete this line to keep your own edits."
write_miserc_ceiling() {
    local file="$HOME/.miserc.toml" home="" want first=""
    [[ "$HOME" != /?* ]] || home="$(cd "$HOME" && pwd -P)" || home=""
    if [[ "$home" != /?* || "$HOME$home" == *[\'$'\n']* ]]; then
        echo "WARNING: mise.sh: HOME ($HOME) is not an absolute path to a directory without a quote; $file is left alone" >&2
        return 0
    fi
    want="$miserc_marker"$'\n'"ceiling_paths = ['$home']"
    if [[ -e $file || -L $file ]]; then
        { IFS= read -r first <"$file"; } 2>/dev/null || true
        if [[ "$first" != "$miserc_marker" ]]; then
            echo "WARNING: mise.sh: $file was not written here, so it is left as it is; add by hand:" >&2
            echo "    ceiling_paths = ['$home']" >&2
            return 0
        fi
        [[ "$(<"$file")" != "$want" ]] || return 0
    fi
    local tmp
    tmp="$(mktemp "$file.XXXXXX")"
    printf '%s\n' "$want" >"$tmp"
    mv "$tmp" "$file"
    echo "mise.sh: wrote $file"
}
write_miserc_ceiling

mkdir -p ~/.config/environment.d
ensure_link "${DOTFILES_DIR}/mise/mise.conf" ~/.config/environment.d/mise.conf
if command -v systemctl &>/dev/null && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    systemctl --user set-environment MISE_DATA_DIR="${HOME}/.mise" \
        || echo "WARNING: no reachable systemd --user manager; MISE_DATA_DIR applies at next login" >&2
fi

MISE_VERSION=v2026.10.11
ensure_command mise "curl -fsSL https://mise.run | MISE_VERSION=${MISE_VERSION} MISE_INSTALL_PATH=\"${DOTFILES_DIR}/bin/mise\" sh"

export MISE_DATA_DIR="${MISE_DATA_DIR:-$HOME/.mise}"
[[ "$MISE_DATA_DIR" = /* ]] || MISE_DATA_DIR="$PWD/$MISE_DATA_DIR"

if [ "$SKIP_MISE" = true ]; then
    echo "Skipping mise install (--skip-mise)"
else
    echo "Installing tools via mise..."
    mkdir -p "$MISE_DATA_DIR" 2>/dev/null || true
    # shellcheck disable=SC2016
    _mise_install='rc=0; mise install || rc=$?; [ "$rc" != 75 ] || rc=1; exit "$rc"'
    for _ in {1..3}; do
        _mise_rc=0
        if [ -n "${DOTFILES_INSTALL_LOCK_HELD:-}" ]; then
            bash -c "$_mise_install" || _mise_rc=$?
        elif ! command -v flock &>/dev/null; then
            DOTFILES_INSTALL_LOCK_HELD=1 bash -c "$_mise_install" || _mise_rc=$?
        else
            DOTFILES_INSTALL_LOCK_HELD=1 flock -w 600 -E 75 "$MISE_DATA_DIR/.dotfiles-install.lock" \
                bash -c "$_mise_install" || _mise_rc=$?
        fi
        [ "$_mise_rc" != 0 ] || break
        if [ "$_mise_rc" = 75 ]; then
            echo "Another install held $MISE_DATA_DIR/.dotfiles-install.lock for 600 s; mise install did not start." >&2
        else
            echo "Some tools failed to install (may be rate-limited). Run 'mise install' later."
        fi
        sleep 1
    done
fi

eval "$(mise activate bash)"
