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
# /opt/codegraph/node links to) into ~/.local/share/codegraph-base/<digest>/codegraph, checks the copy, and then points
# current at it. That path is under HOME whatever XDG_DATA_HOME says, because shims/codegraph looks there: a run from
# any pane serves every host session. The image is public on ghcr.io. docker pulls it when it does not hold it, and
# removes an image that this run pulled. A copy that is already there is checked and used again. Older copies stay, so
# a rollback is the old pin and one more run.
#
# The pin: the legion-worker digest of the legion release (release.yaml publishes ghcr.io/cybermonklabs/legion-worker).
# Empty while no release carries codegraph-base: this installs nothing, and shims/codegraph runs the next codegraph on
# PATH. CODEGRAPH_BASE_INSTALL_IMAGE names another legion-worker digest, a trial of a candidate release: it stays
# current until a run with a pin moves current, or until current is removed.
LEGION_WORKER_IMAGE=

image="${CODEGRAPH_BASE_INSTALL_IMAGE:-$LEGION_WORKER_IMAGE}"
if [[ -n "${AGENTBOX_BOX:-}" || -e "${AGENTBOX_IDENTITY_FILE:-/etc/agentbox-identity}" ]]; then
    echo "codegraph-base: this is an agent box, and agent boxes get no CodeGraph base (spec R31); nothing installed"
    exit 0
fi
root="$HOME/.local/share/codegraph-base"
if [[ -z "$image" ]]; then
    trial="$(readlink -- "$root/current" 2> /dev/null || true)"
    launcher="$root/current/codegraph/bin/codegraph"
    if [[ -n "$trial" && -f "$launcher" && -x "$launcher" ]]; then
        echo "codegraph-base: no Legion worker release is pinned yet (LEGION_WORKER_IMAGE in $0); $root/current" \
            "still names $trial (a trial), which host sessions run. Remove $root/current to go back to the" \
            "codegraph on PATH"
    else
        echo "codegraph-base: no Legion worker release is pinned yet (LEGION_WORKER_IMAGE in $0), so host sessions" \
            "keep the codegraph on PATH${trial:+ ($root/current names $trial, which has no launcher)}"
    fi
    exit 0
fi
if [[ ! "$image" =~ ^ghcr\.io/cybermonklabs/legion-worker@sha256:([0-9a-f]{64})$ ]]; then
    echo "codegraph-base: '$image' is not ghcr.io/cybermonklabs/legion-worker@sha256:<64 hex digits>" >&2
    exit 2
fi
digest="${BASH_REMATCH[1]}"
dest="$root/$digest"

# The checks' PATH: the caller's, without a shims directory (a shim could read the caller's HOME or configuration).
probe_path=""
IFS=':' read -ra path_dirs <<< "${PATH:-}"
for path_dir in ${path_dirs[@]+"${path_dirs[@]}"}; do
    [[ -z "$path_dir" || "$path_dir" == */shims ]] || probe_path="${probe_path:+$probe_path:}$path_dir"
done

# in_probe DIR CMD...: CMD in DIR with an environment of its own (env -i): that PATH; HOME, TMPDIR, the build lock and
# the store inside the probe; no Node compile cache, telemetry or update check; no metadata server and an empty
# file:// bucket; no git configuration or GIT_* setting of the caller; stdin from /dev/null; at most 120 s.
in_probe() {
    local dir="$1"
    shift
    (cd "$dir" && timeout 120 env -i PATH="$probe_path" HOME="$probe/home" TMPDIR="$probe/tmp" LANG=C.UTF-8 \
        NODE_DISABLE_COMPILE_CACHE=1 DO_NOT_TRACK=1 CODEGRAPH_TELEMETRY=0 CODEGRAPH_NO_UPDATE_CHECK=1 \
        CODEGRAPH_BASES_METADATA=off CODEGRAPH_BASES_BACKEND="file://$probe/buckets" \
        CODEGRAPH_BASES_STORE="$probe/store" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "$@" < /dev/null)
}

