#!/bin/bash
# git from the Ubuntu Git Maintainers' PPA (ppa:git-core/ppa, "Git stable releases") at one feature
# release, GIT_LINE. Ubuntu 24.04 ships git 2.43, and theorem-labs/agent-infra's bench tests need
# 2.45 or later. shims/git reads git's global options, builtin commands and aliases as one release
# does (its tables name it), and a global option or alias form it does not know takes a call past
# its checks. So every machine runs GIT_LINE: move it and shims/git's tables together, and run
# shims/tests/test_shim_global_options.py, which compares the shim with the git installed.
#
#   - The PPA's signing key comes from keyserver.ubuntu.com and is kept only when it is one key whose
#     fingerprint is GIT_PPA_KEY_FINGERPRINT, the PPA's signing_key_fingerprint on Launchpad
#     (https://api.launchpad.net/1.0/~git-core/+archive/ubuntu/ppa). The source names that keyring
#     alone (Signed-By).
#   - A machine whose apt sources name the PPA already (an add-apt-repository entry: a `deb` line, or
#     a deb822 stanza's URIs) keeps that entry and gets no second one: two entries with different
#     Signed-By values fail every apt-get update.
#   - /etc/apt/preferences.d/git-core-ppa.pref gives every binary of source package git at GIT_LINE
#     priority 990, above Ubuntu's 500 and never a downgrade, and every other version the PPA has -1,
#     so `apt-get upgrade` takes GIT_LINE's point releases and never moves git past GIT_LINE.
#   - A git at GIT_LINE stays as it is. An older one, or none, becomes the PPA's GIT_LINE build. A
#     newer one fails the install and changes nothing: this never downgrades (no --allow-downgrades).
#     Once the PPA has moved past GIT_LINE it has no GIT_LINE build, and a machine below GIT_LINE
#     fails until GIT_LINE moves.
#   - Where sudo cannot run without a password (`sudo -n true` fails, as on Sami's laptop), an older
#     git, or none, gets conda-forge's build of GIT_LINE instead, and that path asks for no password:
#     the newest release of GIT_LINE that mise names (`mise latest conda:git@GIT_LINE`), never one
#     below GIT_USER_VERSION nor one older than the build bin/git links to already. mise's conda
#     backend gives versions no release date, so mise.toml's 14-day minimum_release_age does not hold
#     it back: a run takes a GIT_LINE release once conda-forge publishes it. As the PPA's pin takes
#     GIT_LINE's point releases, a rerun takes a newer conda-forge point release, so rerun this to get
#     a git security fix there; it does not refresh a build of the same version, and between runs the
#     build and the libraries it carries (libcurl, openssl) do not change. When mise cannot name a
#     release, a run keeps the linked build and says so. mise checks each package's sha256 against
#     conda-forge's repodata; nothing pins a digest. mise's conda backend installs it into a data
#     directory of its own (MISE_DATA_DIR), so it is no tool of the machine's mise configuration and
#     none of the programs the build carries besides git (perl, openssl, curl) reaches PATH, and the
#     checkout's bin/, which .bashrc puts on PATH right after shims/, gets the link bin/git to it, the
#     git shims/git then runs. /usr/bin/git stays as it is. Measured on the laptop on 2026-12-21: mise
#     2026.10.8 installs it in 2.5 s, git run through such a link finds its own exec-path, reaches
#     https remotes, and runs a pre-push hook that git configuration defines, as
#     public-leak-check.gitconfig does. A run that finds the package at GIT_LINE (the PPA path)
#     removes that link, so the shell runs the package's git. Back to the system's git: rm the link.
#   - The last line it prints names the git the machine has.
#
# Back to Ubuntu's git: sudo rm /etc/apt/preferences.d/git-core-ppa.pref
# /etc/apt/sources.list.d/git-core-ppa.sources /etc/apt/keyrings/git-core-ppa.asc, sudo apt-get
# update, then sudo apt-get install --allow-downgrades git=<v> git-man=<v>, where <v> is the noble
# version `apt-cache policy git` lists.
#
# The PPA is for Ubuntu, or a distribution built on it (Pop!_OS), only; the user build needs no
# particular distribution. A machine without apt-get is skipped. Paths it writes or reads are under
# INSTALL_ROOT, which is empty unless a test sets it, or the checkout and the user's data directory.
# install.sh sources this file, so its variables other than the three pins are local to functions.
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

