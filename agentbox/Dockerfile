# Agent box: the disposable container every personal agent session runs in.
# Started by scripts/agentbox under the Sysbox runtime, so root inside is an
# unprivileged user namespace on the host, the box runs its own dockerd, and
# `sudo apt-get` changes only this box. The base is Sami's pod image
# (theorem-labs/sami devpods/Dockerfile), so a session has the same tools in a box as
# in a pod: Docker, the `chromium` that omp's browser and agent-browser launch, and
# mise with the dotfiles' pins, where a pin the image leaves out installs at its
# first call.
# Pinned to theorem-labs/sami 53e9a0f (#114, built 2026-12-29 06:36Z by its devpods-image workflow
# run 52465780724 as devpods/1429964253:git-53e9a0f321b7), with dotfiles 132a5b51. It holds the real
# gwscli (theorem-labs/sami#113) at /opt/sami/dotfiles/bin/gwscli, a link to the image user's
# ~/.local/share/gwscli/<version>/, which the box's own HOME does not hide: an account held to
# gwscli in gws/accounts.json is reachable in a box only from that binary, and the pin before this
# one was built without it. It names no shared public leak check (theorem-labs/sami#75). The image
# removes the Legion base's /opt/legion/bin/agent-secrets, which came first on PATH, so
# `agent-secrets` is the mise pin. Its tq (theorem-labs/sami#60) reads only the transcript store's
# proxy, not the store's old tailnet door.
ARG POD_IMAGE=us-central1-docker.pkg.dev/theorem-agent-infra/devpods/1429964253@sha256:13cb2cd7bc73093407bdf4cae29191b0761a9036006a925805c5cf8d8c1ae083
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
# next `agentbox new` builds a new image. A running box keeps its image through `agentbox restart`:
# its session takes the new one in a new box (`agentbox move --self`), and `agentbox rebuild` lists
# the boxes still on an older tag. A copy of the hook with no switch beside it keeps the scan.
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
# this checkout's gh shim, the program it runs and the switch replace the baked ones.
COPY --from=dotfiles-shims --chmod=0755 gh /opt/sami/dotfiles/shims/
COPY --from=dotfiles-scripts --chmod=0755 gh-private-names /opt/sami/dotfiles/scripts/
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

# The shared public leak check is deleted (dispatch://OSSV-472/ask/5ac2ffaa-4590-4d8e-aec4-ec2c6b176330).
# POD_IMAGE (theorem-labs/sami#75 or later) sets no PUBLIC_LEAK_CHECK; empty here keeps a box naming
# none if an older pod image that still names the check is pinned again.
ENV PUBLIC_LEAK_CHECK=
