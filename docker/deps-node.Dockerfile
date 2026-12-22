# A Node repo's dependencies at one commit, in /deps/node_modules. The context holds only the
# recipe's dependency files. The package store and those files stay in the first stage, so the
# recipe must install with package-import-method=copy.
ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS build
USER root
WORKDIR /deps
COPY . /deps/
ARG INSTALL
RUN bash -euxo pipefail -c "$INSTALL"

FROM ${BASE_IMAGE}
COPY --from=build /deps/node_modules /deps/node_modules