GIT_LINE=2.56
GIT_PPA_KEY_FINGERPRINT=F911AB184317630C59970973E363C90F8F1B6217
# The lowest conda-forge release of GIT_LINE the user build takes (`mise ls-remote conda:git`); move
# it with GIT_LINE.
GIT_USER_VERSION=2.56.1

# The version of the installed git package, dpkg's; nothing when it is not installed.
git_installed_version() {
    local state
    state="$(dpkg-query -W -f='${db:Status-Status} ${Version}' git 2>/dev/null || true)"
    if [[ "$state" == "installed "* ]]; then
        printf '%s\n' "${state#installed }"
    fi
}

# True when the OpenPGP file $1 holds one primary key and its fingerprint is
# GIT_PPA_KEY_FINGERPRINT. gpg reads it in a home of its own, so no keyring of the user changes.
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
    # dpkg orders ~ before everything, so 1:2.56~ is below every 2.56 build and 1:2.57~ above them.
    local floor="1:$GIT_LINE~" ceiling="1:${GIT_LINE%%.*}.$((${GIT_LINE#*.} + 1))~"

    # In a subshell, so os-release's variables do not reach install.sh.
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
        # No --allow-downgrades: the candidate is newer than the installed git, checked above.
        # NEEDRESTART_MODE=l: Ubuntu's needrestart, which apt runs after an install, lists the
        # services that run old libraries and restarts none; git is no library a service loads.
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

# The data directory mise keeps the user build in.
git_user_data() {
    printf '%s\n' "${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-git"
}

# The release of the user build bin/git links to, when the link is one git_user makes and the build
# prints that release; nothing otherwise.
git_user_linked_release() {
    local target release
    target="$(readlink -- "$DOTFILES_DIR/bin/git" 2>/dev/null)" || return 0
    [[ "$target" == */dotfiles-git/installs/conda-git/*/bin/git ]] || return 0
    release="${target%/bin/git}" release="${release##*/}"
    if [[ "$("$target" --version 2>/dev/null)" == "git version $release" ]]; then
        printf '%s\n' "$release"
    fi
}

# git_user: conda-forge's newest git of GIT_LINE, at least GIT_USER_VERSION, through mise into a data
# directory of its own, linked as bin/git of this checkout (see the header). A linked build of the
# line that is newer, or the same, stays; so does one when mise cannot name a release. A build that
# prints the release is kept, mise installs one that is missing and reinstalls (--force) one that
# prints anything else, and the version is checked before the link is made. mise runs in the checkout,
# whose configuration it trusts: one of the directory the installer was started in could stop it.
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
    # A linked build that wins is already checked; nothing else is asked of mise.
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

# Removes bin/git when it links to a user build, one under some dotfiles-git data directory (a link
# made before XDG_DATA_HOME changed included): the package's git is at GIT_LINE now.
git_unlink_user_build() {
    local link="$DOTFILES_DIR/bin/git"
    if [[ -L "$link" && "$(readlink -- "$link")" == */dotfiles-git/installs/conda-git/*/bin/git ]]; then
        rm -f -- "$link" || return 1
        echo "git.sh: removed $link, the link to conda-forge's build, so the shell runs the package's git"
    fi
}

# A git older than GIT_LINE, or none, where sudo cannot run without a password gets the user build;
# every other machine goes to git_ppa, which also keeps a git at GIT_LINE and refuses a newer one.
# sudo -n is tried only when there is something to install; git_ppa's own sudo calls are as before.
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
