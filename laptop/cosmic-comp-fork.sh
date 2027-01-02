#!/bin/bash
set -euo pipefail

if ! apt-mark showhold 2>/dev/null | grep -qx cosmic-comp; then
    echo "Holding cosmic-comp package (patched fork installed)..."
    sudo apt-mark hold cosmic-comp
fi

if ! dpkg -V cosmic-comp 2>/dev/null | grep -q "/usr/bin/cosmic-comp$"; then
    echo "NOTE: /usr/bin/cosmic-comp is the stock build, not the patched fork."
    echo "  git clone -b sami https://github.com/sjawhar/cosmic-comp"
    echo "  cd cosmic-comp && mise x rust@1.95.0 -- cargo build --release --locked"
    echo "  sudo install -m 755 target/release/cosmic-comp /usr/bin/cosmic-comp"
fi
