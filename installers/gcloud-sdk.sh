#!/bin/bash
# The Google Cloud SDK at ~/.gcloud/google-cloud-sdk, with gke-gcloud-auth-plugin, and a kubectl
# context for each GKE cluster in KUBE_CLUSTERS. Devbox role installer: devbox/install.sh runs it
# before installers/gcloud-box.sh.
#
# Why this path and not the distribution's: agent boxes mount ~/.gcloud read-only
# (agentbox/mounts) and shims/gcloud falls back to it, so one SDK serves host sessions and every
# box. A Google VM's image ships gcloud as a snap under /snap, which no box can see; on
# sami-devbox's first run (2026-11-02) a box answered "real gcloud binary not found". sami-rocqperf
# has 589.0.0 at this path, installed by hand; this installer is that step in code.
#
# KUBE_CLUSTERS is the one list of the clusters this machine's sessions reach, as `<cluster>
# <location> [<name>.config]` in project theorem-agent-infra; each gets context gke_theorem-agent-
# infra_<location>_<cluster>. `get-credentials` writes it with gke-gcloud-auth-plugin, which takes
# its token from gcloud, so a context carries no credential. It also makes the context it writes
# the current one, and every session on the machine shares ~/.kube/config (shims/gcloud, route_get_
# credentials_kubeconfig: on 2026-11-02 a switch to grade-us-west1 failed every session's builds-*
# Jobs). So it writes into a file of its own, ~/.kube/config.d/<cluster>, the file shims/gcloud
# tells an agent session to export, and that file is merged in behind the shared one, whose
# current context wins, and renamed over it. A file with no current context gets dispatch's
# (KUBE_DEFAULT_CONTEXT says why it is not the manager's). A third field names one more
# standalone file, ~/.kube/<name>.config, for a path tools name: sami-rocqperf had
# ~/.kube/grade-us-west1.config, and a box without it made a private kubeconfig instead
# (dispatch://INFRA-993).
#
# Idempotent: installs only when the pinned version is not there, and writes a kubeconfig or a
# context only when it lacks the cluster's context, or holds that context at an address
# KUBE_DNS_CLUSTERS has moved off.
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# The sha256 of google-cloud-cli-589.0.0-linux-x86_64.tar.gz as downloaded from dl.google.com on
# 2026-11-02; 589.0.0 is the version sami-rocqperf runs.
GCLOUD_SDK_VERSION=589.0.0
GCLOUD_SDK_SHA256=f865da648f6fdae2015abb5b32eaa0eb10520e88f0ca735cfb33795868c8d26f
GCLOUD_SDK_ROOT="$HOME/.gcloud"
GCLOUD_SDK_BIN="$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gcloud"
KUBE_PROJECT=theorem-agent-infra
# dispatch: a build worker of theorem-multikueue (namespaces builds-*), and the default context.
# grade-us-west1: the worker of the grade Jobs of S3 (namespace grade). theorem-us-central1:
# linux-sched's cluster since 2026-11-26, which sched-service.sh and the tools it runs name by
# default (dispatch://INFRA-4466, asked for by dispatch://INFRA-5098 R3), and a build worker of the
# manager. theorem-multikueue: the Kueue MultiKueue manager, where a box creates its build and grade
# Jobs and reads them, and which sends each Job to one of its workers, dispatch, theorem-us-central1
# and grade-us-west1. sami-rocqperf's ~/.kube/config on 2026-11-03 had
# the first two and three stockprobe-gke-* contexts, whose clusters no longer exist (`gcloud
# container clusters list`).
KUBE_CLUSTERS=(
    "dispatch us-west1"
    "grade-us-west1 us-west1-b grade-us-west1.config"
    "theorem-us-central1 us-central1"
    "theorem-multikueue us-central1"
)
# The current context of a kubeconfig that has none stays dispatch's. Every kubectl that names no
# context uses it, and on the manager a read of a Job's pods finds none, because the manager runs no
# pod: such a read would then print nothing and not fail. A Job create names the manager's context.
KUBE_DEFAULT_CONTEXT="gke_${KUBE_PROJECT}_us-west1_dispatch"
# The clusters whose context names the cluster's GKE DNS endpoint instead of its public IP
# address; `get-credentials --dns-endpoint` writes it. GKE checks container.clusters.connect
# before Kubernetes RBAC on a call to that endpoint, and serves a certificate a public root
# signs, so the context carries no cluster CA. The public IP endpoints of these two clusters are
# being closed (dispatch://INFRA-9449); dispatch and grade-us-west1 keep theirs.
KUBE_DNS_CLUSTERS=(theorem-us-central1 theorem-multikueue)

