#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

BOX_ACCOUNT="dev-sjawhar@theorem-agent-infra.iam.gserviceaccount.com"
BOX_PROJECT="autoformalization"
BOX_CLIENT_ID="15c6fb2c-a770-43c9-840b-291d65265bae"
WIF_PROVIDER="projects/805240912354/locations/global/workloadIdentityPools/azure/providers/entra"
APP_ID_URI="https://management.azure.com/"
IMDS_URL="${GCLOUD_BOX_IMDS_URL:-http://169.254.169.254}/metadata/identity/oauth2/token?api-version=2018-02-01&resource=${APP_ID_URI}"
GCE_METADATA="http://${GCE_METADATA_HOST:-metadata.google.internal}/computeMetadata/v1"

GCLOUD_DIR="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}"
CRED_FILE="${GCLOUD_DIR}/box_credential_config.json"
ADC_FILE="${GCLOUD_DIR}/application_default_credentials.json"

box_identity_present() {
    local client_id
    client_id="$(curl -fsS -m 2 --noproxy '*' -H 'Metadata: true' "$IMDS_URL" 2>/dev/null | jq -r '.client_id // empty' 2>/dev/null)" || return 1
    [[ "$client_id" == "$BOX_CLIENT_ID" ]]
}

if "$(dirname "${BASH_SOURCE[0]}")/../scripts/on-google-vm"; then
    branch=google
    BOX_ACCOUNT="$(curl -fsS -m 5 --noproxy '*' -H 'Metadata-Flavor: Google' \
        "${GCE_METADATA}/instance/service-accounts/default/email" 2>/dev/null)" || BOX_ACCOUNT=""
    [[ "$BOX_ACCOUNT" == *@*.gserviceaccount.com ]] || {
        echo "gcloud-box: Google VM, but its metadata server names no service account (got '${BOX_ACCOUNT}'); attach one to the VM" >&2
        exit 1
    }
    echo "gcloud-box: Google VM: gcloud and ADC use ${BOX_ACCOUNT}, the account the metadata server at ${GCE_METADATA_HOST:-metadata.google.internal} serves"
elif box_identity_present; then
    branch=azure
    echo "gcloud-box: Azure VM with the box-sjawhar managed identity: gcloud and ADC use ${BOX_ACCOUNT} through workload identity federation"
else
    echo "gcloud-box: not a Google VM, and no box-sjawhar managed identity at Azure IMDS; nothing changed."
    exit 0
fi

GCLOUD=""
shim="$(readlink -f "$(dirname "${BASH_SOURCE[0]}")/../shims/gcloud")"
while IFS= read -r candidate; do
    [[ "$(readlink -f "$candidate")" == "$shim" ]] && continue
    GCLOUD="$candidate"
    break
done < <(type -ap gcloud)
[[ -n "$GCLOUD" ]] || GCLOUD="$HOME/.gcloud/google-cloud-sdk/bin/gcloud"
[[ -x "$GCLOUD" ]] || {
    echo "gcloud-box: box identity present but the Google Cloud SDK is not installed (looked on PATH and at $GCLOUD)" >&2
    exit 1
}

gc() {
    env -u GCLOUD_ACCOUNT -u CLOUDSDK_ACTIVE_CONFIG_NAME -u GOOGLE_APPLICATION_CREDENTIALS \
        -u CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE -u CLOUDSDK_AUTH_ACCESS_TOKEN_FILE \
        CLOUDSDK_CONFIG="$GCLOUD_DIR" CLOUDSDK_CORE_DISABLE_PROMPTS=1 "$GCLOUD" "$@"
}

mkdir -p "$GCLOUD_DIR"

ensure_box_configuration() {
    if [[ ! -f "${GCLOUD_DIR}/configurations/config_box" ]]; then
        gc config configurations create box --no-activate >/dev/null 2>&1
        gc --configuration box config set core/disable_file_logging true >/dev/null 2>&1
        echo "gcloud-box: created configuration box"
    fi
}

