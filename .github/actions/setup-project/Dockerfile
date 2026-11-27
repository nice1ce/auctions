FROM docker:28.5.2-cli AS docker_cli

FROM python:3.12.14-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git make openssl procps unzip \
 && rm -rf /var/lib/apt/lists/*

COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/

ARG CI_UID=1000
ARG CI_GID=1000
RUN groupadd --gid "$CI_GID" ci \
 && useradd --uid "$CI_UID" --gid "$CI_GID" --create-home ci
USER ci

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1
