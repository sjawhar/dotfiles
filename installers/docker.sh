#!/bin/bash
# Docker Engine from Docker's own repo (docker-ce), never Ubuntu's docker.io: docker.io pulls
# `containerd`, which conflicts with the `containerd.io` of an already-installed docker-ce, so the
# apt install fails outright on a machine that has Docker already. It also ships neither the buildx
# nor the compose plugin.
#
# By default Docker comes from the official installer (get.docker.com), at its latest version, and
# only when the machine has no `docker`. A role script turns on four more steps (devbox/gce-host.sh
# does, for sami-devbox, dispatch://INFRA-4893):
#
#   DOCKER_LIVE_RESTORE=1        dockerd's "live-restore": true in /etc/docker/daemon.json, merged
#                                with jq so every other key and value stays. With it, running
#                                containers keep running while dockerd restarts (an upgrade, a
#                                crash). The new file replaces the old one only after
#                                `dockerd --validate` accepts it; the old one stays beside it as
#                                daemon.json.bak-<UTC time>. A running dockerd then reloads it
#                                (`systemctl reload`, a SIGHUP; never a restart), and the step
#                                fails unless dockerd then reports live-restore on. A file that has
#                                it on already is not written, and a dockerd that reports it on
#                                is not reloaded.
#   DOCKER_CE_VERSION=<version>  docker-ce and docker-ce-cli at exactly this apt version (for
#                                example 5:29.9.3-1~ubuntu.24.04~noble), from Docker's apt
#                                repository, and pinned there in
#                                /etc/apt/preferences.d/docker-ce.pref. Installing another version
#                                restarts dockerd. An installed version newer than the pin fails
#                                the install: apt refuses a downgrade without --allow-downgrades,
#                                which this never passes. Ubuntu only.
#   DOCKER_CONNTRACK_TIME_WAIT=1 devbox/sysctl-conntrack.conf as
#                                /etc/sysctl.d/90-conntrack-time-wait.conf: conntrack forgets a
#                                closed TCP flow after 15 s, not the kernel's 120 s, which shortens
#                                the conntrack dump dockerd makes under one host-wide lock at each
#                                container start and exit (the file says why). installers/lib.sh's
#                                ensure_sysctl_conf writes the file only when it differs from the
#                                repository's, and `sysctl -p` applies it only when it was written or
#                                the kernel holds another value; the step then fails unless the
#                                kernel holds the file's value.
#   DOCKER_IP_FORWARD=1          devbox/docker-ip-forward.conf as
#                                /etc/systemd/system/docker.service.d/50-ip-forward.conf: after each
#                                start of dockerd it writes /run/sysctl.d/90-docker-ip-forward.conf,
#                                so a later run of systemd-sysctl or `sysctl --system` keeps IPv4
#                                forwarding on, where an image's sysctl.d file turns it off (the file
#                                says why). Written only when it differs from the repository's or is
#                                a symlink; `systemctl daemon-reload` unless
#                                /run/docker-ip-forward.loaded, this step's record of the drop-in
#                                and its directory (inode and change time of each, and the drop-in's
#                                bytes) after a reload that succeeded, still matches them, and on
#                                each run when docker.service.d is a symlink.
#                                dockerd is never restarted for it. While dockerd runs, the /run
#                                file is written now too, as its next start would. A docker.service
#                                that is disabled and inactive is left alone; when systemd cannot
#                                say its state, the step fails.
#
# live-restore goes first, so a version change restarts a dockerd that has it on already; the
# sysctl steps go last. Paths these steps write or read are under INSTALL_ROOT, which is empty
# unless a test sets it. install.sh sources this file, so their variables are local to functions.
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# True when the running dockerd reports live-restore on. A dockerd that gives no answer in 10 s
# does not.
docker_live_restore_running() {
    [[ "$(sudo timeout 10 docker info -f '{{.LiveRestoreEnabled}}' 2>/dev/null || true)" == true ]]
}

