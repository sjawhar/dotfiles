#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SKIP_MISE=false
for arg in "$@"; do
    case $arg in
        --skip-mise) SKIP_MISE=true ;;
        # What an update runs (dotfiles-sync's and dotfiles-follow's tools step): the ceiling below, nothing else.
        --config-only) CONFIG_ONLY=true ;;
    esac
done
# mise's own release archive, installed only when its SHA-256 is the one pinned here. The sums are
# the release's SHASUMS256.txt lines for the four .tar.gz files. To move the pin, change MISE_VERSION
# and copy them from https://github.com/jdx/mise/releases/download/<version>/SHASUMS256.txt.
MISE_VERSION=v2026.10.11
MISE_SHA256_LINUX_X64=a7d0aad3d6782d42675fe0a2732b39bfc356f6cf2b554437f84c597814a2fd85
MISE_SHA256_LINUX_ARM64=7534d514495449e267997410583833080ed0b99a0053f3b26a10691794a597b5
MISE_SHA256_MACOS_X64=6eaffe02521c700b420ba6930dfbc528951f27c1c9896c827ab6aab7248c75f1
MISE_SHA256_MACOS_ARM64=64592e2978459d91b9dc690352c97d59a8c2b327f586fd201468fa56afe66311
install_mise() (
    rc=0 tmp="" part="" bin="${DOTFILES_DIR}/bin"
    trap 'rc=$?; rm -rf ${tmp:+"$tmp"} ${part:+"$part"}; [ "$rc" = 0 ] || echo "mise.sh: installed nothing" >&2' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    case "$(uname -s)" in
        Linux) os=linux ;;
        Darwin) os=macos ;;
        *) echo "mise.sh: no pinned mise release for the OS $(uname -s)" >&2; exit 1 ;;
    esac
    case "$(uname -m)" in
        x86_64 | amd64) arch=x64 ;;
        aarch64 | arm64) arch=arm64 ;;
        *) echo "mise.sh: no pinned mise release for the architecture $(uname -m)" >&2; exit 1 ;;
    esac
    case "$os-$arch" in
        linux-x64) expected=$MISE_SHA256_LINUX_X64 ;;
        linux-arm64) expected=$MISE_SHA256_LINUX_ARM64 ;;
        macos-x64) expected=$MISE_SHA256_MACOS_X64 ;;
        macos-arm64) expected=$MISE_SHA256_MACOS_ARM64 ;;
    esac
    if [[ -L $bin/mise || (-e $bin/mise && ! -f $bin/mise) ]]; then
        echo "mise.sh: $bin/mise is not a regular file; move it aside, then run this again" >&2
        exit 1
    fi
    asset="mise-${MISE_VERSION}-${os}-${arch}.tar.gz"
    url="https://github.com/jdx/mise/releases/download/${MISE_VERSION}/${asset}"
    tmp="$(mktemp -d)" || exit 1
    if ! curl -fsSL --retry 3 -o "$tmp/$asset" "$url"; then
        echo "mise.sh: could not download $url" >&2
        exit 1
    fi
    if command -v sha256sum &>/dev/null; then
        actual="$(sha256sum "$tmp/$asset")" || actual=""
    else
        actual="$(shasum -a 256 "$tmp/$asset")" || actual=""
    fi
    actual="${actual%% *}"
    if [[ "$actual" != "$expected" ]]; then
        echo "mise.sh: SHA-256 of $asset is $actual, expected $expected" >&2
        exit 1
    fi
    # A temporary file beside bin/mise, renamed over it: an interrupted install leaves no partial
    # bin/mise that a later run would take for an installed one.
    mkdir -p "$bin" || exit 1
    part="$(mktemp "$bin/.mise.XXXXXX")" || exit 1
    if ! tar -xzOf "$tmp/$asset" mise/bin/mise >"$part" || [[ ! -s "$part" ]]; then
        echo "mise.sh: $asset holds no mise/bin/mise" >&2
        exit 1
    fi
    chmod 755 "$part" || exit 1
    mv -f "$part" "$bin/mise" || exit 1
    echo "mise.sh: installed mise ${MISE_VERSION} from $asset (SHA-256 checked) at $bin/mise"
)
if [ "${CONFIG_ONLY:-false}" != true ]; then
    ensure_command mise install_mise
    mkdir -p ~/.config/mise
    ensure_link "${DOTFILES_DIR}/mise.toml" ~/.config/mise/config.toml
fi

# A command that a test runs with a HOME of its own still finds this home's
# ~/.config/mise/config.toml when its working directory is under this home: mise looks for
# project config in each parent directory, and loads that file as a project config that is not
# trusted there, so every mise shim exits 1. A ceiling at this home ends that search below it.
# mise still loads the file as the global config. It reads ~/.miserc.toml, without trust, from
# any directory under this home when the caller's HOME is outside this home. mise compares the
# ceiling with the working directory's real path, so the ceiling is this home's real path.
miserc_marker="# Written by installers/mise.sh in the dotfiles. Delete this line to keep your own edits."
write_miserc_ceiling() {
    local file="$HOME/.miserc.toml" home want first=""
    home="$(cd "$HOME" && pwd -P)"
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
# install.sh sources this file, so --config-only returns there and exits elsewhere.
[ "${CONFIG_ONLY:-false}" != true ] || return 0 2>/dev/null || exit 0

mkdir -p ~/.config/environment.d
ensure_link "${DOTFILES_DIR}/mise/mise.conf" ~/.config/environment.d/mise.conf
if command -v systemctl &>/dev/null && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    systemctl --user set-environment MISE_DATA_DIR="${HOME}/.mise" \
        || echo "WARNING: no reachable systemd --user manager; MISE_DATA_DIR applies at next login" >&2
fi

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

_mise_activate="$(mise activate bash)"
eval "$_mise_activate"
