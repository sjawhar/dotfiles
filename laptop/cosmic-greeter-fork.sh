#!/bin/bash
set -euo pipefail

if ! apt-mark showhold 2>/dev/null | grep -qx cosmic-greeter; then
    echo "Holding cosmic-greeter package (patched fork installed)..."
    sudo apt-mark hold cosmic-greeter
fi

if ! dpkg -V cosmic-greeter 2>/dev/null | grep -q "/usr/bin/cosmic-greeter$"; then
    echo "NOTE: /usr/bin/cosmic-greeter is the stock build, not the patched fork."
    echo "  git clone -b restart-auth-conversation https://github.com/sjawhar/cosmic-greeter"
    echo "  cd cosmic-greeter && mise x rust@1.95.0 -- cargo build --release --locked"
    echo "  sudo install -m 755 target/release/cosmic-greeter /usr/bin/cosmic-greeter"
fi
