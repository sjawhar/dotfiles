#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

VERSION=1.0.24.1047115588
SHA256_LINUX_X86_64=0df5230489498a73983fde3f1671068e801bee21ef93fc64dc6e186c902f0150
URL_LINUX_X86_64=https://dl.google.com/workspace-cli/linux/gwscli

os="$(uname -s)"
arch="$(uname -m)"
if [[ "$os" != Linux || "$arch" != x86_64 ]]; then
    echo "gwscli: no pinned binary for $os $arch; gwscli not installed" >&2
    exit 0
fi

kept_dir="${HOME}/.local/share/gwscli/${VERSION}"
kept="${kept_dir}/gwscli"

private_tmp="$(mktemp -d)"
tmp=""
trap 'rm -rf -- "$private_tmp"; [[ -z "$tmp" ]] || rm -f -- "$tmp"' EXIT

check_version() {
    local file="$1" name="$2" outcome="$3" printed status=0
    printed="$(TMPDIR="$private_tmp" TEST_TMPDIR="$private_tmp" GOOGLE_LOG_DIR="$private_tmp" GWSCLI_TELEMETRY_ENABLED=0 "$file" version)" || status=$?
    if (( status != 0 )); then
        echo "gwscli: \`version\` of $name exited $status and printed '$printed': the binary did not run or failed; $outcome. Its SHA-256 is the pinned one, so the pins may be right: check that a file in $kept_dir can run (its execute bit, a noexec mount)" >&2
        exit 1
    fi
    if [[ "$printed" != "gwscli version $VERSION" ]]; then
        echo "gwscli: \`version\` of $name exited 0 and printed '$printed', not 'gwscli version $VERSION'; $outcome. VERSION and SHA256_LINUX_X86_64 in installers/gwscli.sh must name the same binary: change them together" >&2
        exit 1
    fi
}

if [[ -e "$kept" ]]; then
    actual="$(sha256sum "$kept" | cut -d' ' -f1)"
    if [[ "$actual" != "$SHA256_LINUX_X86_64" ]]; then
        echo "gwscli: SHA-256 of $kept is $actual, expected $SHA256_LINUX_X86_64; changed nothing. Delete it and run this again while Google still serves version $VERSION, else change VERSION and SHA256_LINUX_X86_64 in installers/gwscli.sh to the binary Google serves now" >&2
        exit 1
    fi
    check_version "$kept" "$kept" "changed nothing"
else
    mkdir -p "$kept_dir"
    tmp="$(mktemp "${kept_dir}/.gwscli.XXXXXX")"
    curl -fsSL --retry 3 -o "$tmp" "$URL_LINUX_X86_64"
    actual="$(sha256sum "$tmp" | cut -d' ' -f1)"
    if [[ "$actual" != "$SHA256_LINUX_X86_64" ]]; then
        echo "gwscli: $URL_LINUX_X86_64 now serves another binary than the pinned version $VERSION (SHA-256 $actual, expected $SHA256_LINUX_X86_64); kept nothing. Run its \`version\`, and change VERSION and SHA256_LINUX_X86_64 in installers/gwscli.sh together" >&2
        exit 1
    fi
    chmod 755 "$tmp"
    check_version "$tmp" "the download from $URL_LINUX_X86_64" "kept nothing"
    mv -f -T -- "$tmp" "$kept"
fi

mkdir -p "${DOTFILES_DIR}/bin"
ensure_link "$kept" "${DOTFILES_DIR}/bin/gwscli"