# DOCKER_LIVE_RESTORE (header). ensure_json (lib.sh) does not fit: this file is root's, and it
# must pass `dockerd --validate` before it replaces the old one.
docker_live_restore() {
    local conf="${INSTALL_ROOT:-}/etc/docker/daemon.json" merged staged backup="" changed=0 deadline
    command -v jq >/dev/null || { echo "docker.sh: DOCKER_LIVE_RESTORE needs jq" >&2; return 1; }
    # A link stays a link: its target gets the change, as with ensure_json.
    if [[ -L "$conf" ]]; then
        conf="$(readlink -f -- "$conf")" || return 1
    fi
    if [[ -e "$conf" ]] && jq -e '.["live-restore"] == true' "$conf" >/dev/null; then
        echo "docker.sh: live-restore is on in $conf already"
    else
        if [[ -e "$conf" ]]; then
            # -e: an empty file gives no output, and that fails too. --indent 4, as sysbox-ce's
            # install script writes the file.
            merged="$(jq -e --indent 4 '.["live-restore"] = true' "$conf")" || {
                echo "docker.sh: $conf is not a JSON object; changed nothing" >&2
                return 1
            }
        else
            merged="$(jq -n --indent 4 '{"live-restore": true}')" || return 1
        fi
        staged="$(stage_root_file "$conf" 0644 "$merged")" || return 1
        if command -v dockerd >/dev/null && ! sudo dockerd --validate --config-file "$staged"; then
            sudo rm -f -- "$staged"
            echo "docker.sh: dockerd --validate refused live-restore in $conf; changed nothing" >&2
            return 1
        fi
        if [[ -e "$conf" ]]; then
            # A hard link to the old file: the backup is that file whole, never a partial copy.
            backup="$conf.bak-$(date -u +%Y%m%dT%H%M%SZ)"
            if ! sudo ln -- "$conf" "$backup"; then
                sudo rm -f -- "$staged"
                return 1
            fi
        fi
        if ! sudo mv -f -- "$staged" "$conf"; then
            sudo rm -f -- "$staged" ${backup:+"$backup"}
            return 1
        fi
        changed=1
        echo "docker.sh: turned live-restore on in $conf${backup:+ (the old file is $backup)}"
    fi

    systemctl is-active --quiet docker.service || return 0
    # The running dockerd's answer decides, not the file's: a reload that failed, or a run that
    # stopped before it, leaves the file on and dockerd off, and a version change after this
    # would then stop every container.
    if ((!changed)) && docker_live_restore_running; then
        return 0
    fi
    sudo systemctl reload docker.service || {
        echo "docker.sh: systemctl reload docker.service failed; $conf has live-restore on" >&2
        return 1
    }
    # The reload only sends the SIGHUP; dockerd applies the file after it.
    deadline=$((SECONDS + 10))
    until docker_live_restore_running; do
        if ((SECONDS >= deadline)); then
            echo "docker.sh: dockerd does not report live-restore on 10 s after systemctl reload docker.service (journalctl -u docker.service)" >&2
            return 1
        fi
        sleep 1
    done
    echo "docker.sh: dockerd reloaded $conf and reports live-restore on"
}

# True when docker-ce and docker-ce-cli are both fully installed (dpkg status `installed`; a held
# package counts) at version $1.
docker_ce_at() {
    local package
    for package in docker-ce docker-ce-cli; do
        [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$package" 2>/dev/null || true)" == "installed $1" ]] || return 1
    done
}

