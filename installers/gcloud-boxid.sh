#!/bin/bash
set -euo pipefail

here="$(dirname "${BASH_SOURCE[0]}")"
BOXID_DIR="${GCLOUD_BOXID_DIR:-/mnt/nvme/$(id -un)/boxid}"
KUBE_CONTEXT=gke_theorem-agent-infra_us-west1_dispatch
MANAGER_KUBE_CONTEXT=gke_theorem-agent-infra_us-central1_theorem-multikueue

if ! "$here/../scripts/on-google-vm"; then
    echo "gcloud-boxid: not a Google VM; nothing changed."
    exit 0
fi
if [[ ! -d "$(dirname "$BOXID_DIR")" ]]; then
    echo "gcloud-boxid: no $(dirname "$BOXID_DIR"); nothing changed."
    exit 0
fi
[[ -d "$BOXID_DIR" ]] || mkdir -m 700 "$BOXID_DIR"

CLOUDSDK_CONFIG="$BOXID_DIR/gcloud-box" bash "$here/gcloud-box.sh" | sed 's/^gcloud-box:/gcloud-boxid: gcloud-box:/'

listed="$(kubectl --kubeconfig "$HOME/.kube/config" config get-contexts -o name)"
new="$(mktemp -d)"
trap 'rm -rf "$new"' EXIT
(umask 077 && kubectl --kubeconfig "$HOME/.kube/config" config view --minify --flatten --context "$KUBE_CONTEXT" >"$new/config")
written="context $KUBE_CONTEXT"
if grep -qxF "$MANAGER_KUBE_CONTEXT" <<<"$listed"; then
    (
        umask 077
        kubectl --kubeconfig "$HOME/.kube/config" config view --minify --flatten --context "$MANAGER_KUBE_CONTEXT" >"$new/manager"
        KUBECONFIG="$new/config:$new/manager" kubectl config view --flatten >"$new/both"
    )
    mv -f "$new/both" "$new/config"
    written="contexts $KUBE_CONTEXT, the current one, and $MANAGER_KUBE_CONTEXT"
else
    echo "gcloud-boxid: ~/.kube/config has no context $MANAGER_KUBE_CONTEXT; run installers/gcloud-sdk.sh, then this installer again"
fi
if ! cmp -s "$new/config" "$BOXID_DIR/infra-kubeconfig"; then
    install -m 600 "$new/config" "$BOXID_DIR/infra-kubeconfig"
    echo "gcloud-boxid: wrote $BOXID_DIR/infra-kubeconfig ($written)"
fi
echo "gcloud-boxid: $BOXID_DIR/gcloud-box and $BOXID_DIR/infra-kubeconfig act as the account the metadata server serves"