# The Artifact Registry hosts docker authenticates to through docker-credential-gcloud, which
# trades gcloud's identity for a token; docker asks a helper only for a host its config names
# (`credHelpers`), and sends nothing to any other ("Unauthenticated request"). This is
# sami-rocqperf's list of 2026-11-04; sami-devbox had only us-east1 and us-west1, and an agent
# box mirrors the host's entries (scripts/agentbox, AGENTBOX_CRED_HELPERS), dispatch://INFRA-993.
DOCKER_REGISTRIES=(
    us-central1-docker.pkg.dev
    us-east1-docker.pkg.dev
    us-west1-docker.pkg.dev
)

if [[ -x "$GCLOUD_SDK_BIN" && "$("$GCLOUD_SDK_BIN" version --format='value("Google Cloud SDK")' 2>/dev/null)" == "$GCLOUD_SDK_VERSION" ]]; then
    echo "gcloud-sdk: $GCLOUD_SDK_VERSION already at $GCLOUD_SDK_ROOT"
else
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    tarball="$tmp/google-cloud-cli-${GCLOUD_SDK_VERSION}-linux-x86_64.tar.gz"
    curl -fsSL --retry 3 -o "$tarball" \
        "https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-${GCLOUD_SDK_VERSION}-linux-x86_64.tar.gz"
    echo "$GCLOUD_SDK_SHA256  $tarball" | sha256sum -c --quiet -
    mkdir -p "$GCLOUD_SDK_ROOT"
    rm -rf "$GCLOUD_SDK_ROOT/google-cloud-sdk"
    tar -xzf "$tarball" -C "$GCLOUD_SDK_ROOT"
    echo "gcloud-sdk: installed $GCLOUD_SDK_VERSION at $GCLOUD_SDK_ROOT"
fi

# gcloud copies each command's output into a log file under its configuration directory's logs/,
# so a token it prints lands on disk: on sami-devbox on 2026-11-20, 85,032 of the 87,264 files in
# ~/.config/gcloud/logs held an access token: 84,618 of them, and every one written since
# 2026-11-10, from `auth docker-helper` (dispatch://INFRA-4824). shims/gcloud turns file logging
# off for each call it runs, but docker-credential-gcloud runs this SDK's gcloud by its path, past
# the shim, and not every caller has the shim on PATH or its environment (a system unit, an
# `env -i` caller). An installation property holds for every caller of this SDK, in every
# configuration directory and every box that mounts ~/.gcloud. A reinstall above replaces the
# properties file, so this runs every time.
"$GCLOUD_SDK_BIN" config set --installation core/disable_file_logging true

# The installation property holds for this SDK alone. A Google VM's image also ships gcloud as a
# snap, whose installation directory is read-only, so /snap/bin/gcloud, docker-credential-gcloud
# and bq read no property of this SDK. A systemd user unit's PATH has /snap/bin and no shim, and a
# unit carries no session's CLOUDSDK_CORE_DISABLE_FILE_LOGGING: on sami-devbox on 2026-11-20 at
# 19:35Z three runs of the snap's docker-credential-gcloud each left a log file holding an access
# token, and in a unit the snap's `auth print-access-token` and kubectl's gke-gcloud-auth-plugin
# did the same (dispatch://INFRA-4824). gcloud reads its properties from its installation and from
# the active named configuration (configurations/named_configs.py, ActivePropertiesFile), so the
# property in each configuration holds for every gcloud that reads this configuration directory,
# whatever its installation and its environment. A configuration made later gets it at this
# installer's next run; installers/gcloud-box.sh sets it in the `box` configuration it creates.
gcloud_config_dir="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}"
for config_file in "$gcloud_config_dir"/configurations/config_*; do
    [[ -f "$config_file" ]] || continue
    grep -qE '^disable_file_logging[[:space:]]*=[[:space:]]*true[[:space:]]*$' "$config_file" && continue
    configuration="${config_file##*/config_}"
    "$GCLOUD_SDK_BIN" --configuration "$configuration" config set core/disable_file_logging true
    echo "gcloud-sdk: configuration $configuration: file logging off"
