#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

OMP_RULES_DIR="${HOME}/.omp/agent/rules"
CTX_RULE="${OMP_RULES_DIR}/memory-graph.md"
CTX_SERVER_URL="${CTX_SERVER:-http://ctx-memory.tail12ec1c.ts.net}"

if [ -n "$CTX_SERVER_URL" ] && curl -fsS --max-time 5 -o /dev/null "${CTX_SERVER_URL}/healthz" 2> /dev/null; then
    mkdir -p "$OMP_RULES_DIR"
    ensure_link "${DOTFILES_DIR}/omp/rules/memory-graph.md" "$CTX_RULE"
elif [ -e "$CTX_RULE" ]; then
    echo "ctx-memory: ${CTX_SERVER_URL} did not answer; leaving the installed rule in place" >&2
fi
