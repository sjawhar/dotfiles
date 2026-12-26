# Agent box: the disposable container every personal agent session runs in.
# Started by scripts/agentbox under the Sysbox runtime, so root inside is an
# unprivileged user namespace on the host, the box runs its own dockerd, and
# `sudo apt-get` changes only this box. The base is Sami's pod image
# (theorem-labs/sami devpods/Dockerfile), so a session has the same tools in a box as
# in a pod: Docker, the `chromium` that omp's browser and agent-browser launch, and
# mise with the dotfiles' pins, where a pin the image leaves out installs at its
# first call.
# Pinned to theorem-labs/sami aa9bf5c (#61, built 2026-12-24 13:26Z by its devpods-image workflow as
# devpods/1429964253:git-aa9bf5c34f9d), with dotfiles 2109b31c. The image removes the Legion base's
# /opt/legion/bin/agent-secrets, which came first on PATH, so `agent-secrets` is the mise pin. Its tq
# (theorem-labs/sami#60) reads only the transcript store's proxy, not the store's old tailnet door.
ARG POD_IMAGE=us-central1-docker.pkg.dev/theorem-agent-infra/devpods/1429964253@sha256:b0519dde984519dd5b616098515da25aa02265533d5d7ac256aec017e0a345c6
FROM ${POD_IMAGE}

USER root
# scripts/agentbox reaches the session user of every running box as ubuntu (`docker exec
# --user ubuntu`), whatever image the box started from, so uid 1000, legion in the pod
# image, takes that name here. Passwordless sudo is the whole point of the box: root here
# is Sysbox fake-root, unprivileged on the host.
# shims/omp checks the marker file to report the box cgroup as the memory ceiling
# instead of a systemd scope it cannot get.
# The session's HOME is the host user's path on the box's own disk, so the entrypoint copies
# the image user's .bashrc there: its first line gives omp's bash tool mise's not-found handler.
RUN usermod -l ubuntu legion && groupmod -n ubuntu legion \
    && echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ubuntu && chmod 0440 /etc/sudoers.d/ubuntu \
    && echo agentbox > /etc/agentbox-identity \
    && install -D -m 0644 /home/legion/.bashrc /opt/agentbox/bashrc

# Use the image's mise pin so the Git hook can scan without installing a tool during a push.
USER ubuntu
RUN mise install gitleaks && /opt/mise/shims/gitleaks version
USER root

# Older bases use Git that does not run config-based hooks. Preserve their
# pre-push wrapper, including the inherited checks and any Git LFS upload.
# leak-check.sh goes beside the baked hook, which reads it as the checkout's copy reads its own
# sibling: the switch of the commit this image was built from (dispatch://INFRA-3905). An image
# built before that commit holds a hook that predates the switch and reads neither the file nor
# DOTFILES_LEAK_CHECK, so it still scans; scripts/agentbox's image_tag covers both files, so the
# next launch builds a new image, and a running box takes it when its session restarts
# (`agentbox rebuild` lists the boxes still on the old tag). The hook refuses a push when it has
# neither its sibling file nor the setting, which is what a copy with no switch at all must do.
RUN --mount=type=bind,from=dotfiles-scripts,source=private-names-pre-push,target=/tmp/private-names-pre-push \
    --mount=type=bind,from=dotfiles-scripts,source=leak-check.sh,target=/tmp/leak-check.sh \
    --mount=type=bind,source=pre-push-with-private-names,target=/tmp/pre-push-with-private-names \
    set -eu; hooks=/opt/legion/githooks; \
    if [ ! -e "$hooks/private-names" ]; then \
        mv "$hooks/pre-push" "$hooks/pre-push.base"; \
        install -m 0755 /tmp/private-names-pre-push "$hooks/private-names"; \
        install -m 0644 /tmp/leak-check.sh "$hooks/leak-check.sh"; \
        install -m 0755 /tmp/pre-push-with-private-names "$hooks/pre-push"; \
    fi

# The second wrapper a box's omp runs: the pod image's omp-real execs
# /opt/sami/dotfiles/scripts/agent-secrets-session, which the pod image baked from its own dotfiles
# commit. This checkout's copy replaces it, so it decides as the host checkout's copy, which runs
# first, does: a box that is not enrolled refuses Envoy and starts no helper (its header says how).
# scripts/agentbox's image_tag hashes the file, so an edit to it builds a new image.
COPY --from=dotfiles-scripts --chmod=0755 agent-secrets-session /opt/sami/dotfiles/scripts/agent-secrets-session

# The gh a session finds first in the pod image, /opt/sami/session-gh, execs that image's own copy
# of these dotfiles, /opt/sami/dotfiles/shims/gh, baked at the commit it was built from. A box
# session's PATH takes the mounted checkout's shims before it (session_env in scripts/agentbox),
# but a call that reaches the image's copy must read the same switch (dispatch://INFRA-3905), so
# this checkout's gh shim, the two programs it runs and the switch replace the baked ones.
COPY --from=dotfiles-shims --chmod=0755 gh /opt/sami/dotfiles/shims/
COPY --from=dotfiles-scripts --chmod=0755 public-text-gate gh-private-names /opt/sami/dotfiles/scripts/
COPY --from=dotfiles-scripts --chmod=0644 leak-check.sh /opt/sami/dotfiles/scripts/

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

# Boxes read the host's mounted rules, not a rules file inherited from the pod image.
ENV PRIVATE_NAMES_GITLEAKS_CONFIG=

# The shared public-text check the pod image names is NOT cleared here any more, and that is the
# point: one value is the whole switch (dispatch://INFRA-3905). An earlier version of this file
# carried `ENV PUBLIC_LEAK_CHECK=`, which turned the inherited check off for good: restoring it
# then took the committed value AND an edit here AND a rebuild AND a restart, so the documented
# way back did not work by itself (sol-6-2 review of #920). Now the programs decide as they run:
# scripts/public-text-gate, shims/gh and agentbox/pre-push-with-private-names read the switch
# first, and with it off the wrapper clears PUBLIC_LEAK_CHECK before it runs the hook Legion's
# base image installed, so no shared check runs on a push either. Put the committed value back to
# `on` and the same programs find this image's checker again, with no change to this file. A
# checker the machine itself holds (public-leak-check.sh on PATH, or the path in
# ${XDG_CONFIG_HOME:-$HOME/.config}/public-leak-check/path) belongs to whichever program looks it
# up; this image installs neither, and the host's pointer file is not mounted into a box.
