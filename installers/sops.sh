#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

if [ -z "${SOPS_AGE_KEY:-}" ]; then
    echo "SOPS_AGE_KEY not set — skipping sops/age setup."
    echo "  Forward it from your local machine: ssh -o SendEnv=SOPS_AGE_KEY ..."
    return 0 2>/dev/null || exit 0
fi

if [ -f "${DOTFILES_DIR}/.sops.yaml" ]; then
    echo ".sops.yaml already exists — leaving the committed recipient roster untouched."
else
    echo "Bootstrapping .sops.yaml with this machine's age recipient..."
    AGE_PUBLIC_KEY="$(echo "$SOPS_AGE_KEY" | age-keygen -y)"
    cat > "${DOTFILES_DIR}/.sops.yaml" <<EOF
creation_rules:
  - age: '${AGE_PUBLIC_KEY}'
EOF
fi

if [ ! -f "${DOTFILES_DIR}/secrets.env" ]; then
    echo "Creating initial encrypted secrets.env..."
    tmp="$(mktemp)"
    echo "# Secrets managed by sops + age" > "$tmp"
    sops -e --input-type dotenv --output-type dotenv "$tmp" > "${DOTFILES_DIR}/secrets.env"
    rm "$tmp"
fi

echo "sops/age secrets management configured."
