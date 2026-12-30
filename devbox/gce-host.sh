#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../installers/lib.sh"
# shellcheck source=scripts/overlay-env.sh
. "${DOTFILES_DIR}/scripts/overlay-env.sh"

DEVBOX_DIR="${DOTFILES_DIR}/devbox"
DEVBOX_UID=1000

die() {
    echo "gce-host.sh: $*" >&2
    exit 1
}

((EUID == 0)) || die "run with sudo"
"${DOTFILES_DIR}/scripts/on-google-vm" || die "not a Google Compute Engine VM (scripts/on-google-vm); this layer is for one"
devbox_user="$(getent passwd "$DEVBOX_UID" | cut -d: -f1)"
[[ -n "$devbox_user" ]] || die "no user with uid $DEVBOX_UID"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
packages=(
    mdadm xfsprogs nvme-cli python3 libblkid1
    unzip tmux inotify-tools libpcsclite1 jq
    socat e2fsprogs
    build-essential pkg-config libssl-dev
    rsync sqlite3 zstd git-lfs
    python3-pip python3-venv python-is-python3
    opam m4 bubblewrap libgmp-dev
    gdb stress-ng keyutils libuv1-dev postgresql-client postgresql-16
    xvfb qemu-utils qemu-system-x86
    sysstat
    libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 libgbm1 libxkbcommon0
    libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libasound2t64 libpango-1.0-0 libcairo2
)
kernel_flavour="$(uname -r)"
kernel_flavour="${kernel_flavour##*-}"
packages+=("linux-headers-$(uname -r)")
if apt-cache show "linux-headers-${kernel_flavour}" >/dev/null 2>&1; then
    packages+=("linux-headers-${kernel_flavour}")
