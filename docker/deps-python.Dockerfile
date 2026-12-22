# A Python repo's dependencies at one commit, in /opt/venv. The context holds only the
# recipe's dependency files. The installer, its caches and those files stay in the first stage.
ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS build
USER root
WORKDIR /deps
COPY . /deps/
ARG INSTALL
ENV UV_PYTHON_DOWNLOADS=never
RUN bash -euxo pipefail -c "$INSTALL"
RUN chmod -R go-w /opt/venv

FROM ${BASE_IMAGE}
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
