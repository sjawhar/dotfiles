#!/usr/bin/env bash
# x1-proof (dispatch://INFRA-7414, slice X1; scratch branch only, never for main): scripts/agentbox's
# ensure_network and ensure_box_dns from this branch, against a real systemd-resolved and a real
# Docker on an ubuntu-24.04 runner (systemd 255, as sami-devbox). scripts/on-google-vm answers
# "Google VM" against the tests' metadata stub; nothing else is stubbed.
set -euo pipefail
step() { printf '\n== %s\n' "$*"; }
image=busybox:1.36
# The box resolves the name through the container's resolver, docker's embedded DNS at 127.0.0.11,
# which asks the --dns servers from inside the box's network namespace, as in an agent box.
lookup() { timeout 60 docker run --rm --network agentbox "${@:2}" "$image" nslookup "$1" 2>&1 || true; }
ensure() {
    DOTFILES_DIR="$PWD" AGENTBOX_IDENTITY_FILE=/nonexistent AGENTBOX_BOX='' \
        bash -c 'source scripts/agentbox; ensure_network; printf "%s\n" "${BOX_DNS_ARGS[@]}"'
}
resolved_run() { systemctl show -p InvocationID --value systemd-resolved; }

step "the runner"
systemctl --version | head -1
docker version --format 'docker {{.Server.Version}}'
echo "/etc/resolv.conf -> $(readlink -f /etc/resolv.conf)"
grep -E '^nameserver' /etc/resolv.conf
ls -la /etc/systemd/resolved.conf.d/ 2>&1 || true

step "a name only this host's resolver knows: /etc/hosts, which systemd-resolved answers from"
echo '10.9.9.9 x1-host-only.test' | sudo tee -a /etc/hosts >/dev/null
# resolved reads /etc/hosts again at most every few seconds; a restart reads it now.
sudo systemctl restart systemd-resolved
resolvectl query x1-host-only.test || { tail -3 /etc/hosts; journalctl -u systemd-resolved -n 20 --no-pager; exit 1; }

step "a Google VM, as scripts/on-google-vm decides it, against scripts/tests/gce_metadata_stub.py"
python3 scripts/tests/gce_metadata_stub.py 8790 2>/dev/null &
sleep 1
export GCE_METADATA_HOST=127.0.0.1:8790
scripts/on-google-vm && echo "scripts/on-google-vm: exit 0"
docker pull -q "$image"
docker network create agentbox >/dev/null

step "control: a box with today's servers (--dns 100.100.100.100 --dns 1.1.1.1) does not get the host's answer"
out="$(lookup x1-host-only.test --dns 100.100.100.100 --dns 1.1.1.1)"
printf '%s\n' "$out"
if grep -q 10.9.9.9 <<<"$out"; then echo "FAIL: the control got the host's answer"; exit 1; fi
echo "control: no 10.9.9.9, as expected"

step "the change: ensure_network, then ensure_box_dns, from this branch"
before="$(resolved_run)"
out="$(ensure)"
mapfile -t args <<<"$out"
echo "BOX_DNS_ARGS: ${args[*]}"
after="$(resolved_run)"
cat /etc/systemd/resolved.conf.d/agentbox-dns.conf
echo "systemd-resolved InvocationID: $before -> $after"
[[ "$before" != "$after" ]] || { echo "FAIL: systemd-resolved was not restarted"; exit 1; }
ss -Hlnu 'sport = :53'
journalctl -u systemd-resolved --no-pager -n 8 || true

step "a box with those servers gets the host's answer, and a public name's"
out="$(lookup x1-host-only.test "${args[@]}")"
printf '%s\n' "$out"
grep -q 10.9.9.9 <<<"$out" || { echo "FAIL: the box did not get the host's answer"; exit 1; }
out="$(lookup github.com "${args[@]}")"
printf '%s\n' "$out"
grep -A1 '^Name:' <<<"$out" | grep -qE '^Address: [0-9]+\.' || { echo "FAIL: the box did not resolve github.com"; exit 1; }

step "the next launch: the same servers, and systemd-resolved is not restarted"
out="$(ensure)"
echo "BOX_DNS_ARGS: ${out//$'\n'/ }"
again="$(resolved_run)"
echo "systemd-resolved InvocationID: $after -> $again"
[[ "$again" == "$after" ]] || { echo "FAIL: systemd-resolved was restarted again"; exit 1; }

step "not a Google VM (closed metadata port): today's servers"
out="$(GCE_METADATA_HOST=127.0.0.1:9 ensure)"
echo "BOX_DNS_ARGS: ${out//$'\n'/ }"
[[ "$out" == $'--dns\n100.100.100.100\n--dns\n1.1.1.1' ]] || { echo "FAIL: not today's servers"; exit 1; }

step "PASS"
