#!/usr/bin/env bash
set -euo pipefail

TOOLCHAIN=${TOOLCHAIN:-/data/toolchain}
[ $# -ge 1 ] || { echo "usage: $(basename "$0") <version> [--make-default]" >&2; exit 2; }
VERSION=$1; shift
DEFAULT=0
while [ $# -gt 0 ]; do
	case $1 in
	--make-default) DEFAULT=1 ;;
	*) echo "unknown flag: $1" >&2; exit 2 ;;
	esac
	shift
done

ASSET=bun-linux-x64
BASE="https://github.com/oven-sh/bun/releases/download/bun-v${VERSION}"
TMP=$(mktemp -d "${TMPDIR:-/data/tmp}/bun-install-XXXXXX")
trap 'rm -rf "$TMP"' EXIT

cd "$TMP"
curl -fsSL -O "$BASE/SHASUMS256.txt"
curl -fsSL -O "$BASE/${ASSET}.zip"
grep " ${ASSET}.zip\$" SHASUMS256.txt >expected.txt
sha256sum -c expected.txt
unzip -q "${ASSET}.zip"

install -d "$TOOLCHAIN/bun/$VERSION/bin"
install -m 0755 "${ASSET}/bun" "$TOOLCHAIN/bun/$VERSION/bin/bun"
"$TOOLCHAIN/bun/$VERSION/bin/bun" --version

if [ "$DEFAULT" -eq 1 ]; then
	ln -sfn "../bun/$VERSION/bin/bun" "$TOOLCHAIN/bin/bun"
	ln -sfn "../bun/$VERSION/bin/bun" "$TOOLCHAIN/bin/bunx"
	echo "default is now $("$TOOLCHAIN/bin/bun" --version)"
	echo "update $TOOLCHAIN/MANIFEST.md with the new version and checksum"
fi
