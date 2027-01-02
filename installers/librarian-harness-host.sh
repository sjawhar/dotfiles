#!/bin/bash
set -euo pipefail

HARNESS_OMP="18.13.3-sami.20261029-115123"

export PATH="$HOME/.dotfiles/bin:$HOME/.mise/shims:$PATH"
export MISE_DATA_DIR="${MISE_DATA_DIR:-$HOME/.mise}"
[[ "$MISE_DATA_DIR" = /* ]] || MISE_DATA_DIR="$PWD/$MISE_DATA_DIR"
user="${USER:-$(id -un)}"
if [ -d "/mnt/nvme/$user" ]; then
    export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/mnt/nvme/$user/cache/ms-playwright}"
fi
export PLAYWRIGHT_SKIP_BROWSER_GC=1

cd "$HOME"
if [ -n "${DOTFILES_INSTALL_LOCK_HELD:-}" ]; then
    mise install "github:sjawhar/oh-my-pi@$HARNESS_OMP"
else
    lock="$MISE_DATA_DIR/.dotfiles-install.lock"
    mkdir -p "$MISE_DATA_DIR"
    rc=0
    # shellcheck disable=SC2016
    DOTFILES_INSTALL_LOCK_HELD=1 flock -w 600 -E 75 "$lock" \
        bash -c 'rc=0; mise install "$1" || rc=$?; [ "$rc" != 75 ] || rc=1; exit "$rc"' bash \
        "github:sjawhar/oh-my-pi@$HARNESS_OMP" || rc=$?
    if [ "$rc" = 75 ]; then
        echo "librarian-harness-host: another install held $lock for 600 s; omp $HARNESS_OMP not installed" >&2
    fi
    [ "$rc" = 0 ] || exit "$rc"
fi
omp_bin="$MISE_DATA_DIR/installs/github-sjawhar-oh-my-pi/$HARNESS_OMP/bin/omp"
[ -x "$omp_bin" ] || { echo "librarian-harness-host: no $omp_bin after mise install" >&2; exit 1; }
echo "librarian-harness-host: omp $HARNESS_OMP at $omp_bin"

uv run --no-project --with playwright playwright install chromium
uv run --no-project --with playwright python - << 'PY'
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch()
    print("librarian-harness-host: Playwright Chromium", b.version, "launches")
    b.close()
PY