# check_copy DIR: DIR/codegraph holds the launcher, CodeGraph's CLI, the build lock, codegraph-base and its own Node;
# codegraph-base calls a directory outside any repository unlisted (exit 10), as worker.Dockerfile checks it, and a
# scratch checkout of legion listed (exit 0); CodeGraph's CLI answers --version with a version on the copy's Node, so
# its script is there and that Node runs on this host; and only then, the launcher's `init` in that checkout runs the
# pod step and, with no base in the probe's empty bucket, says base-missing and exits 3, so the pod step's modules
# load. Everything runs in a scratch directory under ROOT, removed afterwards.
check_copy() {
    local copy="$1/codegraph" path probe rc=0 listed=0 version init=0 said="" missing=no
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
    probe="$(mktemp -d "$root/.probe.XXXXXXXX")" || {
        echo "codegraph-base: cannot make a scratch directory in $root to check the copy" >&2
        return 1
    }
    if ! mkdir "$probe/home" "$probe/tmp" "$probe/buckets" "$probe/store" "$probe/empty" "$probe/legion" \
        || ! in_probe "$probe/legion" git init -q . \
        || ! in_probe "$probe/legion" git remote add origin https://github.com/cybermonklabs/legion.git \
        || ! echo "probe" > "$probe/legion/README" \
        || ! in_probe "$probe/legion" git add README \
        || ! in_probe "$probe/legion" git -c user.name=codegraph-base -c user.email=codegraph-base@localhost \
            commit -qm probe; then
        echo "codegraph-base: cannot make a scratch checkout in $probe to check the copy" >&2
        rm -rf -- "$probe"
        return 1
    fi
    in_probe "$probe/empty" "$copy/libexec/codegraph-base/codegraph-base" classify "$probe/empty" > /dev/null 2>&1 \
        || rc=$?
    in_probe "$probe/legion" "$copy/libexec/codegraph-base/codegraph-base" classify "$probe/legion" \
        > "$probe/listed.out" 2>&1 || listed=$?
    grep -q '"state":"listed"' "$probe/listed.out" || listed="$listed, not listed"
    version="$(in_probe "$probe/empty" "$copy/libexec/codegraph" --version 2> /dev/null)" || version=""
    if [[ "$rc" == 10 && "$listed" == 0 && "$version" =~ ^[[:space:]]*v?[0-9]+\.[0-9]+ ]]; then
        in_probe "$probe/legion" "$copy/bin/codegraph" init --yes "$probe/legion" > /dev/null 2> "$probe/init.err" \
            || init=$?
        said="$(grep -m1 -v '^[[:space:]]*$' "$probe/init.err" || true)"
        grep -q '^CodeGraph base: base-missing for github.com/cybermonklabs/legion' "$probe/init.err" && missing=yes
    fi
    rm -rf -- "$probe"
    if ((rc != 10)); then
        echo "codegraph-base: the copy's codegraph-base classify of an empty directory exited $rc, not 10 (unlisted)" >&2
        return 1
    fi
    if [[ "$listed" != 0 ]]; then
        echo "codegraph-base: the copy's codegraph-base classify of a scratch checkout of legion exited $listed, not" \
            "0 (listed): its config is missing or does not list legion" >&2
        return 1
    fi
    if [[ ! "$version" =~ ^[[:space:]]*v?[0-9]+\.[0-9]+ ]]; then
        echo "codegraph-base: the copy's CodeGraph CLI does not answer --version with a version: its" \
            "lib/dist/bin/codegraph.js is missing, or its Node does not run on this host" >&2
        return 1
    fi
    if [[ "$init" != 3 || "$missing" != yes ]]; then
        echo "codegraph-base: the copy's launcher did not run the pod step: init in an offline scratch checkout of" \
            "legion exited $init, not 3 with base-missing${said:+ ($said)}" >&2
        return 1
    fi
}

staging="" container="" pulled=no
cleanup() {
    [[ -z "$container" ]] || docker rm -f "$container" > /dev/null 2>&1 || true
    [[ "$pulled" == no ]] || docker image rm "$image" > /dev/null 2>&1 || true
    [[ -z "$staging" ]] || rm -rf -- "$staging"
    rm -f -- "$root/.current.$$"
}
trap cleanup EXIT

if [[ -e "$dest" || -L "$dest" ]]; then
    check_copy "$dest" || {
        echo "codegraph-base: $dest fails its check; remove it, then run this again" >&2
        exit 1
    }
    echo "codegraph-base: $dest is already there"
else
    mkdir -p "$root"
    staging="$(mktemp -d "$root/.staging.XXXXXXXX")"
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
    if moved="$(mv -T -- "$staging" "$dest" 2>&1)"; then
        staging=""
        echo "codegraph-base: copied the CodeGraph of $image to $dest"
    elif [[ -d "$dest" && ! -L "$dest" ]] && check_copy "$dest"; then
        echo "codegraph-base: another run copied $dest first, and its copy passes the check"
    else
        echo "codegraph-base: cannot move the copy to $dest: $moved" >&2
        exit 1
    fi
fi

old="$(readlink -- "$root/current" 2> /dev/null || true)"
if [[ "$old" != "$digest" ]]; then
    ln -sfn -- "$digest" "$root/.current.$$"
    mv -fT -- "$root/.current.$$" "$root/current"
    echo "codegraph-base: $root/current: ${old:-none} -> $digest"
fi
echo "codegraph-base: host sessions run $dest/codegraph/bin/codegraph (shims/codegraph), with the store" \
    "${CODEGRAPH_BASES_STORE:-$HOME/.cache/codegraph-shared}. To roll back, set LEGION_WORKER_IMAGE to the earlier" \
    "digest and run this again; to go back to the codegraph on PATH, remove $root/current."
