#!/bin/bash
# INFRA-7414 X1, sjawhar/dotfiles#485: a throwaway Google VM runs scripts/tests/test_agentbox_dns.py
# and x1-vm-proof.sh (this VM's metadata key x1-proof) at each head of the pull request. Output goes
# to serial ports 1 and 2 and /var/log/x1-proof.log. It runs once, at the first boot.
[[ -e /var/log/x1-proof.log ]] && exit 0
exec > >(tee -a /var/log/x1-proof.log /dev/ttyS0 >/dev/ttyS1) 2>&1
set -u
say() { printf 'X1 %s\n' "$*"; }
say "begin $(date -u +%FT%TZ) on $(hostname)"
say "$(. /etc/os-release && echo "$PRETTY_NAME"); $(systemctl --version | head -1); /etc/resolv.conf -> $(readlink -f /etc/resolv.conf), nameserver $(awk '$1 == "nameserver" { print $2 }' /etc/resolv.conf | paste -sd' ' -)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq docker.io git jq python3-pytest >/dev/null || { say "FAIL apt-get"; exit 1; }
systemctl enable --now docker
useradd -m -s /bin/bash x1
usermod -aG docker x1
printf 'x1 ALL=(ALL) NOPASSWD:ALL\n' >/etc/sudoers.d/x1 && chmod 0440 /etc/sudoers.d/x1
loginctl enable-linger x1
for _ in $(seq 30); do [[ -d "/run/user/$(id -u x1)" ]] && break; sleep 1; done
say "docker $(docker version --format '{{.Server.Version}}'); /run/user/$(id -u x1) $([[ -d /run/user/$(id -u x1) ]] && echo present || echo MISSING)"
docker pull -q busybox:1.36 >/dev/null || say "FAIL docker pull"
curl -fsS -H 'Metadata-Flavor: Google' http://169.254.169.254/computeMetadata/v1/instance/attributes/x1-proof >/home/x1/x1-vm-proof.sh
chown x1: /home/x1/x1-vm-proof.sh
sudo -u x1 -H git clone -q https://github.com/sjawhar/dotfiles /home/x1/dotfiles
sudo -u x1 -H git -C /home/x1/dotfiles fetch -q origin INFRA-7414/x1-agentbox-dns
cd /home/x1/dotfiles || { say "FAIL clone"; exit 1; }
say "scripts/on-google-vm (the VM's own metadata server): $(sudo -u x1 -H scripts/on-google-vm && echo 'exit 0' || echo 'exit 1')"
for head in 3a4624b1 3728e3ce a28ff4f1 ac97c30a; do
    sudo -u x1 -H git checkout -q --detach "$head"
    say "== scripts/tests/test_agentbox_dns.py at $head"
    sudo -u x1 -H env PYTHONPATH=. python3 -m pytest -q -p no:cacheprovider -rfE scripts/tests/test_agentbox_dns.py 2>&1 \
        | grep -E '^(FAILED|ERROR) |[0-9]+ (passed|failed)' | cut -c1-220 | sed 's/^/X1   /'
done
reset_resolver() {
    rm -f /etc/systemd/resolved.conf.d/agentbox-dns.conf
    systemctl restart systemd-resolved
    say "-- drop-in removed and systemd-resolved restarted, before the next run"
}
for head in 3a4624b1 3728e3ce ac97c30a; do
    sudo -u x1 -H git checkout -q --detach "$head"
    say "== box proof at $head"
    [[ "$head" == ac97c30a ]] && reset_resolver
    sudo -u x1 -H bash /home/x1/x1-vm-proof.sh "$head"
done
say "== box proof at ac97c30a, the next launch (the drop-in is current)"
sudo -u x1 -H bash /home/x1/x1-vm-proof.sh ac97c30a
reset_resolver
say "== box proof at ac97c30a, two launches at once"
sudo -u x1 -H bash /home/x1/x1-vm-proof.sh ac97c30a race
say "end $(date -u +%FT%TZ)"
