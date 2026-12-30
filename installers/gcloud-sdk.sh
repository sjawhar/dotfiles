#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=scripts/overlay-env.sh
source "$(dirname "${BASH_SOURCE[0]}")/../scripts/overlay-env.sh"

GCLOUD_SDK_VERSION=589.0.0
GCLOUD_SDK_SHA256=f865da648f6fdae2015abb5b32eaa0eb10520e88f0ca735cfb33795868c8d26f
GCLOUD_SDK_ROOT="$HOME/.gcloud"
GCLOUD_SDK_BIN="$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gcloud"

# The work clusters come from the private overlay's env.sh, and a value the caller exports wins:
#   KUBE_PROJECT          the project of every cluster
#   KUBE_CLUSTERS         ";"-joined entries "<cluster> <location> [<file under ~/.kube>]"
#   KUBE_DEFAULT_CONTEXT  the current context of a kubeconfig that has none
#   KUBE_DNS_CLUSTERS     space-joined clusters whose context names the DNS endpoint (may be empty)
# work_value NAME: print NAME's value; status 1 when neither the caller nor env.sh sets it.
work_value() {
    if [[ -n "${!1:-}" ]]; then
        printf '%s' "${!1}"
    else
        dotfiles_overlay_value "$1"
    fi
}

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

"$GCLOUD_SDK_BIN" config set --installation core/disable_file_logging true

gcloud_config_dir="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}"
for config_file in "$gcloud_config_dir"/configurations/config_*; do
    [[ -f "$config_file" ]] || continue
    grep -qE '^disable_file_logging[[:space:]]*=[[:space:]]*true[[:space:]]*$' "$config_file" && continue
    configuration="${config_file##*/config_}"
    "$GCLOUD_SDK_BIN" --configuration "$configuration" config set core/disable_file_logging true
    echo "gcloud-sdk: configuration $configuration: file logging off"
done

if [[ ! -x "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gke-gcloud-auth-plugin" ]]; then
    "$GCLOUD_SDK_BIN" components install gke-gcloud-auth-plugin --quiet
fi
mkdir -p "$HOME/.local/bin"
ln -sfn "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gke-gcloud-auth-plugin" "$HOME/.local/bin/gke-gcloud-auth-plugin"
ln -sfn "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/docker-credential-gcloud" "$HOME/.local/bin/docker-credential-gcloud"
docker_config="$HOME/.docker/config.json"
missing=()
for registry in "${DOCKER_REGISTRIES[@]}"; do
    if [[ "$(jq -r --arg r "$registry" '.credHelpers[$r] // ""' "$docker_config" 2>/dev/null)" != gcloud ]]; then
        missing+=("$registry")
    fi
done
if ((${#missing[@]})); then
    "$GCLOUD_SDK_BIN" auth configure-docker "$(IFS=,; echo "${missing[*]}")" --quiet
    echo "gcloud-sdk: docker credHelpers now route ${missing[*]} to gcloud"
else
    echo "gcloud-sdk: docker credHelpers already route ${DOCKER_REGISTRIES[*]} to gcloud"
fi
if "$(dirname "${BASH_SOURCE[0]}")/../scripts/on-google-vm"; then
    sudo -n ln -sfn "$GCLOUD_SDK_ROOT/google-cloud-sdk/bin/gke-gcloud-auth-plugin" /usr/local/bin/gke-gcloud-auth-plugin
    if [[ "$(readlink /usr/local/bin/kubectl 2>/dev/null)" == "$HOME/.mise/installs/kubectl/"*/kubectl ]]; then
        sudo -n rm -f /usr/local/bin/kubectl
    fi
fi

unset_names=()
kube_project="$(work_value KUBE_PROJECT)" || kube_project=""
[[ -n "$kube_project" ]] || unset_names+=(KUBE_PROJECT)
kube_clusters_value="$(work_value KUBE_CLUSTERS)" || kube_clusters_value=""
[[ -n "$kube_clusters_value" ]] || unset_names+=(KUBE_CLUSTERS)
kube_default_context="$(work_value KUBE_DEFAULT_CONTEXT)" || kube_default_context=""
[[ -n "$kube_default_context" ]] || unset_names+=(KUBE_DEFAULT_CONTEXT)
kube_dns_value="$(work_value KUBE_DNS_CLUSTERS)" || unset_names+=(KUBE_DNS_CLUSTERS)
# The work kube contexts only add to the public install above (the SDK and Docker's credential
# helpers): without them, say so once and exit 0, so devbox/install.sh (set -e) runs its later steps.
if ((${#unset_names[@]})); then
    dotfiles_overlay_missing "gcloud-sdk: the SDK is installed, and no kube context was written. The work cluster list ($(IFS=,; echo "${unset_names[*]}"))"
    exit 0
fi
IFS=';' read -ra kube_clusters <<<"$kube_clusters_value"
read -ra kube_dns_clusters <<<"${kube_dns_value:-}"

dns_cluster() {
    local named
    for named in ${kube_dns_clusters[@]+"${kube_dns_clusters[@]}"}; do
        [[ "$named" != "$1" ]] || return 0
    done
    return 1
}

context_server() {
    KUBECONFIG="$1" kubectl config view -o "jsonpath={.clusters[?(@.name=='$2')].cluster.server}" 2>/dev/null
}

holds_context() {
    local file="$1" context="$2" cluster="$3"
    KUBECONFIG="$file" kubectl config get-contexts -o name 2>/dev/null | grep -qxF "$context" || return 1
    dns_cluster "$cluster" || return 0
    [[ "$(context_server "$file" "$context")" == https://*.gke.goog ]]
}

write_kubeconfig() {
    local file="$1" cluster="$2" location="$3" context="$4" one endpoint=()
    if holds_context "$file" "$context" "$cluster"; then
        echo "gcloud-sdk: $file already holds $context"
        return
    fi
    ! dns_cluster "$cluster" || endpoint=(--dns-endpoint)
    one="$(mktemp -d)"
    KUBECONFIG="$one/config" PATH="$GCLOUD_SDK_ROOT/google-cloud-sdk/bin:$PATH" \
        "$GCLOUD_SDK_BIN" container clusters get-credentials "$cluster" --location "$location" --project "$kube_project" "${endpoint[@]}"
    mkdir -p "$(dirname "$file")"
    install -m 600 "$one/config" "$file"
    rm -rf "$one"
    echo "gcloud-sdk: wrote $file ($context)"
}

kubeconfig="${KUBECONFIG:-$HOME/.kube/config}"
mkdir -p "$HOME/.kube"
[[ -d "$HOME/.kube/config.d" ]] || mkdir -m 700 "$HOME/.kube/config.d"
for entry in "${kube_clusters[@]}"; do
    read -r cluster location named <<<"$entry"
    [[ -n "$cluster" ]] || continue
    if [[ -z "$location" ]]; then
        echo "gcloud-sdk: KUBE_CLUSTERS entry '$entry' names no location; skipped" >&2
        continue
    fi
    context="gke_${kube_project}_${location}_${cluster}"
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
    KUBECONFIG="$kubeconfig" kubectl config use-context "$kube_default_context" >/dev/null
    echo "gcloud-sdk: kubectl current context $kube_default_context"
fi
