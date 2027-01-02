#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=scripts/overlay-env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../scripts/overlay-env.sh"
# installers/codegraph-base.sh: the host's copy of a Legion worker release's CodeGraph, which shims/codegraph runs for
# the host's own sessions, and never in an agent box (spec R7 and R31).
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

# The checks run the system's tools (git, timeout, and python3 for the launcher's build lock) from the PATH that
# `command -p` uses: a shim or a wrapper earlier on the caller's PATH could read the caller's HOME or configuration.
probe_path=/usr/bin:/bin
# The repositories whose checkouts start from a base (spec R7); a release must list each. The work repositories come from
# the private overlay's CODEGRAPH_BASE_REPOSITORIES (space-joined, as github.com/<owner>/<name>), and a value the
# caller exports wins. Without them the check covers legion alone, and says so once.
listed_repositories=(github.com/cybermonklabs/legion)
work_repositories="${CODEGRAPH_BASE_REPOSITORIES:-}"
[[ -n "$work_repositories" ]] || work_repositories="$(dotfiles_overlay_value CODEGRAPH_BASE_REPOSITORIES)" \
    || work_repositories=""
read -ra work_listed <<< "$work_repositories"
if ((${#work_listed[@]})); then
    listed_repositories+=("${work_listed[@]}")
else
    # In a subshell that ignores SIGPIPE: a stderr nobody can write to (/dev/full, a pipe nobody reads) cannot stop the run.
    (trap '' PIPE; dotfiles_overlay_missing "codegraph-base: the check covers github.com/cybermonklabs/legion alone. The work repositories that host sessions also start from a base (CODEGRAPH_BASE_REPOSITORIES)") || true
fi
probe="" probe_pid="" launching="" stopping=""

# in_probe DIR CMD...: CMD in DIR with an environment of its own (env -i): the system's PATH; HOME, TMPDIR, the build
# lock and the store inside the probe; no store gc loop, which the launcher would start in a session of its own that
# outlives the check; no Node compile cache, telemetry or update check; no metadata server and an empty file:// bucket;
# no git configuration or GIT_* setting of the caller, and git looks no higher than the probe;
# stdin from /dev/null; at most 120 s, and a KILL 10 s after a TERM it does not end on. CMD runs under `timeout`, in a
# process group of its own, as a job whose PID is probe_pid while it runs: a stop signal that comes before that PID is
# kept waits until it is, a signal to the installer ends the `wait` at once, and the EXIT trap stops that job. Once CMD
# has ended, by itself or stopped, what is left in its process group is killed: timeout's -k KILL does not come once
# CMD itself has exited.
in_probe() {
    local dir="$1" status=0
    shift
    launching=yes
    (cd "$dir" && PATH="$probe_path" && exec env -i PATH="$probe_path" HOME="$probe/home" TMPDIR="$probe/tmp" \
        LANG=C.UTF-8 NODE_DISABLE_COMPILE_CACHE=1 DO_NOT_TRACK=1 CODEGRAPH_TELEMETRY=0 CODEGRAPH_NO_UPDATE_CHECK=1 \
        CODEGRAPH_BASES_METADATA=off CODEGRAPH_BASES_BACKEND="file://$probe/buckets" CODEGRAPH_BASES_GC_LOOP=off \
        CODEGRAPH_BASES_STORE="$probe/store" GIT_CEILING_DIRECTORIES="$probe" GIT_CONFIG_NOSYSTEM=1 \
        GIT_CONFIG_GLOBAL=/dev/null timeout -k 10 120 "$@" < /dev/null) &
    probe_pid=$!
    launching=""
    [[ -z "$stopping" ]] || stop "$stopping"
    wait "$probe_pid" || status=$?
    kill -KILL -- "-$probe_pid" 2> /dev/null || true
    probe_pid=""
    return "$status"
}

# stop STATUS: the stop signals' trap. While in_probe starts a check and has not kept its PID yet, it notes STATUS and
# in_probe stops when it has. Otherwise it ignores further stop signals, so that they cannot cut the cleanup short, and
# exits with STATUS, which runs the EXIT trap.
stop() {
    if [[ -n "$launching" ]]; then
        stopping="$1"
        return
    fi
    trap '' HUP INT TERM
    exit "$1"
}

# checkout NAME ORIGIN FILE TEXT: a scratch checkout $probe/NAME, whose origin is ORIGIN, of one committed FILE.
checkout() {
    local dir="$probe/$1"
    mkdir "$dir" && in_probe "$dir" git init -q . && in_probe "$dir" git remote add origin "$2" \
        && printf '%s\n' "$4" > "$dir/$3" && in_probe "$dir" git add "$3" \
        && in_probe "$dir" git -c user.name=codegraph-base -c user.email=codegraph-base@localhost commit -qm probe
}

# first_line FILE: the first line of FILE that is not blank.
first_line() {
    grep -m1 -v '^[[:space:]]*$' "$1" || true
}

# check_copy DIR: DIR/codegraph holds the launcher, CodeGraph's CLI, the build lock, codegraph-base and its own Node.
# Then, offline and in a scratch directory under ROOT that is removed afterwards, each step only after the one before
# it passed:
# - codegraph-base calls a directory outside any repository unlisted (exit 10), as worker.Dockerfile checks it, and a
#   scratch checkout of each listed repository listed (exit 0);
# - CodeGraph's CLI answers --version with a version on the copy's Node, so its script is there and that Node runs on
#   this host;
# - the launcher's `init` in each of those checkouts runs the pod step and, with no base in the probe's empty bucket,
#   says base-missing and exits 3, so the pod step's modules load;
# - `init` in a scratch checkout of a repository that is not listed builds its index with stock CodeGraph (exit 0), and
#   `query` then finds the TypeScript function that checkout holds, so the engine and the parsers that every other
#   checkout on the host uses load and index source code.
check_copy() {
    local copy="$1/codegraph" path dir rc repository failed="" version said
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
        probe=""
        echo "codegraph-base: cannot make a scratch directory in $root to check the copy" >&2
        return 1
    }
    mkdir "$probe/home" "$probe/tmp" "$probe/buckets" "$probe/store" "$probe/empty" \
        && checkout unlisted https://github.com/codegraph-base/unlisted.git probe.ts \
            'export function codegraphBaseProbe(): number { return 1; }' || failed=scratch
    # Each listed repository's checkout is named by its place in the list: two repositories can share a last path part.
    for i in "${!listed_repositories[@]}"; do
        [[ -n "$failed" ]] || checkout "listed-$i" "https://${listed_repositories[$i]}.git" README probe || failed=scratch
    done
    [[ "$failed" != scratch ]] \
        || failed="check cannot make its scratch checkouts in $probe with the git in $probe_path"

    if [[ -z "$failed" ]]; then
        rc=0
        in_probe "$probe/empty" "$copy/libexec/codegraph-base/codegraph-base" classify "$probe/empty" > /dev/null 2>&1 \
            || rc=$?
        ((rc == 10)) || failed="codegraph-base classify of an empty directory exited $rc, not 10 (unlisted)"
    fi
    for i in "${!listed_repositories[@]}"; do
        [[ -z "$failed" ]] || break
        repository="${listed_repositories[$i]}" dir="$probe/listed-$i" rc=0
        in_probe "$dir" "$copy/libexec/codegraph-base/codegraph-base" classify "$dir" > "$probe/classify.out" 2>&1 \
            || rc=$?
        ((rc == 0)) && grep -q '"state":"listed"' "$probe/classify.out" \
            || failed="codegraph-base classify of a scratch checkout of $repository exited $rc, not 0 (listed)"
    done
    if [[ -z "$failed" ]]; then
        rc=0
        in_probe "$probe/empty" "$copy/libexec/codegraph" --version > "$probe/version.out" 2> /dev/null || rc=$?
        version="$(< "$probe/version.out")"
        if ((rc != 0)) || [[ ! "$version" =~ ^[[:space:]]*v?[0-9]+\.[0-9]+ ]]; then
            failed="CodeGraph CLI does not answer --version with a version and exit 0 (it exited $rc): its"
            failed+=" lib/dist/bin/codegraph.js is missing, or its Node does not run on this host"
        fi
    fi
    # The pod step names the repository as the config spells it, and GitHub names are not case-sensitive.
    for i in "${!listed_repositories[@]}"; do
        [[ -z "$failed" ]] || break
        repository="${listed_repositories[$i]}" dir="$probe/listed-$i" rc=0
        in_probe "$dir" "$copy/bin/codegraph" init --yes "$dir" > /dev/null 2> "$probe/init.err" || rc=$?
        said="$(grep -i -m1 '^CodeGraph base: base-missing for ' "$probe/init.err" || true)"
        said="${said#*base-missing for }"
        said="${said%% *}"
        if ((rc != 3)) || [[ "${said,,}" != "${repository,,}" ]]; then
            said="$(first_line "$probe/init.err")"
            failed="launcher did not run the pod step: init in an offline scratch checkout of $repository exited"
            failed+=" $rc, not 3 with base-missing${said:+ ($said)}"
        fi
    done
    if [[ -z "$failed" ]]; then
        dir="$probe/unlisted" rc=0
        in_probe "$dir" "$copy/bin/codegraph" init --yes "$dir" > /dev/null 2> "$probe/init.err" || rc=$?
        ((rc != 0)) || in_probe "$dir" "$copy/bin/codegraph" query --json --kind function codegraphBaseProbe \
            > "$probe/query.out" 2> "$probe/init.err" || rc=$?
        if ((rc != 0)) || ! grep -Eq '"name": *"codegraphBaseProbe"' "$probe/query.out"; then
            said="$(first_line "$probe/init.err")"
            failed="stock CodeGraph did not index a scratch checkout of a repository that is not listed: init or"
            failed+=" query exited $rc, or the query did not find the function codegraphBaseProbe${said:+ ($said)}"
        fi
    fi
    rm -rf -- "$probe"
    probe=""
    if [[ -n "$failed" ]]; then
        echo "codegraph-base: the copy's $failed" >&2
        return 1
    fi
}

staging="" container="" pulled=no
# cleanup: the EXIT trap. It ignores stop signals and SIGPIPE, so that they cannot cut it short, and a warning it cannot
# write does not stop it. It stops a check that still runs, then kills what is left in that check's process group. Each
# docker call runs under the system's timeout, in a process group of its own, so that a signal to the installer's
# process group cannot stop it, and a daemon that does not answer holds it for 35 s at most.
cleanup() {
    trap '' HUP INT TERM PIPE
    if [[ -n "$probe_pid" ]]; then
        kill -TERM "$probe_pid" 2> /dev/null || true
        wait "$probe_pid" 2> /dev/null || true
        kill -KILL -- "-$probe_pid" 2> /dev/null || true
    fi
    if [[ -n "$container" ]] && ! command -p timeout -k 5 30 docker rm -f "$container" > /dev/null 2>&1; then
        echo "codegraph-base: docker did not remove the container $container; docker rm -f $container removes it" >&2 \
            || true
    fi
    if [[ "$pulled" != no ]] && ! command -p timeout -k 5 30 docker image rm "$image" > /dev/null 2>&1; then
        echo "codegraph-base: docker did not remove $image, which this run pulled" >&2 || true
    fi
    [[ -z "$staging" ]] || rm -rf -- "$staging"
    [[ -z "$probe" ]] || rm -rf -- "$probe"
    rm -f -- "$root/.current.$$"
}
trap cleanup EXIT
# A run that is stopped still removes its scratch and stops its check: stop exits, and the EXIT trap runs.
trap 'stop 129' HUP
trap 'stop 130' INT
trap 'stop 143' TERM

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
    # docker create prints the warnings the daemon returns with the container it made (an image platform that does not
    # match the host's). They go through a file: on a stderr pipe nobody reads, SIGPIPE would end the docker client
    # after the container exists and before this run has its ID to remove it. A warning that cannot be written is dropped.
    created=0
    container="$(docker create "$image" /bin/true 2> "$staging/create.err")" || created=$?
    (trap '' PIPE; cat -- "$staging/create.err" >&2) || true
    rm -f -- "$staging/create.err"
    ((created == 0)) || exit "$created"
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