fi
install -d -m 0755 /etc/postgresql-common/createcluster.d
printf 'create_main_cluster = false\n' >/etc/postgresql-common/createcluster.d/no-main-cluster.conf
missing=()
for p in "${packages[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' || missing+=("$p")
done
if ((${#missing[@]})); then
    apt-get install -y --no-install-recommends "${missing[@]}"
else
    echo "gce-host.sh: every package already installed"
fi

bwrap_profile=/etc/apparmor.d/bwrap
if ! cmp -s "$DEVBOX_DIR/apparmor-bwrap" "$bwrap_profile" \
    || ! grep -qx 'bwrap (unconfined)' /sys/kernel/security/apparmor/profiles; then
    install -m 0644 "$DEVBOX_DIR/apparmor-bwrap" "$bwrap_profile"
    apparmor_parser -r "$bwrap_profile"
    echo "gce-host.sh: installed and loaded $bwrap_profile"
else
    echo "gce-host.sh: $bwrap_profile unchanged and loaded"
fi

for name in state cold; do
    dev="/dev/disk/by-id/google-$name"
    for _ in $(seq 600); do
        [[ "$(blkid -p -s TYPE -o value "$dev" 2>/dev/null || true)" == xfs ]] && break
        sleep 1
    done
    [[ "$(blkid -p -s TYPE -o value "$dev" 2>/dev/null || true)" == xfs ]] \
        || die "$dev holds no XFS after 10 min: has the VM's startup script run? (journalctl -u google-startup-scripts)"
done

# gce-disks binds each lane DEVBOX_LANE_BINDS names (space-joined; /NAME from /mnt/nvme/NAME). It runs
# as root at boot, before a checkout is sure to be readable, so the value goes from the private
# overlay to the file its unit reads (EnvironmentFile=). A value the caller sets wins. With neither,
# the file an earlier install wrote stays as it is, and with no file no lane is bound.
gce_disks_defaults=/etc/default/gce-disks
if [[ -n "${DEVBOX_LANE_BINDS:-}" ]] || DEVBOX_LANE_BINDS="$(dotfiles_overlay_value DEVBOX_LANE_BINDS)"; then
    [[ "$DEVBOX_LANE_BINDS" =~ ^[A-Za-z0-9._\ -]*$ ]] \
        || die "DEVBOX_LANE_BINDS holds a character other than letters, digits, '.', '_', '-' and spaces: $DEVBOX_LANE_BINDS"
    lanes="$DEVBOX_LANE_BINDS"
    printf '%s\n' "# The lanes gce-disks binds from the state disk, written by devbox/gce-host.sh." \
        "DEVBOX_LANE_BINDS=\"$lanes\"" >"$gce_disks_defaults.new"
    chmod 644 "$gce_disks_defaults.new"
    mv -f "$gce_disks_defaults.new" "$gce_disks_defaults"
    echo "gce-host.sh: $gce_disks_defaults: DEVBOX_LANE_BINDS=\"$lanes\""
else
    dotfiles_overlay_missing "DEVBOX_LANE_BINDS (the lanes gce-disks binds from the state disk)"
    if [[ -f "$gce_disks_defaults" ]]; then
        lanes="$(sed -nE 's/^DEVBOX_LANE_BINDS="?([^"]*)"?$/\1/p' "$gce_disks_defaults")"
        echo "gce-host.sh: $gce_disks_defaults stays as an earlier install wrote it: DEVBOX_LANE_BINDS=\"$lanes\""
    else
        lanes=""
        echo "gce-host.sh: no $gce_disks_defaults, so gce-disks binds no lane"
    fi
fi

home_was_bound=""
mountpoint -q /home && home_was_bound=1
install -m 755 "$DEVBOX_DIR/gce-disks" /usr/local/sbin/gce-disks
install -m 644 "$DEVBOX_DIR/gce-disks.service" /etc/systemd/system/gce-disks.service
for unit in gce-disks-ready.target gce-disks-trash.service; do
    install -m 644 "$DEVBOX_DIR/$unit" "/etc/systemd/system/$unit"
done
for unit in "user@${DEVBOX_UID}.service" docker.service containerd.service sysbox-mgr.service; do
    install -d -m 755 "/etc/systemd/system/${unit}.d"
    install -C -m 644 "$DEVBOX_DIR/gce-disks-ready.conf" "/etc/systemd/system/${unit}.d/50-gce-disks-ready.conf"
done
systemctl daemon-reload
systemctl enable gce-disks.service gce-disks-trash.service
systemctl restart gce-disks.service || {
    journalctl -u gce-disks.service -b --no-pager -n 50 >&2
    die "gce-disks.service failed (above)"
}
read -ra lane_mounts <<<"$lanes"
for m in /mnt/nvme /mnt/durable /mnt/scratch /home "${lane_mounts[@]/#//}"; do findmnt -no TARGET,SOURCE,FSTYPE --mountpoint "$m"; done
for m in /tmp /var/tmp; do findmnt -no TARGET,SOURCE,FSTYPE --mountpoint "$m" || echo "$m: the boot disk's until the next boot"; done
swapon --show

journald_conf=/etc/systemd/journald.conf.d/50-devbox.conf
journald_old=/etc/systemd/journald.conf.d/50-sami-devbox.conf
if [[ -e "$journald_old" ]] || ! cmp -s "$DEVBOX_DIR/journald-cap.conf" "$journald_conf"; then
    install -D -m 644 "$DEVBOX_DIR/journald-cap.conf" "$journald_conf"
    rm -f "$journald_old"
    systemctl restart systemd-journald.service
fi
journalctl --disk-usage

install -m 644 "$DEVBOX_DIR/logrotate-rsyslog" /etc/logrotate.d/rsyslog
logrotate_timer=/etc/systemd/system/logrotate.timer.d/50-hourly.conf
if ! cmp -s "$DEVBOX_DIR/logrotate-hourly.conf" "$logrotate_timer"; then
    install -D -m 644 "$DEVBOX_DIR/logrotate-hourly.conf" "$logrotate_timer"
    systemctl daemon-reload
    systemctl restart logrotate.timer
fi

install -d -m 755 /mnt/nvme/root-perf-buildid
install -m 644 "$DEVBOX_DIR/perfconfig" /root/.perfconfig

for unit in tailscaled ssh; do
    nofile_conf="/etc/systemd/system/${unit}.service.d/60-nofile.conf"
    cmp -s "$DEVBOX_DIR/nofile.conf" "$nofile_conf" && continue
    install -D -m 644 "$DEVBOX_DIR/nofile.conf" "$nofile_conf"
    systemctl daemon-reload
    [[ "$unit" == ssh ]] && systemctl try-restart ssh.service
    echo "gce-host.sh: installed $nofile_conf"
done
systemctl show tailscaled.service ssh.service -p Id -p LimitNOFILESoft

ensure_sysctl_conf "$DEVBOX_DIR/sysctl-pipes.conf" /etc/sysctl.d/90-pipe-user-pages.conf \
    fs.pipe-user-pages-soft

ensure_sysctl_conf "$DEVBOX_DIR/sysctl-inotify.conf" /etc/sysctl.d/99-zz-inotify-watches.conf \
    fs.inotify.max_user_watches
rm -f /etc/sysctl.d/90-inotify-watches.conf

docker_ce_version=5:29.9.3-1~ubuntu.24.04~noble
docker_server_version="${docker_ce_version#*:}"
docker_server_version="${docker_server_version%%-*}"
USER="$devbox_user" DOCKER_LIVE_RESTORE=1 DOCKER_CE_VERSION="$docker_ce_version" DOCKER_CONNTRACK_TIME_WAIT=1 \
    DOCKER_IP_FORWARD=1 bash "${DOTFILES_DIR}/installers/docker.sh"
# shellcheck source=installers/sysbox.sh
source "${DOTFILES_DIR}/installers/sysbox.sh"
systemctl is-active --quiet docker.service || die "docker.service is not active"
systemctl is-active --quiet sysbox.service || die "sysbox.service is not active"
live_restore="$(docker info -f '{{.LiveRestoreEnabled}}')" || die "docker info failed"
[[ "$live_restore" == true ]] || die "dockerd's live-restore is $live_restore, not true (/etc/docker/daemon.json)"
server_version="$(docker version -f '{{.Server.Version}}')" || die "docker version failed"
[[ "$server_version" == "$docker_server_version" ]] || die "dockerd is version $server_version, not $docker_server_version"
docker info --format 'docker: root {{.DockerRootDir}}, live-restore {{.LiveRestoreEnabled}}, runtimes {{range $k, $v := .Runtimes}}{{$k}} {{end}}'

# shellcheck source=installers/tailscale.sh
source "${DOTFILES_DIR}/installers/tailscale.sh"

loginctl enable-linger "$devbox_user"
manager_restart_conf="/etc/systemd/system/user@${DEVBOX_UID}.service.d/60-restart.conf"
if ! cmp -s "$DEVBOX_DIR/user-manager-restart.conf" "$manager_restart_conf"; then
    install -D -m 644 "$DEVBOX_DIR/user-manager-restart.conf" "$manager_restart_conf"
    systemctl daemon-reload
    echo "gce-host.sh: installed $manager_restart_conf"
fi

sudoers=/etc/sudoers.d/90-devbox-operator
printf '%s\n' "# $devbox_user, the devbox operator (devbox/gce-host.sh)." \
    "$devbox_user ALL=(ALL:ALL) NOPASSWD:ALL" >"$sudoers.new"
chmod 440 "$sudoers.new"
visudo -cqf "$sudoers.new" || die "sudoers: $sudoers.new does not parse"
mv -f "$sudoers.new" "$sudoers"
rm -f /etc/sudoers.d/90-sami-devbox-operator

sed -i 's/^ENABLED="false"/ENABLED="true"/' /etc/default/sysstat
systemctl enable --now sysstat.service

if [[ -z "$home_was_bound" ]]; then
    echo "gce-host.sh: /home is now the state disk's. Processes started before (this login, the user manager) still see the boot disk's copy: reboot, or log out and back in, before running install.sh."
fi
echo "--- gce-host.sh complete ---"