done

# The SDK's own installer is not run, so nothing edits .bashrc; the components command needs no
# prompt with --quiet.
if [[ ! -x "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gke-gcloud-auth-plugin" ]]; then
    "$GCLOUD_SDK_BIN" components install gke-gcloud-auth-plugin --quiet
fi
# kubectl finds the plugin on PATH, and the SDK's bin is not on PATH (in a box or out); the
# link is what agentbox/mounts' `.gcloud` entry relies on.
mkdir -p "$HOME/.local/bin"
ln -sfn "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gke-gcloud-auth-plugin" "$HOME/.local/bin/gke-gcloud-auth-plugin"
# The same for docker's credential helper: docker runs docker-credential-gcloud by name, and the
# agentbox entrypoint names a registry's helper in a box only when it is on the box's PATH. A
# Google VM's snap gcloud puts one under /snap/bin, which no box can see; without this link a box
# on sami-devbox printed "docker-credential-gcloud is not on PATH" and its pulls from Artifact
# Registry failed "Unauthenticated".
ln -sfn "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/docker-credential-gcloud" "$HOME/.local/bin/docker-credential-gcloud"
docker_config="$HOME/.docker/config.json"
missing=()
for registry in "${DOCKER_REGISTRIES[@]}"; do
    if [[ "$(jq -r --arg r "$registry" '.credHelpers[$r] // ""' "$docker_config" 2>/dev/null)" != gcloud ]]; then
        missing+=("$registry")
    fi
