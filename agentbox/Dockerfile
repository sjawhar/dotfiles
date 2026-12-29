ARG POD_IMAGE=us-central1-docker.pkg.dev/theorem-agent-infra/devpods/1429964253@sha256:13cb2cd7bc73093407bdf4cae29191b0761a9036006a925805c5cf8d8c1ae083
FROM ${POD_IMAGE}

USER root
RUN usermod -l ubuntu legion && groupmod -n ubuntu legion \
    && echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ubuntu && chmod 0440 /etc/sudoers.d/ubuntu \
    && echo agentbox > /etc/agentbox-identity \
    && install -D -m 0644 /home/legion/.bashrc /opt/agentbox/bashrc

USER ubuntu
RUN mise install gitleaks && /opt/mise/shims/gitleaks version
USER root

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

COPY --from=dotfiles-scripts --chmod=0755 agent-secrets-session /opt/sami/dotfiles/scripts/agent-secrets-session

COPY --from=dotfiles-shims --chmod=0755 gh /opt/sami/dotfiles/shims/
COPY --from=dotfiles-scripts --chmod=0755 gh-private-names /opt/sami/dotfiles/scripts/
COPY --from=dotfiles-scripts --chmod=0644 leak-check.sh /opt/sami/dotfiles/scripts/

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
