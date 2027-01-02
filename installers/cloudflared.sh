#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

VERSION=2026.12.0
PREFERENCES=/etc/apt/preferences.d/cloudflared.pref
INSTALL_ROOT="${INSTALL_ROOT:-}"

has_pinned_version() {
    local version
    version="$(cloudflared --version 2>/dev/null || true)"
    [[ "$version" =~ (^|[[:space:]])${VERSION}([[:space:]]|$) ]]
}

if has_pinned_version; then
    exit 0
fi

SHA256_AMD64=463f9762f77350d19cccfa2e8a518f7d69465af9532ef68427c6d1f740c5417d
SHA256_ARM64=d31aef9629b7cd0157baba418cb56f62ef1100e4fca4509cbb6c84ff392f7efe

arch="$(dpkg --print-architecture)"
case "$arch" in
    amd64) expected=$SHA256_AMD64 ;;
    arm64) expected=$SHA256_ARM64 ;;
    *)
        echo "cloudflared: no release file for architecture $arch; stop" >&2
        exit 1
        ;;
esac

tmp_dir="$(mktemp -d)"
trap 'rm -rf -- "$tmp_dir"' EXIT
deb="$tmp_dir/cloudflared-linux-$arch.deb"
curl -fsSL --retry 3 -o "$deb" "https://github.com/cloudflare/cloudflared/releases/download/$VERSION/cloudflared-linux-$arch.deb"
actual="$(sha256sum "$deb" | cut -d' ' -f1)"
if [[ "$actual" != "$expected" ]]; then
    echo "cloudflared: SHA-256 of cloudflared-linux-$arch.deb is $actual, expected $expected; installed nothing" >&2
    exit 1
fi

preferences="${INSTALL_ROOT}${PREFERENCES}"
sudo mkdir -p "$(dirname "$preferences")"
sudo tee "$preferences" >/dev/null <<EOF
# Pinned by installers/cloudflared.sh; to upgrade, change VERSION, SHA256_AMD64 and SHA256_ARM64 there.
Package: cloudflared
Pin: version $VERSION
Pin-Priority: 1001
EOF
sudo chmod 0644 "$preferences"

sudo dpkg -i "$deb"

if ! has_pinned_version; then
    echo "cloudflared: installed version is not $VERSION" >&2
    exit 1
fi
