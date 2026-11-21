#!/usr/bin/env bash
set -euo pipefail

stage=${1:?укажите стадию}
export VENV=/tmp/auctions-venv
export COMPOSE_PROJECT_NAME="auctions-lab5-ci-$stage"
export DB_VOLUME="auctions_lab5_ci_${stage}_$(openssl rand -hex 5)"
export POSTGRES_DB=auction_db POSTGRES_USER=auction
export POSTGRES_PASSWORD=${CI_DB_PASSWORD:-$(openssl rand -hex 24)}
if [[ ! "$POSTGRES_PASSWORD" =~ ^[A-Za-z0-9_-]{12,}$ ]]; then
  echo 'CI_DB_PASSWORD должен содержать от 12 символов A–Z, a–z, 0–9, _ или -' >&2
  exit 2
fi
export DATABASE_URL="postgresql+psycopg://auction:$POSTGRES_PASSWORD@127.0.0.1:5432/auction_db"
export TEST_DATABASE_URL="postgresql+psycopg://auction:$POSTGRES_PASSWORD@127.0.0.1:5432/auction_test"
export APP_VERSION=${APP_VERSION:-$(sed -n 's/^APP_VERSION=//p' .env.example)}
image="auctions-app:$APP_VERSION"
mkdir -p reports

case "$stage" in
  style|tests|migrations|backup|security) make -e setup-tools ;;
esac
case "$stage" in
  tests|migrations|backup)
    trap 'make -e down' EXIT
    make -e up db-wait
    ;;
esac

case "$stage" in
  style)
    make -ek policy lint format-check
    ;;
  tests)
    make -e test
    ;;
  migrations)
    make -e db-reset migrate-check migrate-roundtrip 2>&1 | tee reports/migrations.log
    ;;
  backup)
    make -e migrate backup-check 2>&1 | tee reports/backup.log
    ;;
  security)
    make -ek sast secrets-scan deps-audit
    ;;
  build)
    docker build --build-arg "APP_VERSION=$APP_VERSION" \
      --label "org.opencontainers.image.revision=${GIT_SHA:?}" --tag "$image" .
    docker save "$image" > /ci-state/image.tar
    ;;
  image-scan|container|publish|ghcr)
    docker load --input /ci-state/image.tar
    case "$stage" in
      image-scan) make -e image-scan IMAGE="$image" ;;
      container)
        trap 'docker compose logs --no-color > reports/compose.log 2>&1 || true; make -e container-down' EXIT
        export CONTAINER_CHECK_FLAGS=--no-build
        make -e container-up 2>&1 | tee reports/container-up.txt
        make -e container-stop-check container-lb-check 2>&1 | tee reports/container-runtime.txt
        make -e container-persistence-check CONTAINER_CHECK_FLAGS= 2>&1 | tee reports/persistence.txt
        make -e container-restore-check 2>&1 | tee reports/restore.txt
        ;;
      publish)
        export REGISTRY_PASSWORD=${LOCAL_REGISTRY_PASSWORD:-$(openssl rand -hex 24)}
        trap 'make -e registry-down' EXIT
        make -e registry-up image-publish IMAGE="$image" | tee reports/registry.txt
        ;;
      ghcr)
        export DOCKER_CONFIG
        DOCKER_CONFIG=$(mktemp -d)
        trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
        printf '%s\n' "${GHCR_TOKEN:?}" | docker login ghcr.io -u "${GHCR_USER:?}" --password-stdin
        for tag in "$APP_VERSION" "sha-${GIT_SHA:?}"; do
          target="${GHCR_IMAGE:?}:$tag"
          docker tag "$image" "$target"
          docker push "$target"
        done
        ;;
    esac
    ;;
  *)
    echo "Неизвестная стадия CI: $stage" >&2
    exit 2
    ;;
esac
