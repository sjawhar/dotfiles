#!/bin/bash
set -euo pipefail
# shellcheck source=devbox/../installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../installers/lib.sh"

DOTFILES_DIR="${DOTFILES_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DEVBOX_DIR="${DOTFILES_DIR}/devbox"

bash "${DOTFILES_DIR}/installers/forward.sh" serve

bash "${DOTFILES_DIR}/installers/omp-embed.sh"

bash "${DOTFILES_DIR}/installers/agent-secrets.sh"

bash "${DOTFILES_DIR}/installers/agent-secrets-signin.sh"

bash "${DOTFILES_DIR}/installers/gcloud-sdk.sh"

bash "${DOTFILES_DIR}/installers/gcloud-box.sh"

bash "${DOTFILES_DIR}/installers/gcloud-metadata.sh"

bash "${DOTFILES_DIR}/installers/gcloud-boxid.sh"

bash "${DOTFILES_DIR}/installers/agent-identity.sh"

bash "${DOTFILES_DIR}/installers/gh-app-host.sh"

bash "${DOTFILES_DIR}/installers/omp-box-memory-guard.sh"

arm_user_timer devbox box-cleanup
bash "${DOTFILES_DIR}/installers/agent-clean-timer.sh"
for retired in tmp-empty-prune tmp-stale-reap session-tmp-reap session-scratch-reap gocache-cap \
    nvme-cache-cap docker-cap box-cleanup-caps; do
    disarm_user_timer devbox "$retired"
done

arm_user_timer devbox unit-health-watch

if "${DOTFILES_DIR}/scripts/on-google-vm"; then
    bash "${DOTFILES_DIR}/installers/devbox-mask-networkd-dispatcher.sh"

    disarm_user_timer devbox dotfiles-follow

    bash "${DOTFILES_DIR}/installers/devbox-no-nfs.sh"
fi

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

bash "${DOTFILES_DIR}/installers/go-env.sh"

bash "${DOTFILES_DIR}/installers/cache-config.sh"

bash "${DOTFILES_DIR}/installers/ssh-known-hosts.sh"

if "${DOTFILES_DIR}/scripts/on-google-vm"; then
    bash "${DOTFILES_DIR}/installers/agentbox-host-ssh.sh"
fi

echo "--- Devbox setup complete ---"
