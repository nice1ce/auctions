#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd -P)
name=${DIND_NAME:-auctions-lab5-dind}
state=${DIND_STATE:-$root/.ci-state}
workspace=/workspace/auctions
image=auctions-ci:lab5

case "${1:-}" in
  start)
    mkdir -p "$state/pip"
    state=$(cd "$state" && pwd -P)
    docker run -d --privileged --name "$name" \
      --mount "type=bind,src=$root,dst=$workspace" \
      --mount "type=bind,src=$state,dst=/ci-state" \
      docker:28.5.2-dind dockerd --host=unix:///var/run/docker.sock >/dev/null
    ready=false
    for _ in $(seq 1 60); do
      if docker exec "$name" docker info >/dev/null 2>&1; then ready=true; break; fi
      sleep 1
    done
    if [[ $ready == false ]]; then
      docker logs --tail 40 "$name" >&2
      exit 1
    fi
    docker exec --workdir "$workspace" "$name" \
      docker build --tag "$image" --file ci/Dockerfile .
    ;;
  run)
    shift
    mkdir -p "$root/reports"
    status=0
    docker exec -i \
      -e CI_DB_PASSWORD -e LOCAL_REGISTRY_PASSWORD -e REGISTRY_USER \
      -e GHCR_TOKEN -e GHCR_USER -e GHCR_IMAGE -e GIT_SHA -e APP_VERSION \
      "$name" docker run --rm -i --network host \
      --mount "type=bind,src=$workspace,dst=$workspace" \
      --mount type=bind,src=/ci-state,dst=/ci-state \
      --mount type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock \
      -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory \
      -e "GIT_CONFIG_VALUE_0=$workspace" \
      -e CI_DB_PASSWORD -e LOCAL_REGISTRY_PASSWORD -e REGISTRY_USER \
      -e GHCR_TOKEN -e GHCR_USER -e GHCR_IMAGE -e GIT_SHA -e APP_VERSION \
      "$image" "$@" || status=$?
    docker exec "$name" chown -Rh "$(id -u):$(id -g)" /ci-state "$workspace/reports"
    exit "$status"
    ;;
  stop)
    if docker container inspect "$name" >/dev/null 2>&1; then docker rm -f -v "$name"; fi
    ;;
  *)
    echo "Использование: $0 start | run <команда> | stop" >&2
    exit 2
    ;;
esac
