# The toy repo's image: the agent base image plus pytest in /opt/venv.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir pytest==9.2.0 \
    && rm -rf /root/.cache
ENV PATH=/opt/venv/bin:$PATH
USER agent
WORKDIR /workspace
