#!/usr/bin/env bash
# x1-vm-proof.sh HEAD [race] (dispatch://INFRA-7414, X1): on a Google VM, from a sjawhar/dotfiles
# checkout at HEAD, start a box the way that head's scripts/agentbox starts one: the real cmd_new,
# ensure_network, scripts/on-google-vm against the VM's own metadata server, sudo, systemd-resolved
# and Docker. Only the host steps the unit tests also skip are no-ops (image build, forwarders,
# mounts, clone, close), and the box's own `docker run` becomes, on the same network and with the
# same --dns servers, one busybox nslookup per name. With `race`, two launches start at once.
set -euo pipefail
head="$1" mode="${2:-one}"
say() { printf 'X1 [%s] %s\n' "$head" "$*"; }
md() { curl -fsS -H 'Metadata-Flavor: Google' "http://169.254.169.254/computeMetadata/v1/$1"; }
zone="$(md instance/zone)" && zone="${zone##*/}"
own="$(hostname -s).$zone.c.$(md project/project-id).internal"
work="$(mktemp -d)"
mkdir -p "$work/bin" "$work/src/repo1" "$work/home/.config"
cat >"$work/bin/docker" <<'DOCKER'
#!/bin/bash
case "$1 ${2:-}" in
    "network inspect" | "network create") exec /usr/bin/docker "$@" ;;
esac
[[ "$1" == run ]] || exit 0
exec >>"$X1_OUT" 2>&1
shift
net="" dns=()
while (( $# )); do
    case "$1" in
        --network) net="$2"; shift ;;
        --dns) dns+=(--dns "$2"); shift ;;
    esac
    shift
done
echo "box: docker run --network $net ${dns[*]}"
for name in $X1_NAMES; do
    out="$(timeout 60 /usr/bin/docker run --rm --network "$net" "${dns[@]}" busybox:1.36 nslookup "$name" 2>&1 || true)"
    got="$(awk '/^Name:/ { getline; if ($1 == "Address:") print $2 }' <<<"$out" | sort -u | paste -sd, -)"
    host="$(getent ahostsv4 "$name" | awk '{ print $1 }' | sort -u | paste -sd, -)"
    if [[ -n "$got" ]]; then
        echo "lookup $name: answered $got; the host's answer $host; same: $([[ "$got" == "$host" ]] && echo yes || echo no)"
    else
        echo "lookup $name: FAILED: $(grep -m1 -E "can't find|timed out|unreachable" <<<"$out" || echo "no answer")"
    fi
done
DOCKER
printf '#!/bin/bash\nexit 0\n' >"$work/bin/git"
printf '#!/bin/bash\necho none\nexit 1\n' >"$work/bin/agent-secrets"
chmod +x "$work/bin/"*
launch() {
    : >"$1"
    env X1_OUT="$1" X1_NAMES="metadata.google.internal $own github.com" PATH="$work/bin:$PATH" HOME="$work/home" \
        DOTFILES_DIR="$PWD" AGENTBOX_SRC="$work/src" AGENTBOX_BOXES="$work/boxes" AGENTBOX_DISK=0 \
        AGENTBOX_DISKS="$work/disks" AGENTBOX_EXITS="$work/exits.tsv" AGENTBOX_IDENTITY_FILE=/nonexistent \
        AGENTBOX_BOX='' AGENT_SECRETS_URL=https://broker.example \
        bash -c 'source scripts/agentbox
image_tag() { echo agentbox:x1; }; build_image() { :; }; ensure_forwarders() { :; }
check_box_disk_space() { :; }; mount_args() { :; }; clone_checkout() { :; }; close_box() { :; }
collect_start() { :; }
cmd_new repo1 -- true' 2>&1 | grep -E '^agentbox: (systemd|could|another|cannot)' >>"$1" || true
}
say "head $(git rev-parse --short=8 HEAD); own name $own"
# A restart just before this run (the caller's reset) falls in an earlier second than $since.
sleep 2
since="$(date +%s)"
if [[ "$mode" == race ]]; then
    launch "$work/a" &
    launch "$work/b" &
    wait
    sed "s/^/X1 [$head launch a] /" "$work/a"
    sed "s/^/X1 [$head launch b] /" "$work/b"
else
    launch "$work/a"
    sed "s/^/X1 [$head] /" "$work/a"
fi
restarts="$(sudo journalctl -u systemd-resolved --since "@$since" -o cat | grep -c '^Started systemd-resolved' || true)"
say "systemd-resolved restarts during this run: $restarts"
say "drop-in: $(sudo cat /etc/systemd/resolved.conf.d/agentbox-dns.conf 2>/dev/null | grep -v '^#' | paste -sd' ' - || true)"
say "listening on :53: $(ss -Hlnu 'sport = :53' | awk '{ print $4 }' | paste -sd' ' -)"
rm -rf "$work"
