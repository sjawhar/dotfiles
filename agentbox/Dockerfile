ARG POD_IMAGE=us-central1-docker.pkg.dev/theorem-agent-infra/devpods/1429964253@sha256:13cb2cd7bc73093407bdf4cae29191b0761a9036006a925805c5cf8d8c1ae083
FROM ${POD_IMAGE}

USER root
RUN usermod -l ubuntu legion && groupmod -n ubuntu legion \
    && echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ubuntu && chmod 0440 /etc/sudoers.d/ubuntu \
    && echo agentbox > /etc/agentbox-identity \
    && install -D -m 0644 /home/legion/.bashrc /opt/agentbox/bashrc

# AgentBoxes are not consumers of CodeGraph bases (dispatch://INFRA-6812, spec R31). Without codegraph-base, the image's
# codegraph launcher runs every command as before: a per-checkout index, built under the build lock.
RUN rm -rf /opt/codegraph/libexec/codegraph-base /opt/codegraph/bin/codegraph-base

COPY --from=dotfiles-scripts --chmod=0755 agent-secrets-session /opt/sami/dotfiles/scripts/agent-secrets-session

COPY --from=dotfiles-shims --chmod=0755 gh /opt/sami/dotfiles/shims/
COPY --from=dotfiles-scripts --chmod=0755 gh-expand-aliases /opt/sami/dotfiles/scripts/

RUN chmod u+s /usr/bin/bwrap
COPY agentbox_sandbox_skips.py /opt/agentbox/python/agentbox_sandbox_skips.py
RUN install -d /opt/agentbox/python/agentbox_sandbox_skips-1.dist-info \
    && printf 'Metadata-Version: 2.1\nName: agentbox-sandbox-skips\nVersion: 1\n' \
        > /opt/agentbox/python/agentbox_sandbox_skips-1.dist-info/METADATA \
    && printf '[pytest11]\nagentbox_sandbox_skips = agentbox_sandbox_skips\n' \
        > /opt/agentbox/python/agentbox_sandbox_skips-1.dist-info/entry_points.txt
ENV PYTHONPATH=/opt/agentbox/python

COPY box-ssh-config /usr/local/bin/box-ssh-config
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/box-ssh-config
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

ENV PRIVATE_NAMES_GITLEAKS_CONFIG=

ENV PUBLIC_LEAK_CHECK=
