#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

"${DOTFILES_DIR}/scripts/knives-registry-render"
private_registry="${DOTFILES_DIR}/.secrets/dotfiles/knives/repos.local.toml"
if [[ -f "$private_registry" ]]; then
    ensure_link "$private_registry" ~/.config/knives/repos.local.toml
fi

if [[ -n "${AGENTBOX_BOX:-}" ]]; then
    return 0 2>/dev/null || exit 0
fi

# knives releases only a Linux binary, and mise.toml pins it to Linux alone: a Mac has knives only when someone built
# it and put it on PATH. Without one, the ledger steps below have no knives to run, so they do not start.
if [[ "${OSTYPE:-}" == darwin* ]] && ! knives --version > /dev/null 2>&1; then
    echo "knives: no knives runs on this Mac (knives releases only a Linux binary), so this machine does not join the knives ledger" >&2
    return 0 2>/dev/null || exit 0
fi

ledger_root="$HOME/.config/knives/ledger"
repositories="$HOME/.config/knives/ledger-repositories"
if [[ -r /etc/machine-id ]]; then
    machine_id="$(cut -c1-8 /etc/machine-id)"
elif command -v ioreg >/dev/null; then
    machine_id="$(ioreg -rd1 -c IOPlatformExpertDevice | awk -F'"' '/IOPlatformUUID/ {print tolower(substr($4, 1, 8))}')"
else
    echo "knives: cannot name this machine: no /etc/machine-id and no ioreg" >&2
    exit 1
fi
[[ -n "$machine_id" ]] || { echo "knives: the machine id is empty" >&2; exit 1; }
machine="$(hostname -s)-$machine_id"
mkdir -p "$ledger_root" "$repositories"

repos_json="$(knives repos --json)" || [[ $? -eq 3 ]]
jq -e '.repos | type == "array"' <<<"$repos_json" >/dev/null 2>&1 || {
    echo "knives: \`knives repos --json\` printed no registry; is the knives on PATH older than the shared ledger?" >&2
    exit 1
}
ledgers="$(jq -r '[.repos[].ledger // empty] | unique | .[]' <<<"$repos_json")"

while IFS= read -r ledger; do
    [[ -n "$ledger" ]] || continue
    git_dir="$repositories/${ledger//\//--}.git"
    if [[ ! -d "$git_dir" ]]; then
        echo "knives: joining the ledger at $ledger"
        (
            scratch="$(mktemp -d "$HOME/.config/knives/.knives-installer-joining-XXXXXX")"
            trap 'rm -rf -- "$scratch"' EXIT
            made="$scratch/${git_dir##*/}"
            git init --quiet --bare "$made"
            git --git-dir="$made" config core.bare false
            git --git-dir="$made" config core.worktree "$ledger_root"
            git --git-dir="$made" remote add origin "https://github.com/$ledger"
            git --git-dir="$made" config knives.machine "$machine"
            if ! moved="$(mv "$made" "$repositories/" 2>&1)" && [[ ! -d "$git_dir" ]]; then
                echo "knives: cannot move $made to $repositories/: $moved" >&2
                exit 1
            fi
        )
    fi
    git --git-dir="$git_dir" config knives.machine >/dev/null ||
        git --git-dir="$git_dir" config knives.machine "$machine"
    if ! git --git-dir="$git_dir" config remote.origin.url >/dev/null; then
        git --git-dir="$git_dir" config core.bare false
        git --git-dir="$git_dir" config core.worktree >/dev/null ||
            git --git-dir="$git_dir" config core.worktree "$ledger_root"
        git --git-dir="$git_dir" config --get-all remote.origin.fetch >/dev/null ||
            git --git-dir="$git_dir" config remote.origin.fetch "+refs/heads/*:refs/remotes/origin/*"
        git --git-dir="$git_dir" config remote.origin.url "https://github.com/$ledger"
    fi
done <<<"$ledgers"

if [[ -n "$ledgers" ]]; then
    knives ledger migrate >&2 || {
        status=$?
        echo "knives: \`knives ledger migrate\` exited $status." >&2
        if [[ $status -eq 3 ]]; then
            printf -v rerun 'bash %q' "${DOTFILES_DIR}/installers/knives.sh"
            echo "knives: the lines it printed above say what went wrong. Fix each problem they name that needs a fix, then run: $rerun" >&2
            echo "knives: if a line above asks for a change to repos.toml, make it in ${DOTFILES_DIR}/knives/repos.toml: at each run this installer replaces ~/.config/knives/repos.toml with a render of that file." >&2
        fi
        exit "$status"
    }
    status=0
    sweep="$(knives ledger sweep --json)" || status=$?
    summary="$(jq -c . <<<"$sweep" 2>/dev/null)" || summary="$sweep"
    echo "knives: ledger sweep: $summary" >&2
    if [[ $status -ne 0 ]]; then
        stranded="$(jq '(.destinations // []) as $d | if ($d | length) == 0 then -1 else ([$d[] | .unsent // -1] | if any(. < 0) then -1 else add end) end' <<<"$sweep" 2>/dev/null)" || stranded=-1
        [[ -n $stranded ]] || stranded=-1
        if [[ $stranded -ne 0 ]]; then
            echo "knives: the sweep failed with entries written here that no ledger repository holds yet (unsent: $stranded, -1 = uncounted); fix the problems above, then run: knives ledger sweep" >&2
            exit "$status"
        fi
        echo "knives: this machine has joined the ledger but could not sync it yet, and has nothing waiting to go out. Once git can reach GitHub (gh auth login), run: knives ledger sweep" >&2
    fi
fi
