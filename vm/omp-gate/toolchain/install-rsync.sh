#!/usr/bin/env bash
set -euo pipefail

VERSION=3.5.1
SHA256=c55f9c9dc10fb8bec397b399a0fdded53cc9a2d8e30891bb0d63724d25c37bef

TOOLCHAIN=${TOOLCHAIN:-/data/toolchain}
[ $# -eq 0 ] || VERSION=$1
PREFIX="$TOOLCHAIN/rsync/$VERSION"

if [ ! -x "$PREFIX/bin/rsync" ]; then
	export TMPDIR=${TMPDIR:-/data/tmp}
	mkdir -p "$TMPDIR"
	TMP=$(mktemp -d "$TMPDIR/rsync-install-XXXXXX")
	trap 'rm -rf "$TMP"' EXIT
	(
		cd "$TMP"
		curl -fsSL -O "https://download.samba.org/pub/rsync/src/rsync-$VERSION.tar.gz"
		echo "$SHA256  rsync-$VERSION.tar.gz" | sha256sum -c -
		tar xzf "rsync-$VERSION.tar.gz"
		cd "rsync-$VERSION"
		./configure --prefix="$PREFIX" --disable-md2man >configure.log 2>&1 ||
			{ tail -20 configure.log >&2; exit 1; }
		make -j"$(nproc)" >build.log 2>&1 || { tail -20 build.log >&2; exit 1; }
		make install >install.log 2>&1
	)
fi

install -d "$TOOLCHAIN/bin"
ln -sfn "../rsync/$VERSION/bin/rsync" "$TOOLCHAIN/bin/rsync"

if [ "$(readlink -f /usr/local/bin/rsync 2>/dev/null)" != "$PREFIX/bin/rsync" ]; then
	if sudo -n true 2>/dev/null; then
		sudo ln -sfn "$PREFIX/bin/rsync" /usr/local/bin/rsync
	else
		echo "run as root: ln -sfn $PREFIX/bin/rsync /usr/local/bin/rsync" >&2
	fi
fi
echo "rsync    $("$TOOLCHAIN/bin/rsync" --version | head -1)  ($TOOLCHAIN/bin/rsync)"
