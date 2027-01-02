#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# installers/codegraph-base.sh: the host's copy of a Legion worker release's CodeGraph, which shims/codegraph runs for
# the host's own sessions, and never in an agent box (dispatch://INFRA-6812; spec R7 and R31).
#
# In that release, /opt/codegraph/bin/codegraph is the Legion launcher: in a checkout of a repository its
# codegraph-base lists, the first index comes from the base of the default branch and stock sync, not a full build.
# This copies the image's /opt/codegraph and the Node binary it runs on (/opt/node/bin/node, which the image's
# /opt/codegraph/node links to) into ${XDG_DATA_HOME:-~/.local/share}/codegraph-base/<digest>/codegraph, checks the
# copy, and then points current at it. The image is public on ghcr.io. docker pulls it when it does not hold it, and
# removes an image that this run pulled. A copy that is already there is checked and used again. Older copies stay, so
# a rollback is the old pin and one more run.
#
# The pin: the legion-worker digest of the legion release (release.yaml publishes ghcr.io/cybermonklabs/legion-worker).
# Empty while no release carries codegraph-base: this installs nothing, and shims/codegraph runs the next codegraph on
# PATH. CODEGRAPH_BASE_INSTALL_IMAGE names another legion-worker digest for one run, a trial of a candidate release.
LEGION_WORKER_IMAGE=

image="${CODEGRAPH_BASE_INSTALL_IMAGE:-$LEGION_WORKER_IMAGE}"
if [[ -n "${AGENTBOX_BOX:-}" || -e "${AGENTBOX_IDENTITY_FILE:-/etc/agentbox-identity}" ]]; then
    echo "codegraph-base: this is an agent box, and agent boxes get no CodeGraph base (spec R31); nothing installed"
    exit 0
fi
if [[ -z "$image" ]]; then
    echo "codegraph-base: no Legion worker release is pinned yet (LEGION_WORKER_IMAGE in $0), so host sessions keep the codegraph on PATH"
    exit 0
fi
if [[ ! "$image" =~ ^ghcr\.io/cybermonklabs/legion-worker@sha256:([0-9a-f]{64})$ ]]; then
    echo "codegraph-base: '$image' is not ghcr.io/cybermonklabs/legion-worker@sha256:<64 hex digits>" >&2
    exit 2
fi
digest="${BASH_REMATCH[1]}"
root="${XDG_DATA_HOME:-$HOME/.local/share}/codegraph-base"
dest="$root/$digest"

# check_copy DIR: DIR/codegraph holds the launcher, CodeGraph's CLI, the build lock, codegraph-base and its own Node,
# and codegraph-base calls a directory outside any repository unlisted (exit 10), as worker.Dockerfile checks it.
check_copy() {
    local copy="$1/codegraph" path probe rc=0
    for path in bin/codegraph libexec/codegraph libexec/codegraph-base/codegraph-base libexec/codegraph-base/intercept \
        node; do
        if [[ ! -f "$copy/$path" || ! -x "$copy/$path" || -L "$copy/$path" && "$path" == node ]]; then
            echo "codegraph-base: $image has no executable /opt/codegraph/$path (node: the copy of /opt/node/bin/node);" \
                "a release without codegraph-base is not the one to pin" >&2
            return 1
        fi
    done
    [[ -f "$copy/libexec/codegraph-build-lock.py" ]] || {
        echo "codegraph-base: $image has no /opt/codegraph/libexec/codegraph-build-lock.py" >&2
        return 1
    }
    probe="$(mktemp -d)"
    "$copy/libexec/codegraph-base/codegraph-base" classify "$probe" > /dev/null 2>&1 || rc=$?
    rmdir "$probe"
    if ((rc != 10)); then
        echo "codegraph-base: the copy's codegraph-base classify of an empty directory exited $rc, not 10 (unlisted)" >&2
        return 1
    fi
}

if [[ -e "$dest" || -L "$dest" ]]; then
    check_copy "$dest" || {
        echo "codegraph-base: $dest fails its check; remove it, then run this again" >&2
        exit 1
    }
    echo "codegraph-base: $dest is already there"
else
    mkdir -p "$root"
    staging="$(mktemp -d "$root/.staging.XXXXXXXX")"
    container=""
    pulled=no
    cleanup() {
        [[ -z "$container" ]] || docker rm -f "$container" > /dev/null 2>&1 || true
        [[ "$pulled" == no ]] || docker image rm "$image" > /dev/null 2>&1 || true
        [[ -z "$staging" ]] || rm -rf -- "$staging"
    }
    trap cleanup EXIT
    if ! docker image inspect "$image" > /dev/null 2>&1; then
        echo "codegraph-base: pulling $image"
        docker pull --quiet "$image" > /dev/null
        pulled=yes
    fi
    container="$(docker create "$image" /bin/true)"
    docker cp "$container:/opt/codegraph" "$staging/codegraph"
    rm -f -- "$staging/codegraph/node"
    docker cp "$container:/opt/node/bin/node" "$staging/codegraph/node"
    check_copy "$staging"
    mv -T -- "$staging" "$dest"
    staging=""
    echo "codegraph-base: copied the CodeGraph of $image to $dest"
fi

old="$(readlink -- "$root/current" 2> /dev/null || true)"
if [[ "$old" != "$digest" ]]; then
    ln -sfn -- "$digest" "$root/.current.$$"
    mv -fT -- "$root/.current.$$" "$root/current"
    echo "codegraph-base: $root/current: ${old:-none} -> $digest"
fi
echo "codegraph-base: host sessions run $dest/codegraph/bin/codegraph (shims/codegraph), with the store" \
    "${XDG_CACHE_HOME:-$HOME/.cache}/codegraph-shared. To roll back, set LEGION_WORKER_IMAGE to the earlier digest" \
    "and run this again; to go back to the codegraph on PATH, remove $root/current."
