#!/bin/bash
set -euo pipefail
# shellcheck source=installers/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

docker_live_restore_running() {
    [[ "$(sudo timeout 10 docker info -f '{{.LiveRestoreEnabled}}' 2>/dev/null || true)" == true ]]
}

docker_live_restore() {
    local conf="${INSTALL_ROOT:-}/etc/docker/daemon.json" merged staged backup="" changed=0 deadline
    command -v jq >/dev/null || { echo "docker.sh: DOCKER_LIVE_RESTORE needs jq" >&2; return 1; }
    if [[ -L "$conf" ]]; then
        conf="$(readlink -f -- "$conf")" || return 1
    fi
    if [[ -e "$conf" ]] && jq -e '.["live-restore"] == true' "$conf" >/dev/null; then
        echo "docker.sh: live-restore is on in $conf already"
    else
        if [[ -e "$conf" ]]; then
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
    if ((!changed)) && docker_live_restore_running; then
        return 0
    fi
    sudo systemctl reload docker.service || {
        echo "docker.sh: systemctl reload docker.service failed; $conf has live-restore on" >&2
        return 1
    }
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

docker_ce_at() {
    local package
    for package in docker-ce docker-ce-cli; do
        [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$package" 2>/dev/null || true)" == "installed $1" ]] || return 1
    done
}

docker_ce_pin() {
    local version="$1" root="${INSTALL_ROOT:-}" codename arch key pin packages
    local keyring=/etc/apt/keyrings/docker.asc
    local sources="$root/etc/apt/sources.list.d/docker.list"
    local preferences="$root/etc/apt/preferences.d/docker-ce.pref"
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
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' docker-ce 2>/dev/null || true)" != installed ]]; then
        packages+=(containerd.io docker-buildx-plugin docker-compose-plugin)
    fi
    sudo apt-get update -qq || return 1
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}" || return 1
    if ! docker_ce_at "$version"; then
        echo "docker.sh: after apt-get install, docker-ce or docker-ce-cli is not at $version" >&2
        return 1
    fi
    echo "docker.sh: installed docker-ce and docker-ce-cli $version"
}

docker_unit_property() {
    local value
    if ! value="$(systemctl show docker.service -p "$1" --value)" || [[ -z "$value" ]]; then
        echo "docker.sh: systemctl show docker.service -p $1 gave no answer" >&2
        return 1
    fi
    printf '%s\n' "$value"
}

ip_forward_drop_in_state() {
    stat -c '%d %i %.9Z' -- "${1%/*}" "$1" && printf '%s\n' "$(<"$1")"
}

docker_ip_forward() {
    local src="$DOTFILES_DIR/devbox/docker-ip-forward.conf"
    local conf="${INSTALL_ROOT:-}/etc/systemd/system/docker.service.d/50-ip-forward.conf"
    local now="${INSTALL_ROOT:-}/run/sysctl.d/90-docker-ip-forward.conf" line="net.ipv4.ip_forward = 1"
    local state file_state seen
    local loaded="${INSTALL_ROOT:-}/run/docker-ip-forward.loaded"
    state="$(docker_unit_property ActiveState)" || return 1
    file_state="$(docker_unit_property UnitFileState)" || return 1
    if [[ "$state" =~ ^(inactive|failed)$ && "$file_state" =~ ^(disabled|masked|masked-runtime)$ ]]; then
        echo "docker.sh: docker.service is $file_state and $state, so it was stopped on purpose; left it without $conf"
        return 0
    fi
    if [[ ! -L "$conf" ]] && cmp -s -- "$src" "$conf"; then
        echo "docker.sh: $conf is in place already"
    else
        sudo rm -f -- "$loaded" || return 1
        write_root_file "$conf" 0644 "$(<"$src")" || return 1
        echo "docker.sh: wrote $conf"
    fi
    seen="$(ip_forward_drop_in_state "$conf")" || return 1
    if [[ -L "${conf%/*}" ]] || ! [[ -f "$loaded" && "$(<"$loaded")" == "$seen" ]]; then
        sudo systemctl daemon-reload || return 1
        if [[ "$(ip_forward_drop_in_state "$conf")" == "$seen" ]]; then
            write_root_file "$loaded" 0644 "$seen" || return 1
        else
            echo "docker.sh: $conf changed during the daemon-reload; the next run reloads again"
        fi
        echo "docker.sh: systemctl daemon-reload; dockerd runs $conf from its next start"
    fi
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

    if getent group docker >/dev/null && ! id -nG "$USER" | grep -qw docker; then
        sudo usermod -aG docker "$USER"
        echo "NOTE: Added $USER to docker group. Start a new login session (or use 'sg docker') for it to apply."
    fi
fi