# DOCKER_CE_VERSION (header). The repository is the one get.docker.com and Docker's Ubuntu install
# guide set up, at the same paths, so a machine that has it already gets no second copy.
docker_ce_pin() {
    local version="$1" root="${INSTALL_ROOT:-}" codename arch key pin packages
    local keyring=/etc/apt/keyrings/docker.asc
    local sources="$root/etc/apt/sources.list.d/docker.list"
    local preferences="$root/etc/apt/preferences.d/docker-ce.pref"
    # In a subshell, so os-release's variables do not reach install.sh.
    # shellcheck source=/dev/null
    codename="$(. "$root/etc/os-release" && [[ "$ID" == ubuntu ]] && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")" || {
        echo "docker.sh: DOCKER_CE_VERSION installs from Docker's Ubuntu repository, and $root/etc/os-release is not Ubuntu's" >&2
        return 1
    }
    if [[ ! -s "$root$keyring" ]]; then
        key="$(curl -fsSL --retry 3 https://download.docker.com/linux/ubuntu/gpg)" || return 1
        write_root_file "$root$keyring" 0644 "$key" || return 1
    fi
    if [[ ! -e "$sources" ]]; then
        arch="$(dpkg --print-architecture)" || return 1
        write_root_file "$sources" 0644 \
            "deb [arch=$arch signed-by=$keyring] https://download.docker.com/linux/ubuntu $codename stable" || return 1
    fi
    pin="# Pinned by installers/docker.sh (DOCKER_CE_VERSION, set by devbox/gce-host.sh); to upgrade, change docker_ce_version in devbox/gce-host.sh and run it again.
Package: docker-ce docker-ce-cli
Pin: version $version
Pin-Priority: 1001"
    if [[ ! -f "$preferences" || "$(<"$preferences")" != "$pin" ]]; then
        write_root_file "$preferences" 0644 "$pin" || return 1
    fi

    if docker_ce_at "$version"; then
        echo "docker.sh: docker-ce and docker-ce-cli are at $version already"
        return 0
    fi
    packages=("docker-ce=$version" "docker-ce-cli=$version")
    # A machine without Docker also gets the rest of what get.docker.com installs, at the
    # repository's latest version.
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' docker-ce 2>/dev/null || true)" != installed ]]; then
        packages+=(containerd.io docker-buildx-plugin docker-compose-plugin)
    fi
    sudo apt-get update -qq || return 1
    # No --allow-downgrades: over a newer installed version, apt refuses and the install fails.
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}" || return 1
    if ! docker_ce_at "$version"; then
        echo "docker.sh: after apt-get install, docker-ce or docker-ce-cli is not at $version" >&2
        return 1
    fi
    echo "docker.sh: installed docker-ce and docker-ce-cli $version"
}

# docker.service's property $1 as systemd reports it. Fails, and says so, when systemctl gives no
# answer: an unknown state is never read as "inactive" or "disabled".
docker_unit_property() {
    local value
    if ! value="$(systemctl show docker.service -p "$1" --value)" || [[ -z "$value" ]]; then
        echo "docker.sh: systemctl show docker.service -p $1 gave no answer" >&2
        return 1
    fi
    printf '%s\n' "$value"
}

# The device, inode and change time of the ip-forward drop-in's directory (of the directory entry
# itself: of a symlink, not of the directory it names) and of the drop-in, then the drop-in's bytes.
# A rename or a restore of either, or a symlinked directory pointed elsewhere and back, changes a
# line, also when it puts back the bytes and modification time the drop-in had. The directories above
# docker.service.d are not in it: a swap of /etc/systemd/system, a reload and a swap back go unseen.
ip_forward_drop_in_state() {
    stat -c '%d %i %.9Z' -- "${1%/*}" "$1" && printf '%s\n' "$(<"$1")"
}

