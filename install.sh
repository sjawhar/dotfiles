#!/bin/bash
set -euo pipefail
DOTFILES_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export DOTFILES_DIR

echo "=== Dotfiles Install ==="

source "${DOTFILES_DIR}/installers/shell.sh"
source "${DOTFILES_DIR}/installers/mailbox.sh"
source "${DOTFILES_DIR}/installers/gws.sh"
gwscli_status=0
bash "${DOTFILES_DIR}/installers/gwscli.sh" || gwscli_status=$?
source "${DOTFILES_DIR}/installers/mise.sh" "$@"
source "${DOTFILES_DIR}/installers/agent-browser.sh"
source "${DOTFILES_DIR}/installers/git.sh"
source "${DOTFILES_DIR}/installers/docker.sh"
source "${DOTFILES_DIR}/installers/sops.sh"
source "${DOTFILES_DIR}/installers/jj.sh"
source "${DOTFILES_DIR}/installers/tmux.sh"
source "${DOTFILES_DIR}/installers/nvim.sh"
source "${DOTFILES_DIR}/installers/claude.sh"
source "${DOTFILES_DIR}/installers/omp.sh"
source "${DOTFILES_DIR}/installers/secretsd.sh"
bash "${DOTFILES_DIR}/installers/agent-secrets-local.sh"
source "${DOTFILES_DIR}/installers/ctx-memory.sh"

echo "Generating completions..."
COMPLETIONS_DIR="${DOTFILES_DIR}/completions.d"
mkdir -p "$COMPLETIONS_DIR"
timeout 5 jj util completion bash > "${COMPLETIONS_DIR}/jj.bash" 2>/dev/null || true
timeout 5 gh completion -s bash > "${COMPLETIONS_DIR}/gh.bash" 2>/dev/null || true

source "${DOTFILES_DIR}/installers/knives.sh"

# The private overlay's own install steps, last: they may build on every public step above.
overlay_status=0
if [[ -f "${DOTFILES_DIR}/.secrets/dotfiles/install.sh" ]]; then
    bash "${DOTFILES_DIR}/.secrets/dotfiles/install.sh" || overlay_status=$?
elif [[ -f "${DOTFILES_DIR}/scripts/overlay-env.sh" ]]; then
    # shellcheck source=scripts/overlay-env.sh
    . "${DOTFILES_DIR}/scripts/overlay-env.sh"
    dotfiles_overlay_missing "The private overlay's install steps (.secrets/dotfiles/install.sh)"
fi

if (( gwscli_status != 0 )); then
    echo "=== installers/gwscli.sh failed (exit $gwscli_status); every other step ran ===" >&2
fi
if (( overlay_status != 0 )); then
    echo "=== .secrets/dotfiles/install.sh failed (exit $overlay_status); every other step ran ===" >&2
    exit "$overlay_status"
fi
if (( gwscli_status != 0 )); then
    exit "$gwscli_status"
fi

echo "=== Done! Restart your shell or run: source ~/.bashrc ==="
