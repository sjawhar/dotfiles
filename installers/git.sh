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
#   - The last line it prints names the git the machine has.
#
# Back to Ubuntu's git: sudo rm /etc/apt/preferences.d/git-core-ppa.pref
# /etc/apt/sources.list.d/git-core-ppa.sources /etc/apt/keyrings/git-core-ppa.asc, sudo apt-get
# update, then sudo apt-get install --allow-downgrades git=<v> git-man=<v>, where <v> is the noble
# version `apt-cache policy git` lists.
#
# Ubuntu, or a distribution built on it (Pop!_OS), only; a machine without apt-get is skipped. Paths
# it writes or reads are under INSTALL_ROOT, which is empty unless a test sets it. install.sh sources
# this file, so its variables other than the two pins are local to functions.
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

GIT_LINE=2.56
GIT_PPA_KEY_FINGERPRINT=F911AB184317630C59970973E363C90F8F1B6217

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
    echo "git.sh: $version (package git $installed)"
}

if command -v apt-get &>/dev/null; then
    git_ppa
fi