done
if ((${#missing[@]})); then
    # Adds only these keys to credHelpers and keeps every other entry of the file.
    "$GCLOUD_SDK_BIN" auth configure-docker "$(IFS=,; echo "${missing[*]}")" --quiet
    echo "gcloud-sdk: docker credHelpers now route ${missing[*]} to gcloud"
else
    echo "gcloud-sdk: docker credHelpers already route ${DOCKER_REGISTRIES[*]} to gcloud"
fi
# On a Google VM (sami-devbox, dispatch://INFRA-993) also link the plugin into /usr/local/bin:
# a system unit or an `env -i` caller has no ~/.local/bin on PATH, and there kubectl failed with
# "Install gke-gcloud-auth-plugin" (the ossv-job-farm smoke, 2026-11-03 11:35Z). kubectl itself is
# not linked: an ssh shell finds it through ~/.mise/shims, and a link to a versioned mise install
# breaks at each mise bump. An earlier version of this installer made that link; remove it.
if "$(dirname "${BASH_SOURCE[0]}")/../scripts/on-google-vm"; then
    sudo -n ln -sfn "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gke-gcloud-auth-plugin" /usr/local/bin/gke-gcloud-auth-plugin
    if [[ "$(readlink /usr/local/bin/kubectl 2>/dev/null)" == "$HOME/.mise/installs/kubectl/"*/kubectl ]]; then
        sudo -n rm -f /usr/local/bin/kubectl
    fi
fi

# True where KUBE_DNS_CLUSTERS names cluster $1.
dns_cluster() {
    local named
    for named in "${KUBE_DNS_CLUSTERS[@]}"; do
        [[ "$named" != "$1" ]] || return 0
    done
    return 1
}

# The server of the cluster entry $2 of kubeconfig $1, empty where the file holds none. gcloud
# gives the cluster entry, the context and the user one name.
context_server() {
    KUBECONFIG="$1" kubectl config view -o "jsonpath={.clusters[?(@.name=='$2')].cluster.server}" 2>/dev/null
}

# True where kubeconfig $1 holds the context this installer writes for cluster $3 today: the
# context is there, and a DNS cluster's entry names the DNS endpoint rather than the IP address
# an earlier run wrote.
holds_context() {
    local file="$1" context="$2" cluster="$3"
    KUBECONFIG="$file" kubectl config get-contexts -o name 2>/dev/null | grep -qxF "$context" || return 1
    dns_cluster "$cluster" || return 0
    [[ "$(context_server "$file" "$context")" == https://*.gke.goog ]]
}

# Writes the cluster's context alone into $1, unless $1 already holds it as it is written today.
# A path that does not exist yet: given an empty file, gcloud warns and leaves a backup of it.
write_kubeconfig() {
    local file="$1" cluster="$2" location="$3" context="$4" one endpoint=()
    if holds_context "$file" "$context" "$cluster"; then
        echo "gcloud-sdk: $file already holds $context"
        return
    fi
    ! dns_cluster "$cluster" || endpoint=(--dns-endpoint)
    one="$(mktemp -d)"
    KUBECONFIG="$one/config" PATH="$GCLOUD_SDK_ROOT/google-cloud-sdk/bin:$PATH" \
        "$GCLOUD_SDK_BIN" container clusters get-credentials "$cluster" --location "$location" --project "$KUBE_PROJECT" "${endpoint[@]}"
    mkdir -p "$(dirname "$file")"
    install -m 600 "$one/config" "$file"
    rm -rf "$one"
    echo "gcloud-sdk: wrote $file ($context)"
}

kubeconfig="${KUBECONFIG:-$HOME/.kube/config}"
# 0700, as shims/gcloud makes it.
mkdir -p "$HOME/.kube"
[[ -d "$HOME/.kube/config.d" ]] || mkdir -m 700 "$HOME/.kube/config.d"
for entry in "${KUBE_CLUSTERS[@]}"; do
    read -r cluster location named <<<"$entry"
    context="gke_${KUBE_PROJECT}_${location}_${cluster}"
    own="$HOME/.kube/config.d/$cluster"
    write_kubeconfig "$own" "$cluster" "$location" "$context"
    if [[ -n "$named" ]]; then
        write_kubeconfig "$HOME/.kube/$named" "$cluster" "$location" "$context"
    fi
    if holds_context "$kubeconfig" "$context" "$cluster"; then
        echo "gcloud-sdk: kubectl context $context already present"
        continue
    fi
    mkdir -p "$(dirname "$kubeconfig")"
    if KUBECONFIG="$kubeconfig" kubectl config get-contexts -o name 2>/dev/null | grep -qxF "$context"; then
        # The shared file holds the context at the address it had before the move, and a merge
        # behind that file would keep the address: give the entry the server of the file this
        # run just wrote, and drop the cluster CA, which the DNS endpoint's certificate is not
        # signed by.
        server="$(context_server "$own" "$context")"
        if [[ -z "$server" ]]; then
            echo "gcloud-sdk: $own names no server for $context" >&2
            exit 1
        fi
        KUBECONFIG="$kubeconfig" kubectl config set-cluster "$context" --server="$server" > /dev/null
        KUBECONFIG="$kubeconfig" kubectl config unset "clusters.$context.certificate-authority-data" > /dev/null
        KUBECONFIG="$kubeconfig" kubectl config unset "clusters.$context.certificate-authority" > /dev/null
        echo "gcloud-sdk: kubectl context $context now reaches $server"
        continue
    fi
    (umask 077 && KUBECONFIG="$kubeconfig:$own" kubectl config view --flatten >"$kubeconfig.gcloud-sdk.new")
    mv -f "$kubeconfig.gcloud-sdk.new" "$kubeconfig"
    echo "gcloud-sdk: kubectl context $context added to $kubeconfig"
done
if [[ -z "$(KUBECONFIG="$kubeconfig" kubectl config current-context 2>/dev/null || true)" ]]; then
    KUBECONFIG="$kubeconfig" kubectl config use-context "$KUBE_DEFAULT_CONTEXT" >/dev/null
    echo "gcloud-sdk: kubectl current context $KUBE_DEFAULT_CONTEXT"
fi
