#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

VERSION=1.0.24.1047115588
SHA256_LINUX_X86_64=0df5230489498a73983fde3f1671068e801bee21ef93fc64dc6e186c902f0150
URL_LINUX_X86_64=https://dl.google.com/workspace-cli/linux/gwscli
SHA256_LINUX_ARM64=ef4d2565c8be64e18ac7d05601d96ace12075df281acf6a55e55b48e5489fbce
URL_LINUX_ARM64=https://dl.google.com/workspace-cli/linux_arm64/gwscli
SHA256_MACOS_ARM64=a293341ce2a6e4bde7dde03ab9f7f94e4a1981b7578e90123864ea9e22ce7117
URL_MACOS_ARM64=https://dl.google.com/workspace-cli/macos_silicon/gwscli
SHA256_MACOS_X86_64=9f36df74199ab0399d4753e036bc31afbc704fe2339b16729df430ad7d3ea0f8
URL_MACOS_X86_64=https://dl.google.com/workspace-cli/macos_intel/gwscli

os="$(uname -s)"
arch="$(uname -m)"
if [[ "$os" == Darwin && "$(sysctl -n sysctl.proc_translated 2>/dev/null)" == 1 ]]; then
    arch=arm64
fi
case "$os $arch" in
    "Linux x86_64") pin=SHA256_LINUX_X86_64 sha="$SHA256_LINUX_X86_64" url="$URL_LINUX_X86_64" ;;
    "Linux aarch64" | "Linux arm64") pin=SHA256_LINUX_ARM64 sha="$SHA256_LINUX_ARM64" url="$URL_LINUX_ARM64" ;;
    "Darwin arm64") pin=SHA256_MACOS_ARM64 sha="$SHA256_MACOS_ARM64" url="$URL_MACOS_ARM64" ;;
    "Darwin x86_64") pin=SHA256_MACOS_X86_64 sha="$SHA256_MACOS_X86_64" url="$URL_MACOS_X86_64" ;;
    *)
        echo "gwscli: no pinned binary for $os $arch; gwscli not installed" >&2
        exit 0
        ;;
esac

sha256() {
    if command -v sha256sum >/dev/null; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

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
        echo "gwscli: \`version\` of $name exited 0 and printed '$printed', not 'gwscli version $VERSION'; $outcome. VERSION and $pin in installers/gwscli.sh must name the same binary: change them together" >&2
        exit 1
    fi
}

if [[ -e "$kept" ]]; then
    actual="$(sha256 "$kept")"
    if [[ "$actual" != "$sha" ]]; then
        echo "gwscli: SHA-256 of $kept is $actual, expected $sha; changed nothing. Delete it and run this again while Google still serves version $VERSION, else change VERSION and the SHA-256 pins in installers/gwscli.sh to the binaries Google serves now" >&2
        exit 1
    fi
    check_version "$kept" "$kept" "changed nothing"
else
    mkdir -p "$kept_dir"
    tmp="$(mktemp "${kept_dir}/.gwscli.XXXXXX")"
    curl -fsSL --retry 3 -o "$tmp" "$url"
    actual="$(sha256 "$tmp")"
    if [[ "$actual" != "$sha" ]]; then
        echo "gwscli: $url now serves another binary than the pinned version $VERSION (SHA-256 $actual, expected $sha); kept nothing. Run its \`version\`, and change VERSION and the SHA-256 pins in installers/gwscli.sh together" >&2
        exit 1
    fi
    chmod 755 "$tmp"
    check_version "$tmp" "the download from $url" "kept nothing"
    mv -f -- "$tmp" "$kept"
fi

mkdir -p "${DOTFILES_DIR}/bin"
ensure_link "$kept" "${DOTFILES_DIR}/bin/gwscli"
