#!/bin/bash
#     https remotes, and runs the private-names hook that private-names.gitconfig configures. A run
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

GIT_LINE=2.56
GIT_PPA_KEY_FINGERPRINT=F911AB184317630C59970973E363C90F8F1B6217
GIT_USER_VERSION=2.56.1

git_installed_version() {
    local state
    state="$(dpkg-query -W -f='${db:Status-Status} ${Version}' git 2>/dev/null || true)"
    if [[ "$state" == "installed "* ]]; then
        printf '%s\n' "${state#installed }"
    fi
}

git_ppa_key_is_pinned() {
    local home fingerprints
    home="$(mktemp -d)" || return 1
    fingerprints="$(gpg --homedir "$home" --batch --no-autostart --with-colons --show-keys -- "$1" 2>/dev/null |
        awk -F: '$1 == "pub" { primary = 1; next } primary && $1 == "fpr" { print $10; primary = 0 }')" || fingerprints=""
    rm -rf -- "$home"
    [[ "$fingerprints" == "$GIT_PPA_KEY_FINGERPRINT" ]]
}

git_ppa() {
    local root="${INSTALL_ROOT:-}" codename installed candidate key existing text version
    local keyring=/etc/apt/keyrings/git-core-ppa.asc
    local sources="$root/etc/apt/sources.list.d/git-core-ppa.sources"
    local preferences="$root/etc/apt/preferences.d/git-core-ppa.pref"
    local floor="1:$GIT_LINE~" ceiling="1:${GIT_LINE%%.*}.$((${GIT_LINE#*.} + 1))~"

    # shellcheck source=/dev/null
    codename="$(. "$root/etc/os-release" &&
        if [[ "$ID" == ubuntu ]]; then
            echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}"
        elif [[ " ${ID_LIKE:-} " == *" ubuntu "* ]]; then
            echo "${UBUNTU_CODENAME:-}"
        fi)" || codename=""
    if [[ -z "$codename" ]]; then
        echo "git.sh: ppa:git-core/ppa is for Ubuntu, and $root/etc/os-release is neither Ubuntu's nor one built on it; changed nothing" >&2
        return 1
    fi
    installed="$(git_installed_version)"
    if [[ -n "$installed" ]] && dpkg --compare-versions "$installed" ge "$ceiling"; then
        echo "git.sh: git $installed is installed, newer than $GIT_LINE, the release shims/git reads as; this never downgrades, so it changed nothing (move GIT_LINE and shims/git's tables together)" >&2
        return 1
    fi

    existing="$({
        grep -lsE '^[[:space:]]*deb[[:space:]].*ppa\.launchpad(content)?\.net/git-core/ppa' -- \
            "$root/etc/apt/sources.list" "$root"/etc/apt/sources.list.d/*.list || true
        grep -lsE '^[[:space:]]*URIs:.*ppa\.launchpad(content)?\.net/git-core/ppa' -- "$root"/etc/apt/sources.list.d/*.sources
    } | grep -vxF -- "$sources" || true)"
    if [[ -n "$existing" ]]; then
        echo "git.sh: apt reads ppa:git-core/ppa from ${existing//$'\n'/, } already; added no second entry"
    else
        if [[ ! -s "$root$keyring" ]] || ! git_ppa_key_is_pinned "$root$keyring"; then
            command -v gpg >/dev/null || { echo "git.sh: gpg checks the PPA's signing key, and there is none" >&2; return 1; }
            key="$(curl -fsSL --retry 3 "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x$GIT_PPA_KEY_FINGERPRINT")" || return 1
            if ! git_ppa_key_is_pinned <(printf '%s\n' "$key"); then
                echo "git.sh: keyserver.ubuntu.com did not return the one key $GIT_PPA_KEY_FINGERPRINT; changed nothing" >&2
                return 1
            fi
            write_root_file "$root$keyring" 0644 "$key" || return 1
        fi
        text="# Written by installers/git.sh: git from ppa:git-core/ppa, signed by the key in $keyring.
Types: deb
URIs: https://ppa.launchpadcontent.net/git-core/ppa/ubuntu
Suites: $codename
Components: main
Signed-By: $keyring"
        if [[ ! -f "$sources" || "$(<"$sources")" != "$text" ]]; then
            write_root_file "$sources" 0644 "$text" || return 1
        fi
    fi
    text="# Written by installers/git.sh: git from ppa:git-core/ppa at $GIT_LINE, the release shims/git reads as.
# To move it, change GIT_LINE in installers/git.sh and shims/git's tables together, and run it again.
Package: src:git
Pin: version 1:$GIT_LINE.*
Pin-Priority: 990

Package: src:git
Pin: release o=LP-PPA-git-core
Pin-Priority: -1"
    if [[ ! -f "$preferences" || "$(<"$preferences")" != "$text" ]]; then
        write_root_file "$preferences" 0644 "$text" || return 1
    fi

    if [[ -n "$installed" ]] && dpkg --compare-versions "$installed" ge "$floor"; then
        echo "git.sh: git $installed is at $GIT_LINE already"
    else
        sudo apt-get update -qq || return 1
        candidate="$(apt-cache policy git | awk '$1 == "Candidate:" { print $2 }')" || return 1
        if [[ -z "$candidate" ]] || ! dpkg --compare-versions "$candidate" ge "$floor" ||
            ! dpkg --compare-versions "$candidate" lt "$ceiling"; then
            echo "git.sh: apt offers git ${candidate:-(none)}, not $GIT_LINE: ppa:git-core/ppa has moved past $GIT_LINE, or apt cannot read it (apt-cache policy git); move GIT_LINE and shims/git's tables together" >&2
            return 1
        fi
        sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y "git=$candidate" "git-man=$candidate" || return 1
        installed="$(git_installed_version)"
        if [[ "$installed" != "$candidate" ]]; then
            echo "git.sh: after apt-get install, git is ${installed:-not installed}, not $candidate" >&2
            return 1
        fi
        echo "git.sh: installed git $installed from ppa:git-core/ppa"
    fi
    version="$("$root/usr/bin/git" --version)" || return 1
    git_unlink_user_build || return 1
    echo "git.sh: $version (package git $installed)"
}

git_user_data() {
    printf '%s\n' "${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-git"
}

git_user_linked_release() {
    local target release
    target="$(readlink -- "$DOTFILES_DIR/bin/git" 2>/dev/null)" || return 0
    [[ "$target" == */dotfiles-git/installs/conda-git/*/bin/git ]] || return 0
    release="${target%/bin/git}" release="${release##*/}"
    if [[ "$("$target" --version 2>/dev/null)" == "git version $release" ]]; then
        printf '%s\n' "$release"
    fi
}