# DOCKER_IP_FORWARD (header). The line the /run file holds is the one the drop-in's ExecStartPost
# writes; scripts/tests/test_docker_ip_forward.py holds the two to the same bytes.
docker_ip_forward() {
    local src="$DOTFILES_DIR/devbox/docker-ip-forward.conf"
    local conf="${INSTALL_ROOT:-}/etc/systemd/system/docker.service.d/50-ip-forward.conf"
    local now="${INSTALL_ROOT:-}/run/sysctl.d/90-docker-ip-forward.conf" line="net.ipv4.ip_forward = 1"
    local state file_state seen
    # The drop-in's state (ip_forward_drop_in_state) at this step's last daemon-reload that
    # succeeded. /run is empty at each boot, and a boot loads every unit, so a missing record only
    # costs one more reload.
    local loaded="${INSTALL_ROOT:-}/run/docker-ip-forward.loaded"
    state="$(docker_unit_property ActiveState)" || return 1
    file_state="$(docker_unit_property UnitFileState)" || return 1
    if [[ "$state" =~ ^(inactive|failed)$ && "$file_state" =~ ^(disabled|masked|masked-runtime)$ ]]; then
        echo "docker.sh: docker.service is $file_state and $state, so it was stopped on purpose; left it without $conf"
        return 0
    fi
    # A symlink is replaced by a file, so the record always describes a file this step wrote: a link
    # can be pointed elsewhere and back with no change to the file it names.
    if [[ ! -L "$conf" ]] && cmp -s -- "$src" "$conf"; then
        echo "docker.sh: $conf is in place already"
    else
        # The record goes first: one left by a rollback must not stand for this write before a
        # reload of it has succeeded.
        sudo rm -f -- "$loaded" || return 1
        write_root_file "$conf" 0644 "$(<"$src")" || return 1
        echo "docker.sh: wrote $conf"
    fi
    # A reload unless the record shows that a reload that succeeded read the drop-in as it is now.
    # Not systemd's NeedDaemonReload or DropInPaths: systemd 255 answers "no", or names the drop-in,
    # for a drop-in it has not loaded when the drop-in's .d directory is newer than its last load,
    # or when another drop-in of the unit has a newer modification time.
    # A symlinked docker.service.d gets a reload on each run: the directory behind the link, or a
    # link in its chain, can be swapped, loaded and put back with no change to anything in the record.
    seen="$(ip_forward_drop_in_state "$conf")" || return 1
    if [[ -L "${conf%/*}" ]] || ! [[ -f "$loaded" && "$(<"$loaded")" == "$seen" ]]; then
        sudo systemctl daemon-reload || return 1
        # Recorded only when the drop-in is as it was before the reload, so the reload read it:
        # another run can change it meanwhile.
        if [[ "$(ip_forward_drop_in_state "$conf")" == "$seen" ]]; then
            write_root_file "$loaded" 0644 "$seen" || return 1
        else
            echo "docker.sh: $conf changed during the daemon-reload; the next run reloads again"
        fi
        echo "docker.sh: systemctl daemon-reload; dockerd runs $conf from its next start"
    fi
    # Asked again after the reload: a dockerd started before it ran without the drop-in. Only a
    # dockerd that is ready: one still activating may not have turned forwarding on yet, and a
    # sysctl run that read this file first would leave its FORWARD policy at ACCEPT.
    state="$(docker_unit_property ActiveState)" || return 1
    if [[ "$state" =~ ^(active|reloading)$ ]] && ! [[ -f "$now" && "$(<"$now")" == "$line" ]]; then
        write_root_file "$now" 0644 "$line" || return 1
        echo "docker.sh: wrote $now, as $conf does after each start of dockerd"
    fi
}

if command -v apt-get &>/dev/null; then
    if [[ "${DOCKER_LIVE_RESTORE:-}" == 1 ]]; then
        docker_live_restore
    fi
    if [[ -n "${DOCKER_CE_VERSION:-}" ]]; then
        docker_ce_pin "$DOCKER_CE_VERSION"
    else
        ensure_command docker "curl -fsSL https://get.docker.com | sudo sh"
    fi
    if [[ "${DOCKER_CONNTRACK_TIME_WAIT:-}" == 1 ]]; then
        ensure_sysctl_conf "$DOTFILES_DIR/devbox/sysctl-conntrack.conf" \
            /etc/sysctl.d/90-conntrack-time-wait.conf net.netfilter.nf_conntrack_tcp_timeout_time_wait
    fi
    if [[ "${DOCKER_IP_FORWARD:-}" == 1 ]]; then
        docker_ip_forward
    fi

    # Tooling that drives Docker over SSH — Pulumi's docker provider, the envoy
    # listener deploy — runs `docker` as the login user with no tty for sudo, so
    # socket access has to come from group membership. Skipped when the group is
    # absent, which is the socket-mounted devcontainer case: the CLI is real but
    # the engine is the host's.
    if getent group docker >/dev/null && ! id -nG "$USER" | grep -qw docker; then
        sudo usermod -aG docker "$USER"
        echo "NOTE: Added $USER to docker group. Start a new login session (or use 'sg docker') for it to apply."
    fi
fi
