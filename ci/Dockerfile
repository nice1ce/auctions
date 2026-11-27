FROM docker:28.5.2-cli AS docker
FROM python:3.12.14-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends apache2-utils ca-certificates curl git make openssl \
 && rm -rf /var/lib/apt/lists/*
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_CACHE_DIR=/ci-state/pip \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /workspace/auctions
