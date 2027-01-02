#!/bin/bash
set -euo pipefail
# shellcheck source=SCRIPTDIR/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
export DOTFILES_DIR
# shellcheck source=SCRIPTDIR/../scripts/overlay-env.sh
. "$(dirname "${BASH_SOURCE[0]}")/../scripts/overlay-env.sh"

# omp's rule for the memory graph, linked while the graph answers. The graph's address (CTX_SERVER,
# the caller's own first) and the rule come from the private overlay; without them nothing is
# linked. install.sh sources this file, so it never exits.
OMP_RULES_DIR="${HOME}/.omp/agent/rules"
CTX_RULE="${OMP_RULES_DIR}/memory-graph.md"
CTX_SERVER_URL="${CTX_SERVER:-}"
[ -n "$CTX_SERVER_URL" ] || CTX_SERVER_URL="$(dotfiles_overlay_value CTX_SERVER)" || CTX_SERVER_URL=""
CTX_RULE_SRC="$(dotfiles_overlay_file omp/rules/memory-graph.md)" || CTX_RULE_SRC=""

# The rule was in this checkout's omp/rules/ until it moved to the overlay: a link to the old place
# moves to the overlay's rule. When the overlay has none yet, the link goes and the record
# scripts/omp-link-rules keeps (memory-graph-wanted) says so, so its next run links the overlay's
# copy once it exists.
if [ -L "$CTX_RULE" ]; then
    case "$(readlink -- "$CTX_RULE")" in
        "${DOTFILES_DIR}/omp/rules/memory-graph.md" | "${HOME}/.dotfiles/omp/rules/memory-graph.md")
            if [ -n "$CTX_RULE_SRC" ]; then
                ln -sfn "$CTX_RULE_SRC" "$CTX_RULE"
            else
                ctx_wanted="${XDG_STATE_HOME:-${HOME}/.local/state}/dotfiles/memory-graph-wanted"
                mkdir -p "$(dirname "$ctx_wanted")"
                printf '%s\n' "${CTX_RULE} pointed at $(readlink -- "$CTX_RULE"), removed while the overlay had no memory-graph.md; omp-link-rules links the overlay's copy once it has one" >"$ctx_wanted"
                rm -f "$CTX_RULE"
            fi
            ;;
    esac
fi

ctx_missing=""
[ -n "$CTX_SERVER_URL" ] || ctx_missing="CTX_SERVER"
[ -n "$CTX_RULE_SRC" ] || ctx_missing="${ctx_missing:+$ctx_missing and }omp/rules/memory-graph.md"
if [ -n "$ctx_missing" ]; then
    dotfiles_overlay_missing "ctx-memory: linked no omp rule for the memory graph; what it needs, $ctx_missing,"
elif curl -fsS --max-time 5 -o /dev/null "${CTX_SERVER_URL}/healthz" 2> /dev/null; then
    mkdir -p "$OMP_RULES_DIR"
    ensure_link "$CTX_RULE_SRC" "$CTX_RULE"
elif [ -e "$CTX_RULE" ]; then
    echo "ctx-memory: ${CTX_SERVER_URL} did not answer; leaving the installed rule in place" >&2
fi
unset ctx_missing
