#!/usr/bin/env bash
# Lab 6, п. 13 и проверка на защите: образы для моделирования выпусков.
#
#   REGISTRY_PASSWORD=... bash scripts/release_demo.sh <вид>   # make release-demo KIND=<вид>
#
# Собирает образ из текущего commit с внесённой ошибкой (в отдельном
# git worktree, рабочая копия не меняется) и публикует его в локальный registry
# (make registry-up) с тегом <версия>-demo-<вид>. Это делает машина
# разработчика; сервер staging, как и для обычных выпусков, только скачивает
# готовый образ.
#
#   good             исправный образ (для демонстрации возврата версии)
#   broken-health    /health/ready всегда 503 -> контейнер не становится healthy
#   broken-scenario  приложение здоровое, но приём ставок падает (500) ->
#                    основной сценарий не проходит
#
# Такие ошибки обычные тесты CI поймали бы, поэтому через CI эти образы не
# собираются — они имитируют дефект, проявившийся только на окружении.
set -euo pipefail

KIND=${1:-}
REGISTRY=${REGISTRY:-localhost:5000}
REGISTRY_USER=${REGISTRY_USER:-ci}
ROOT=$(cd "$(dirname "$0")/.." && pwd)

die() { echo "ОШИБКА: $*" >&2; exit 1; }

case "$KIND" in
  good | broken-health | broken-scenario) ;;
  *) die "вид: good | broken-health | broken-scenario" ;;
esac
[[ -n "${REGISTRY_PASSWORD:-}" ]] || die "задайте REGISTRY_PASSWORD (пароль локального registry)"

base=$(sed -n 's/^APP_VERSION=//p' "$ROOT/.env.example")
sha=$(git -C "$ROOT" rev-parse HEAD)
tag=${TAG:-"${base}-demo-${KIND}"}
[[ "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ && "$tag" != latest ]] || die "неверный TAG: $tag"
image="$REGISTRY/auctions-app:$tag"
work=$(mktemp -d)
trap 'git -C "$ROOT" worktree remove --force "$work" >/dev/null 2>&1 || rm -rf "$work"' EXIT

git -C "$ROOT" worktree add --detach -q "$work" "$sha"
case "$KIND" in
  broken-health)
    python3 - "$work/app/main.py" <<'EOF'
import sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
old = '        db.execute(text("SELECT 1"))\n'
assert old in s, "не найдена проверка готовности"
p.write_text(s.replace(old, '        raise SQLAlchemyError("demo: сломанная проверка готовности")\n'), encoding="utf-8")
EOF
    ;;
  broken-scenario)
    python3 - "$work/app/services.py" <<'EOF'
import sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
old = "def place_bid(db: Session, lot: Lot, bid: Bid) -> Bid:\n"
assert old in s, "не найдена place_bid"
p.write_text(s.replace(old, old + '    raise RuntimeError("demo: сломан приём ставок")\n'), encoding="utf-8")
EOF
    ;;
esac

echo "Сборка $image (commit ${sha:0:12}, вид: $KIND)"
docker build -q --build-arg "APP_VERSION=$tag" --build-arg "GIT_SHA=$sha" -t "$image" "$work" >/dev/null
printf '%s' "$REGISTRY_PASSWORD" | docker login "$REGISTRY" -u "$REGISTRY_USER" --password-stdin >/dev/null
docker push -q "$image" >/dev/null
echo "Опубликован $image"
echo "Развёртывание: workflow deploy-staging (action=deploy, registry=local, tag=$tag)"
echo "          или на сервере: IMAGE_REPO=$REGISTRY/auctions-app make deploy TAG=$tag"