git_user() {
    local data link="$DOTFILES_DIR/bin/git" mise want="" have prefix version=""
    data="$(git_user_data)"
    echo "git.sh: sudo -n true failed (sudo would ask for a password, or cannot run), so git $GIT_LINE comes from conda-forge through mise for this user, not from ppa:git-core/ppa"
    if ! mise="$(command -v mise)"; then
        echo "git.sh: mise installs conda-forge's git, and there is no mise on PATH (installers/mise.sh installs it); linked nothing" >&2
        return 1
    fi
    have="$(git_user_linked_release)"
    if [[ "$have" != "$GIT_LINE".* ]] || ! dpkg --compare-versions "$have" ge "$GIT_USER_VERSION"; then
        have=""
    fi
    want="$(cd -- "$DOTFILES_DIR" && MISE_DATA_DIR="$data" "$mise" latest "conda:git@$GIT_LINE")" || want=""
    if [[ "$want" != "$GIT_LINE".* ]] || ! dpkg --compare-versions "$want" ge "$GIT_USER_VERSION"; then
        if [[ -z "$have" ]]; then
            echo "git.sh: mise names \"$want\" as conda-forge's newest git $GIT_LINE, not $GIT_USER_VERSION or a later $GIT_LINE release; linked nothing" >&2
            return 1
        fi
        echo "git.sh: mise names \"$want\" as conda-forge's newest git $GIT_LINE, not $GIT_USER_VERSION or a later $GIT_LINE release; kept the linked git $have" >&2
    elif [[ -n "$have" ]] && dpkg --compare-versions "$have" ge "$want"; then
        if [[ "$have" != "$want" ]]; then
            echo "git.sh: mise names git $want, older than the linked git $have; kept $have"
        fi
    else
        have=""
    fi
    if [[ -n "$have" ]]; then
        echo "git.sh: git version $have (conda-forge's build, linked as $link)"
        return 0
    fi
    if prefix="$(cd -- "$DOTFILES_DIR" && MISE_DATA_DIR="$data" "$mise" where "conda:git@$want" 2>/dev/null)"; then
        version="$("$prefix/bin/git" --version 2>/dev/null)" || version=""
    fi
    if [[ "$version" != "git version $want" ]]; then
        (cd -- "$DOTFILES_DIR" && MISE_DATA_DIR="$data" "$mise" install --force "conda:git@$want") || return 1
        prefix="$(cd -- "$DOTFILES_DIR" && MISE_DATA_DIR="$data" "$mise" where "conda:git@$want")" || return 1
        version="$("$prefix/bin/git" --version)" || return 1
    fi
    if [[ "$version" != "git version $want" ]]; then
        echo "git.sh: $prefix/bin/git says \"$version\", not git version $want; linked nothing" >&2
        return 1
    fi
    mkdir -p -- "${link%/*}"
    ensure_link "$prefix/bin/git" "$link" || return 1
    echo "git.sh: $version (conda-forge's build, linked as $link)"
}

git_unlink_user_build() {
    local link="$DOTFILES_DIR/bin/git"
    if [[ -L "$link" && "$(readlink -- "$link")" == */dotfiles-git/installs/conda-git/*/bin/git ]]; then
        rm -f -- "$link" || return 1
        echo "git.sh: removed $link, the link to conda-forge's build, so the shell runs the package's git"
    fi
}

git_install() {
    local installed
    installed="$(git_installed_version)"
    if { [[ -z "$installed" ]] || dpkg --compare-versions "$installed" lt "1:$GIT_LINE~"; } &&
        ! sudo -n true 2>/dev/null; then
        git_user
    else
        git_ppa
    fi
}

if command -v apt-get &>/dev/null; then
    git_install
fi
