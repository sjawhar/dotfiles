# Agent box: the disposable container every personal agent session runs in.
# Started by scripts/agentbox under the Sysbox runtime, so root inside is an
# unprivileged user namespace on the host, the box runs its own dockerd, and
# `sudo apt-get` changes only this box. The base is Sami's pod image
# (theorem-labs/sami devpods/Dockerfile), so a session has the same tools in a box as
# in a pod: Docker, the `chromium` that omp's browser and agent-browser launch, and
# mise with the dotfiles' pins, where a pin the image leaves out installs at its
# first call.
# Pinned to theorem-labs/sami 4b43c69 (published 2026-12-19 14:44Z): its agent omp is 18.18.6-sami.20261219-064046, the
# box's dotfiles pin, in place of the Legion base's older omp, which read /proc/locks (dispatch://INFRA-9228).
ARG POD_IMAGE=us-central1-docker.pkg.dev/theorem-agent-infra/devpods/sami@sha256:00b072f34b1cfc176d81c5f804b33ccdd02895b854453caf45ab57bdd4461e6c
FROM ${POD_IMAGE}

USER root
# scripts/agentbox reaches the session user of every running box as ubuntu (`docker exec
# --user ubuntu`), whatever image the box started from, so uid 1000, legion in the pod
# image, takes that name here. Passwordless sudo is the whole point of the box: root here
# is Sysbox fake-root, unprivileged on the host.
# The marker file is what a tool checks to know it is inside a box: shims/omp (which says the
# box cgroup is the memory ceiling instead of reporting the systemd scope it cannot get) and
# the disk-hygiene skill (which then sweeps the box tree alone).
# The session's HOME is the host user's path on the box's own disk, so the entrypoint copies
# the image user's .bashrc there: its first line gives omp's bash tool mise's not-found handler.
RUN usermod -l ubuntu legion && groupmod -n ubuntu legion \
    && echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ubuntu && chmod 0440 /etc/sudoers.d/ubuntu \
    && echo agentbox > /etc/agentbox-identity \
    && install -D -m 0644 /home/legion/.bashrc /opt/agentbox/bashrc

# bubblewrap, setuid root (sandboxed tests run their commands inside
# `bwrap --unshare-net`). Unprivileged, bwrap cannot run in a box: Sysbox refuses its loopback
# setup in a new network namespace ("loopback: Failed RTM_NEWADDR: Operation not permitted") and
# a /proc mount made from a nested user namespace ("Can't mount proc on /newroot/proc"). Setuid,
# it takes no user namespace, and `bwrap --unshare-net --ro-bind / / --dev /dev --proc /proc` runs
# as the box user. The box's root is not the host's (Sysbox maps it to an unprivileged host uid),
# and the box user has sudo already, so the bit grants nothing new. A run that also asks for a
# new user namespace (`--unshare-all`, `--unshare-user`) still fails in a box; such tests skip,
# and this pytest plugin, found by every pytest in the box through PYTHONPATH and an entry point
# (none is loaded where a caller replaces PYTHONPATH), prints a red banner after the summary that
# names how many skipped and why.
RUN chmod u+s /usr/bin/bwrap
COPY agentbox_sandbox_skips.py /opt/agentbox/python/agentbox_sandbox_skips.py
RUN install -d /opt/agentbox/python/agentbox_sandbox_skips-1.dist-info \
    && printf 'Metadata-Version: 2.1\nName: agentbox-sandbox-skips\nVersion: 1\n' \
        > /opt/agentbox/python/agentbox_sandbox_skips-1.dist-info/METADATA \
    && printf '[pytest11]\nagentbox_sandbox_skips = agentbox_sandbox_skips\n' \
        > /opt/agentbox/python/agentbox_sandbox_skips-1.dist-info/entry_points.txt
ENV PYTHONPATH=/opt/agentbox/python

# The entrypoint starts inner Docker and host-service relays, preserves host
# credential routes, then runs the session as its user. AgentBox adds no
# metadata firewall to nested workloads.
COPY box-ssh-config /usr/local/bin/box-ssh-config
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/box-ssh-config
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
