# The agent base image: every recipe's base image and the toy image start here.
# BASE is a Debian-based toolchain image pinned by digest (python or node).
ARG BASE
FROM ${BASE}
USER root
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends git bash ripgrep curl ca-certificates procps less; \
    rm -rf /var/lib/apt/lists/*; \
    if getent passwd 1000 >/dev/null; then \
        old="$(getent passwd 1000 | cut -d: -f1)"; \
        usermod -l agent -d /home/agent -m "$old"; \
        grp="$(getent group 1000 | cut -d: -f1 || true)"; \
        if [ -n "$grp" ]; then groupmod -n agent "$grp"; fi; \
    else \
        groupadd --gid 1000 agent; \
        useradd --uid 1000 --gid 1000 --create-home --home-dir /home/agent --shell /bin/bash agent; \
    fi; \
    mkdir -p /workspace /opt/cli; \
    chown 1000:1000 /workspace
ENV HOME=/home/agent
USER 1000:1000
WORKDIR /workspace
