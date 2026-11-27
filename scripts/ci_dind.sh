#!/usr/bin/env bash
# Изолированный Docker daemon и контейнер с инструментами для одной задачи CI.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd -P)
runner_temp=${RUNNER_TEMP:-$root/.ci-cache/tmp}
engine="auctions-ci-${GITHUB_RUN_ID:-local}-${GITHUB_JOB:-check}"
worker=checks
engine_image=docker:28.5.2-dind
worker_image=auctions-ci-tools:local

inner() { docker exec "$engine" docker "$@"; }

start() {
  if docker container inspect "$engine" >/dev/null 2>&1; then
    echo "Контейнер $engine уже запущен. Сначала выполните stop." >&2
    return 1
  fi

  mkdir -p "$runner_temp" "$root/.ci-cache/pip" "$root/.ci-cache/trivy"
  docker run --detach --rm --privileged --name "$engine" \
    --env DOCKER_TLS_CERTDIR= \
    --mount "type=bind,source=$root,target=$root" \
    --mount "type=bind,source=$runner_temp,target=$runner_temp" \
    "$engine_image" dockerd --host=unix:///var/run/docker.sock >/dev/null
  trap 'docker rm -f "$engine" >/dev/null 2>&1 || true' ERR

  local ready=0
  for attempt in {1..60}; do
    if inner info >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done
  if [[ "$ready" != 1 ]]; then
    docker logs "$engine" >&2
    docker rm -f "$engine" >/dev/null
    return 1
  fi

  inner build --tag "$worker_image" \
    --build-arg "CI_UID=$(id -u)" --build-arg "CI_GID=$(id -g)" \
    "$root/.github/actions/setup-project"
  local socket_group
  socket_group=$(docker exec "$engine" stat -c '%g' /var/run/docker.sock)
  # localhost контейнера проверок совпадает с localhost вложенного daemon.
  inner run --detach --rm --name "$worker" --network host \
    --group-add "$socket_group" --workdir "$root" \
    --mount type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock \
    --mount "type=bind,source=$root,target=$root" \
    --mount "type=bind,source=$runner_temp,target=$runner_temp" \
    --env "RUNNER_TEMP=$runner_temp" --env "PIP_CACHE_DIR=$root/.ci-cache/pip" \
    --env "TRIVY_CACHE_DIR=$root/.ci-cache/trivy" \
    "$worker_image" sleep infinity >/dev/null
  trap - ERR
}

run() {
  local -a env_args=()
  local name
  for name in GITHUB_STEP_SUMMARY GITHUB_OUTPUT GITHUB_ACTIONS GITHUB_EVENT_NAME \
    GITHUB_REF GITHUB_ACTOR GITHUB_REPOSITORY CI_DB_PASSWORD APP_VERSION_INPUT \
    CONTAINER_CHECK_FLAGS IMAGE GIT_SHA REGISTRY_USER REGISTRY_PASSWORD GHCR_TOKEN \
    BASE_SHA HEAD_SHA PR_LABELS; do
    if [[ -v "$name" ]]; then
      env_args+=(--env "$name")
    fi
  done
  docker exec -i "${env_args[@]}" "$engine" \
    docker exec -i "${env_args[@]}" "$worker" "$@"
}

case "${1:-}" in
  start) start ;;
  run) shift; run "$@" ;;
  stop)
    if docker container inspect "$engine" >/dev/null 2>&1; then
      docker rm -f "$engine" >/dev/null
    fi
    ;;
  *) echo "Использование: $0 start | run КОМАНДА | stop" >&2; exit 2 ;;
esac
