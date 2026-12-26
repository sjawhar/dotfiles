#!/bin/bash
# Install gwscli, Google's Workspace CLI, from its Linux x86_64 binary pinned by version and SHA-256,
# and link it as bin/gwscli. shims/gwscli runs gws-accounts' bin/gwscli, which finds this binary past
# the shim on PATH and runs it on the selected account's token.
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# Google's download URL names no version, so a download can be another binary than the pinned one:
# the installer keeps the verified file and never downloads it again. To upgrade, download the
# binary, run its `version`, and change VERSION and SHA256_LINUX_X86_64 together.
VERSION=1.0.24.1047115588
SHA256_LINUX_X86_64=0df5230489498a73983fde3f1671068e801bee21ef93fc64dc6e186c902f0150
URL_LINUX_X86_64=https://dl.google.com/workspace-cli/linux/gwscli

os="$(uname -s)"
arch="$(uname -m)"
if [[ "$os" != Linux || "$arch" != x86_64 ]]; then
    echo "gwscli: no pinned binary for $os $arch; gwscli not installed" >&2
    exit 0
fi

# Under $HOME, not XDG_DATA_HOME: a session can point XDG_DATA_HOME at another home, and the link in
# bin/ serves every session.
kept_dir="${HOME}/.local/share/gwscli/${VERSION}"
kept="${kept_dir}/gwscli"

# glog writes its log file and link to GOOGLE_LOG_DIR, else TEST_TMPDIR, else TMPDIR. Each `version` sets all three to
# this private directory, made in the caller's TMPDIR; the EXIT trap removes it and any download's temporary file.
private_tmp="$(mktemp -d)"
tmp=""
trap 'rm -rf -- "$private_tmp"; [[ -z "$tmp" ]] || rm -f -- "$tmp"' EXIT

# check_version FILE NAME OUTCOME: run `FILE version`. Unless it exits 0 and prints the pinned version, say so, naming
# NAME (the file or download the reader can act on, not a temporary path) and OUTCOME (what this run did), and exit 1.
# Only a binary that ran and printed another version shows that the pins disagree: one that exited non-zero may be the
# pinned binary, unable to run here.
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
    # In the kept file's directory, so the mv below is one rename.
    tmp="$(mktemp "${kept_dir}/.gwscli.XXXXXX")"
    curl -fsSL --retry 3 -o "$tmp" "$URL_LINUX_X86_64"
    actual="$(sha256sum "$tmp" | cut -d' ' -f1)"
    if [[ "$actual" != "$SHA256_LINUX_X86_64" ]]; then
        echo "gwscli: $URL_LINUX_X86_64 now serves another binary than the pinned version $VERSION (SHA-256 $actual, expected $SHA256_LINUX_X86_64); kept nothing. Run its \`version\`, and change VERSION and SHA256_LINUX_X86_64 in installers/gwscli.sh together" >&2
        exit 1
    fi
    chmod 755 "$tmp"
    # Before the rename, so a download refused for its version is not kept either.
    check_version "$tmp" "the download from $URL_LINUX_X86_64" "kept nothing"
    mv -f -T -- "$tmp" "$kept"
fi

mkdir -p "${DOTFILES_DIR}/bin"
ensure_link "$kept" "${DOTFILES_DIR}/bin/gwscli"