set_box_account_and_project() {
    if [[ "$(sed -n 's/^account[[:space:]]*=[[:space:]]*//p' "${GCLOUD_DIR}/configurations/config_box" 2>/dev/null)" != "$BOX_ACCOUNT" ]]; then
        gc --configuration box config set core/account "$BOX_ACCOUNT" >/dev/null 2>&1
        echo "gcloud-box: configuration box account -> ${BOX_ACCOUNT}"
    fi
    if [[ "$(gc --configuration box config get core/project 2>/dev/null)" != "$BOX_PROJECT" ]]; then
        gc --configuration box config set core/project "$BOX_PROJECT" >/dev/null 2>&1
        echo "gcloud-box: configuration box project -> ${BOX_PROJECT}"
    fi
}

if [[ "$branch" == google ]]; then
    if [[ -e "$CRED_FILE" ]]; then
        rm -f "$CRED_FILE"
        echo "gcloud-box: removed ${CRED_FILE} (the Azure branch's credential; a Google VM needs none)"
    fi

    "$(dirname "${BASH_SOURCE[0]}")/../scripts/gcloud-drop-azure-credential" "$GCLOUD_DIR" | sed 's/^/gcloud-box: /'

    ensure_box_configuration
    set_box_account_and_project
    for property in auth/credential_file_override auth/access_token_file; do
        if [[ -n "$(gc --configuration box config get "$property" 2>/dev/null)" ]]; then
            gc --configuration box config unset "$property" >/dev/null 2>&1
            echo "gcloud-box: configuration box ${property} unset"
        fi
    done
else
    tmp="$(mktemp)"
    trap 'rm -f "$tmp"' EXIT

    gc iam workload-identity-pools create-cred-config "$WIF_PROVIDER" \
        --service-account="$BOX_ACCOUNT" --azure --app-id-uri="$APP_ID_URI" \
        --output-file="$tmp" >/dev/null 2>&1
    cred_changed=no
    if ! cmp -s "$tmp" "$CRED_FILE"; then
        install -m 600 "$tmp" "$CRED_FILE"
        cred_changed=yes
        echo "gcloud-box: wrote ${CRED_FILE}"
    fi

    ensure_box_configuration
    stored="$(gc auth list --filter="account:${BOX_ACCOUNT}" --format='value(account)' 2>/dev/null)"
    if [[ "$cred_changed" == yes || "$stored" != "$BOX_ACCOUNT" ]]; then
        gc --configuration box auth login --cred-file="$CRED_FILE" >/dev/null 2>&1
        echo "gcloud-box: stored the ${BOX_ACCOUNT} credential in gcloud's credential store (from ${CRED_FILE})"
    fi
    set_box_account_and_project
fi

active="$(cat "${GCLOUD_DIR}/active_config" 2>/dev/null || true)"
if [[ "$active" != box ]]; then
    gc config configurations activate box >/dev/null 2>&1
    echo "gcloud-box: active configuration ${active:-none} -> box"
fi

if [[ "$branch" == google ]]; then
    if [[ -f "$ADC_FILE" ]]; then
        if [[ "$(jq -r '.type // empty' "$ADC_FILE" 2>/dev/null)" == external_account ]]; then
            rm -f "$ADC_FILE"
            echo "gcloud-box: removed ${ADC_FILE} (the Azure branch's external_account), so ADC is the metadata server"
        else
            echo "gcloud-box: ${ADC_FILE} holds a credential of type '$(jq -r '.type // "unreadable"' "$ADC_FILE" 2>/dev/null)': every Google library on this machine would act as it instead of ${BOX_ACCOUNT}. Not removing a login this did not write; remove it, then run this again." >&2
            exit 1
        fi
    fi
    echo "gcloud-box: gcloud and ADC act as ${BOX_ACCOUNT} from the metadata server; no credential file"
else
    if ! cmp -s "$CRED_FILE" "$ADC_FILE"; then
        if [[ -f "$ADC_FILE" && ! -e "${ADC_FILE}.pre-box" ]] &&
            [[ "$(jq -r '.type // empty' "$ADC_FILE" 2>/dev/null)" != external_account ]]; then
            cp -p "$ADC_FILE" "${ADC_FILE}.pre-box"
            echo "gcloud-box: kept the previous ADC as ${ADC_FILE}.pre-box"
        fi
        install -m 600 "$CRED_FILE" "$ADC_FILE"
        echo "gcloud-box: ADC -> ${BOX_ACCOUNT} (${ADC_FILE})"
    fi
    echo "gcloud-box: gcloud and ADC act as ${BOX_ACCOUNT}"
fi

