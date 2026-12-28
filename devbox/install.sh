#!/bin/bash
# Devbox-specific setup (remote dev machine). Not sourced from the main install.sh.
set -euo pipefail
# shellcheck source=devbox/../installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../installers/lib.sh"

DOTFILES_DIR="${DOTFILES_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DEVBOX_DIR="${DOTFILES_DIR}/devbox"

# Generate this VM's literal tailnet serve config and transfer the PC/SC socket
# from the legacy SSH bridge to forward, preserving the bridge's unit file.
bash "${DOTFILES_DIR}/installers/forward.sh" serve

# The secrets broker's host helper (AGENTC-393): agent sessions run here, so this machine
# registers them and enrolls their boxes (see installers/agent-secrets.sh).
bash "${DOTFILES_DIR}/installers/agent-secrets.sh"

# The secrets broker's device sign-in client in the client's own settings file, so every process
# of this user can renew a person's `agent-secrets login` once its enrollment ends (see
# installers/agent-secrets-signin.sh). On a Google VM only.
bash "${DOTFILES_DIR}/installers/agent-secrets-signin.sh"

# The Google Cloud SDK where boxes can see it (~/.gcloud), with the GKE auth plugin and the
# dispatch cluster's context (see installers/gcloud-sdk.sh).
bash "${DOTFILES_DIR}/installers/gcloud-sdk.sh"

# On a Google VM, the host's metadata relay and the variables that point every host client at it,
# when ~/.config/agent-identity/account names an account other than the VM's own; with no such file
# it changes nothing. After gcloud-box.sh and gcloud-boxid.sh, which it runs again through the
# relay (see installers/agent-identity.sh).
bash "${DOTFILES_DIR}/installers/agent-identity.sh"

# On a machine with no person's GitHub login (the Google VM, sami-devbox), git outside an agent
# session gets the GitHub App's token too, and ssh remotes of github.com go over https (see
# installers/gh-app-host.sh).
bash "${DOTFILES_DIR}/installers/gh-app-host.sh"

# dotfiles-follow is NOT armed on this box. Sami's test for a timer on his dev box
# (dispatch://INFRA-2022/ask/b5ddab54-8ba0-40e8-b4ba-c2dcb291ca5c): a unit living in these dotfiles
# is not authorization for it, and "we don't need custom timer units"; on two timers that watched
# nothing (dispatch://INFRA-2022/ask/4badbed6-a78d-4405-adcb-cbe2679e12d3): "Both go ... somewhere
# that is not a timer on my box." Nothing of his approves this one. Here ~/.dotfiles moves onto
# main when scripts/dotfiles-publish runs from it, or by `scripts/dotfiles-sync local`. oryx arms
# the follower on oryx (oryx/install.sh). A Google VM that armed it before keeps running it from
# its links, so they come off here: the timer is disabled and stopped (a run under way ends by
# itself), and each link is removed only when it points at this repository's unit.
if "${DOTFILES_DIR}/scripts/on-google-vm"; then
    # Stop networkd-dispatcher from querying every link change on this box.
    bash "${DOTFILES_DIR}/installers/devbox-mask-networkd-dispatcher.sh"

    disarm_user_timer devbox dotfiles-follow

    # Keep the unused NFS client from generating udev events as sandboxes create network namespaces.
    bash "${DOTFILES_DIR}/installers/devbox-no-nfs.sh"
fi

# Scratch on the big disk for the box's systemd --user services, which read environment.d and
# not .bashrc (devbox/nvme-tmp.conf). Installed only where /mnt/nvme/<user> exists and is
# writable, and only once both directories are there, since environment.d has no conditionals.
# On sami-devbox, which has /mnt/scratch/<user> on its local SSDs, the scratch goes there instead
# (devbox/scratch-tmp.conf), and the other file's link is removed.
# A running unit keeps the environment it started with; each picks this up at its next start.
nvme_home="/mnt/nvme/$(id -un)"
tmp_home="$nvme_home" tmp_conf=nvme-tmp.conf other_conf=scratch-tmp.conf
if [ -d "/mnt/scratch/$(id -un)" ]; then
    tmp_home="/mnt/scratch/$(id -un)" tmp_conf=scratch-tmp.conf other_conf=nvme-tmp.conf
fi
if [ -d "$nvme_home" ] && mkdir -p "$tmp_home/tmp" "$tmp_home/gotmp" 2>/dev/null \
    && [ -w "$tmp_home/tmp" ] && [ -w "$tmp_home/gotmp" ]; then
    mkdir -p ~/.config/environment.d
    ensure_link "${DEVBOX_DIR}/${tmp_conf}" ~/.config/environment.d/${tmp_conf}
    if [ -L ~/.config/environment.d/${other_conf} ]; then rm -f ~/.config/environment.d/${other_conf}; fi
    if command -v systemctl &>/dev/null && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
        systemctl --user set-environment TMPDIR="$tmp_home/tmp" GOTMPDIR="$tmp_home/gotmp" \
            || echo "WARNING: no reachable systemd --user manager; TMPDIR applies at next login" >&2
    fi
else
    echo "No writable $tmp_home: leaving the user manager's TMPDIR alone"
fi

# GOCACHE and GOMODCACHE in Go's own env file, for the go commands that inherit neither from .bashrc
# or scripts/agent-session: systemd user units, and the tools omp's Python eval kernel runs (see
# installers/go-env.sh).
bash "${DOTFILES_DIR}/installers/go-env.sh"

# UV_CACHE_DIR, PIP_CACHE_DIR and BUN_INSTALL_CACHE_DIR in uv's, pip's and bun's own config
# files, for the same processes (see installers/cache-config.sh).
bash "${DOTFILES_DIR}/installers/cache-config.sh"

# ~/.ssh/known_hosts append-only, so no session's program can write over the file every session
# shares; ssh's UpdateHostKeys is off for this user (see installers/ssh-known-hosts.sh).
bash "${DOTFILES_DIR}/installers/ssh-known-hosts.sh"

echo "--- Devbox setup complete ---"
