#!/bin/bash
set -euo pipefail

# Forked cosmic-greeter: an empty password submit restarts the PAM conversation,
# so the YubiKey/fingerprint window is live again. pam_u2f listens for a touch only
# about 30 s from the start of each conversation, and both screens start it as soon
# as they appear. On the lock screen, Escape or clicking away from the password
# field also restarts it. Stock behavior offers the key again only after a failed
# password.
#
# Fork:      https://github.com/sjawhar/cosmic-greeter  (restart-auth-conversation)
# Upstream:  https://github.com/pop-os/cosmic-greeter/issues/99 (open).
#            https://github.com/pop-os/cosmic-greeter/pull/493, an earlier version of
#            the lock-screen fix, closed unmerged on 2026-12-15. Pop does not accept
#            AI-written PRs, so the fork carries the fix until Pop ships an equivalent.
# Stock binary backed up at /usr/bin/cosmic-greeter.stock; rollback from a TTY:
#   sudo install -m 755 /usr/bin/cosmic-greeter.stock /usr/bin/cosmic-greeter
#
# Moving the fork to a newer Pop revision: install that package version first,
# refresh the .stock backup, rebase the branch onto the revision the package was
# built from (the last field of its version), then reinstall the fork binary.
#
# Once Pop ships an equivalent:
#   sudo apt-mark unhold cosmic-greeter && sudo apt-get upgrade cosmic-greeter
#   then delete this installer and its line in laptop/install.sh.

# Package held so Pop updates don't clobber the patched binary.
if ! apt-mark showhold 2>/dev/null | grep -qx cosmic-greeter; then
    echo "Holding cosmic-greeter package (patched fork installed)..."
    sudo apt-mark hold cosmic-greeter
fi

# dpkg -V reports a checksum mismatch on /usr/bin/cosmic-greeter when the fork
# build is installed. No mismatch = stock binary = the fork needs (re)installing.
if ! dpkg -V cosmic-greeter 2>/dev/null | grep -q "/usr/bin/cosmic-greeter$"; then
    echo "NOTE: /usr/bin/cosmic-greeter is the stock build, not the patched fork."
    echo "  git clone -b restart-auth-conversation https://github.com/sjawhar/cosmic-greeter"
    echo "  cd cosmic-greeter && mise x rust@1.95.0 -- cargo build --release --locked"
    echo "  sudo test -e /usr/bin/cosmic-greeter.stock || sudo install -m 755 /usr/bin/cosmic-greeter /usr/bin/cosmic-greeter.stock"
    echo "  sudo install -m 755 target/release/cosmic-greeter /usr/bin/cosmic-greeter"
fi
