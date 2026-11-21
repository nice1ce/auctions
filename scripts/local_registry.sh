#!/usr/bin/env bash
set -euo pipefail

registry=${REGISTRY:-localhost:5000}
name=auctions-lab5-registry
repo=auctions-app
case "$registry" in
  localhost:[0-9]*|127.0.0.1:[0-9]*) ;;
  *) echo 'REGISTRY должен указывать на локальный адрес с портом' >&2; exit 2 ;;
esac
action=${1:?укажите up, down или publish}
if [[ "$action" == down ]]; then
  if docker container inspect "$name" >/dev/null 2>&1; then docker rm -f "$name"; fi
  exit 0
fi
user=${REGISTRY_USER:-ci}
password=${REGISTRY_PASSWORD:?укажите REGISTRY_PASSWORD}
[[ "$user" =~ ^[A-Za-z0-9_-]+$ && ${#password} -ge 12 ]] || {
  echo 'Нужно имя REGISTRY_USER без пробелов и пароль длиной от 12 символов' >&2
  exit 2
}

case "$action" in
  up)
    auth="$PWD/.ci-state/registry-auth"
    mkdir -p -m 700 "$auth"
    umask 077
    printf '%s\n' "$password" | htpasswd -i -B -n "$user" > "$auth/htpasswd"
    if docker container inspect "$name" >/dev/null 2>&1; then docker rm -f "$name" >/dev/null; fi
    docker run -d --name "$name" \
      -p "127.0.0.1:${registry##*:}:5000" \
      -e REGISTRY_AUTH=htpasswd -e REGISTRY_AUTH_HTPASSWD_REALM=auctions \
      -e REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd \
      -v "$auth:/auth:ro" -v auctions_lab5_registry:/var/lib/registry \
      registry:3.0.0 >/dev/null
    for _ in $(seq 30); do
      code=$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 2 "http://$registry/v2/" || true)
      if [[ "$code" == 401 ]]; then echo "Registry готов на $registry"; exit 0; fi
      sleep 1
    done
    echo "Registry $registry не ответил с HTTP 401" >&2
    exit 1
    ;;
  publish)
    image=${2:?укажите образ}
    revision=${GIT_SHA:-$(git rev-parse HEAD)}
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || { echo 'Нужен полный SHA коммита' >&2; exit 2; }
    export DOCKER_CONFIG
    DOCKER_CONFIG=$(mktemp -d)
    trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
    printf '%s\n' "$password" | docker login "$registry" --username "$user" --password-stdin
    for tag in "${image##*:}" "sha-$revision"; do
      target="$registry/$repo:$tag"
      docker tag "$image" "$target"
      docker push "$target"
      echo "Опубликован $target"
    done
    ;;
  *) echo "Неизвестная команда $action" >&2; exit 2 ;;
esac
