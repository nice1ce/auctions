#!/usr/bin/env bash
# Lab 6: развёртывание Auction System на предэксплуатационный сервер (staging).
#
#   bash scripts/deploy.sh deploy <тег>    выпустить образ $IMAGE_REPO:<тег>
#   bash scripts/deploy.sh rollback        вернуть предыдущую успешную версию
#   bash scripts/deploy.sh status          что работает сейчас, история выпусков
#   bash scripts/deploy.sh down            остановить стенд, сохранив данные и историю
#
# Запускается pipeline (workflow deploy-staging на runner'е сервера от
# пользователя deploy) или вручную тем же пользователем: make deploy TAG=...
#
# Порядок выпуска (до шага 4 работающее окружение не затрагивается):
#   1. проверка: тег, файл настроек, обязательные переменные, блокировка;
#   2. получение образа из registry (на сервере образ не собирается);
#   3. подготовка каталога выпуска (compose, nginx, скрипты проверки);
#   4. резервная копия БД;
#   5. развёртывание: БД -> миграции -> app1 -> app2 -> nginx по одному
#      (пока новый app1 не healthy, запросы обслуживает app2 со старой версией);
#   6. проверка выпуска: контейнеры, служебный адрес, версия, основной сценарий.
# Если шаг 5 или 6 не прошёл, выпуск считается НЕУСПЕШНЫМ (код выхода != 0),
# а предыдущая версия автоматически возвращается (AUTO_ROLLBACK=1).
#
# Коды выхода: 2 — неверный тег или настройки; 3 — образ не получен (тег не
# найден / registry недоступен / нет доступа); 4 — выпуск не прошёл проверку,
# предыдущая версия возвращена; 5 — не удалось вернуть предыдущую версию;
# 6 — уже идёт другое развёртывание.
set -euo pipefail

SRC=$(cd "$(dirname "$0")/.." && pwd)
DEPLOY_ROOT=${DEPLOY_ROOT:-/srv/auctions-staging}
ENV_FILE=$DEPLOY_ROOT/staging.env
STATE=$DEPLOY_ROOT/state
RELEASES=$DEPLOY_ROOT/releases
BACKUPS=$DEPLOY_ROOT/backups
PROJECT=${DEPLOY_PROJECT:-auctions-staging}
AUTO_ROLLBACK=${AUTO_ROLLBACK:-1}
PULL_TIMEOUT=${PULL_TIMEOUT:-300}
WAIT_TIMEOUT=${WAIT_TIMEOUT:-180}
REQUIRED_VARS=(POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD HTTP_PORT DB_VOLUME IMAGE_REPO)
RELEASE_FILES=(
  docker-compose.yml
  deploy/staging/compose.override.yml
  nginx/default.conf
  scripts/deploy.sh
  scripts/container_check.py
  scripts/release_check.py
)
COMPOSE_FILES="docker-compose.yml:deploy/staging/compose.override.yml"

# ---- Вывод --------------------------------------------------------------------------

summary() { [[ -n "${GITHUB_STEP_SUMMARY:-}" ]] && printf '%s\n' "$*" >> "$GITHUB_STEP_SUMMARY"; return 0; }
step() { printf '\n== %s\n' "$*"; summary "- $*"; }
info() { printf '   %s\n' "$*"; }
ok() { printf '   [OK] %s\n' "$*"; }
fail() {
  local code=$1; shift
  printf '\n[FAIL] %s\n' "$*" >&2
  summary "" "**❌ $***"
  [[ -n "${GITHUB_ACTIONS:-}" ]] && echo "::error title=deploy::$*"
  exit "$code"
}

# ---- Настройки и состояние ---------------------------------------------------------

env_value() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }

load_env() {
  [[ -f "$ENV_FILE" ]] || fail 2 "нет файла настроек $ENV_FILE (deploy/staging/setup-server.sh)"
  local mode var value missing=""
  mode=$(python3 -c 'import os, stat, sys; print(f"{stat.S_IMODE(os.stat(sys.argv[1]).st_mode):o}")' "$ENV_FILE")
  [[ "$mode" == 600 || "$mode" == 400 ]] || fail 2 "$ENV_FILE доступен другим пользователям (права $mode, нужно 600)"
  for var in "${REQUIRED_VARS[@]}"; do
    value=$(env_value "$var")
    [[ "$var" == IMAGE_REPO && -n "${IMAGE_REPO:-}" ]] && continue
    if [[ -z "$value" || "$value" == __GENERATED__ ]]; then missing="$missing $var"; fi
  done
  [[ -z "$missing" ]] || fail 2 "в $ENV_FILE не заданы переменные:$missing"
  IMAGE_REPO=${IMAGE_REPO:-$(env_value IMAGE_REPO)}
  HTTP_PORT=$(env_value HTTP_PORT)
  [[ "$HTTP_PORT" =~ ^[1-9][0-9]{0,4}$ && "$HTTP_PORT" -le 65535 ]] \
    || fail 2 "HTTP_PORT должен быть числом от 1 до 65535: '$HTTP_PORT'"
  [[ "$(env_value POSTGRES_PASSWORD)" =~ ^[A-Za-z0-9_-]{12,}$ ]] \
    || fail 2 "POSTGRES_PASSWORD короче 12 символов или содержит символы кроме [A-Za-z0-9_-]"
}

validate_tag() {
  local tag=$1
  [[ -n "$tag" ]] || fail 2 "не указан тег образа"
  [[ "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || fail 2 "неверный тег образа: '$tag'"
  [[ "$tag" != latest ]] || fail 2 "тег latest запрещён — указывайте конкретную версию"
}

lock() {
  mkdir -p "$STATE" "$RELEASES" "$BACKUPS"
  exec 9>"$DEPLOY_ROOT/deploy.lock"
  # Блокировка привязана к открытому дескриптору, который остаётся у Bash.
  python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null \
    || fail 6 "уже идёт другое развёртывание (блокировка $DEPLOY_ROOT/deploy.lock)"
}

state_get() { cat "$STATE/$1" 2>/dev/null || true; }

log_history() {
  printf '%s\t%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$3" \
    "${GITHUB_ACTOR:-$(id -un)}" >> "$STATE/history.tsv"
}

# ---- Compose в каталоге выпуска ----------------------------------------------------

release_env() {
  local dir=$1; shift
  cd "$dir" || return 1
  # make экспортирует локальный .env. Параметры стенда читает Compose из staging.env.
  unset POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD HTTP_PORT HTTP_BIND DB_VOLUME
  unset APP_NAME SESSION_TTL_DAYS COOKIE_SECURE DEPLOY_ENVIRONMENT
  export COMPOSE_PROJECT_NAME=$PROJECT COMPOSE_FILE=$COMPOSE_FILES
  export APP_IMAGE APP_VERSION=${RELEASE_VERSION:-staging}
  "$@"
}

compose_in() ( release_env "$1" docker compose "${@:2}" )

release_meta() {
  # Метаданные образа выпуска: IMAGE, VERSION, COMMIT.
  sed -n "s/^$2=//p" "$RELEASES/$1/RELEASE"
}

# ---- Шаги выпуска ------------------------------------------------------------------

pull_image() {
  local image=$1 output
  if output=$(python3 - "$PULL_TIMEOUT" "$image" 2>&1 <<'PY'
import subprocess
import sys

try:
    raise SystemExit(subprocess.run(["docker", "pull", sys.argv[2]], timeout=int(sys.argv[1])).returncode)
except subprocess.TimeoutExpired:
    print(f"Docker pull не завершился за {sys.argv[1]} с", file=sys.stderr)
    raise SystemExit(124) from None
PY
  ); then
    ok "образ получен: $image"
    return 0
  fi
  info "${output//$'\n'/$'\n'   }"
  if grep -qiE "manifest unknown|not found|no such manifest" <<<"$output"; then
    fail 3 "тег не найден в registry: $image (работающая версия не изменена)"
  elif grep -qiE "denied|unauthorized|authentication required" <<<"$output"; then
    fail 3 "нет доступа к registry для $image (работающая версия не изменена)"
  else
    fail 3 "registry недоступен, образ $image не получен (работающая версия не изменена)"
  fi
}

image_digest() {
  local image=$1 digest
  while IFS= read -r digest; do
    if [[ "$digest" == "${image%:*}"@sha256:* ]]; then
      printf '%s\n' "$digest"
      return 0
    fi
  done < <(docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$image")
  return 1
}

prepare_release() {
  local tag=$1 image=$2 dir=$RELEASES/$1
  rm -rf "$dir.tmp"
  for file in "${RELEASE_FILES[@]}"; do
    mkdir -p "$(dirname "$dir.tmp/$file")"
    install -m 644 "$SRC/$file" "$dir.tmp/$file"
  done
  chmod 755 "$dir.tmp/scripts/deploy.sh"
  ln -s ../../staging.env "$dir.tmp/.env"
  {
    echo "IMAGE=$image"
    echo "VERSION=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image")"
    echo "COMMIT=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")"
    echo "DIGEST=${image#*@}"
  } > "$dir.tmp/RELEASE"
  rm -rf "$dir"
  mv "$dir.tmp" "$dir"
}

backup_db() {
  local current=$1 dir=$RELEASES/$1 file image running
  if [[ -z "$current" || ! -d "$dir" ]]; then
    info "БД ещё не запущена — резервная копия не нужна"
    return 0
  fi
  image=$(release_meta "$current" IMAGE)
  running=$(APP_IMAGE=$image compose_in "$dir" ps --status running -q db) \
    || fail 2 "не удалось проверить БД перед резервным копированием"
  if [[ -z "$running" ]]; then
    info "БД ещё не запущена — резервная копия не нужна"
    return 0
  fi
  file="$BACKUPS/pre-deploy-$(date -u +%Y%m%dT%H%M%SZ)-$$-$current.sql"
  if ! (umask 077; APP_IMAGE=$image compose_in "$dir" exec -T db sh -c \
    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-privileges' > "$file.tmp"); then
    rm -f "$file.tmp"
    fail 2 "не удалось сделать резервную копию БД перед выпуском"
  fi
  mv "$file.tmp" "$file"
  ok "резервная копия: $file ($(wc -c < "$file") байт)"
  python3 - "$BACKUPS" <<'PY'
from pathlib import Path
import sys

backups = Path(sys.argv[1]).glob("pre-deploy-*.sql")
for backup in sorted(backups, key=lambda item: item.stat().st_mtime_ns, reverse=True)[10:]:
    backup.unlink()
PY
}

activate() {
  local tag=$1 dir=$RELEASES/$1
  APP_IMAGE=$(release_meta "$tag" IMAGE)
  RELEASE_VERSION=$(release_meta "$tag" VERSION)
  compose_in "$dir" config -q || return 1
  info "БД"
  compose_in "$dir" up -d --no-build --remove-orphans --wait --wait-timeout "$WAIT_TIMEOUT" db || return 1
  info "миграции (alembic upgrade head)"
  compose_in "$dir" up -d --no-build --no-deps --force-recreate migrate || return 1
  local cid code
  cid=$(compose_in "$dir" ps -aq migrate)
  code=$(docker wait "$cid")
  compose_in "$dir" logs --no-log-prefix migrate | tail -n 5 | sed 's/^/     | /'
  [[ "$code" == 0 ]] || { info "миграции завершились с кодом $code"; return 1; }
  for service in app1 app2 nginx; do
    info "$service"
    compose_in "$dir" up -d --no-build --no-deps --wait --wait-timeout "$WAIT_TIMEOUT" "$service" \
      || { info "$service не стал healthy (healthcheck не прошёл или прошло ${WAIT_TIMEOUT} с)"; return 1; }
  done
}

verify() {
  local tag=$1 dir=$RELEASES/$1
  # Конфигурация (compose, nginx) — из каталога выпуска, а скрипты проверки —
  # всегда актуальные из текущей рабочей копии (важно при возврате версии).
  if [[ "$SRC" != "$dir" ]]; then
    install -m 644 "$SRC/scripts/container_check.py" "$SRC/scripts/release_check.py" "$dir/scripts/"
  fi
  APP_IMAGE=$(release_meta "$tag" IMAGE)
  RELEASE_VERSION=$(release_meta "$tag" VERSION)
  info "контейнеры (container_check --runtime-only)"
  (release_env "$dir" python3 scripts/container_check.py --runtime-only --wait 120) || return 1
  info "служебный адрес, версия и основной сценарий (release_check)"
  python3 "$dir/scripts/release_check.py" --url "http://127.0.0.1:$HTTP_PORT" \
    --version "$RELEASE_VERSION" --commit "$(release_meta "$tag" COMMIT)" || return 1
}

switch_current() {
  local tag=$1 previous=$2
  [[ -n "$previous" && "$previous" != "$tag" ]] && echo "$previous" > "$STATE/previous"
  echo "$tag" > "$STATE/current"
  ln -sfn "releases/$tag" "$DEPLOY_ROOT/current"
}

recover() {
  # Возврат предыдущей версии после неуспешного выпуска.
  local failed=$1 previous=$2 reason=$3
  log_history "$failed" "$(release_meta "$failed" COMMIT)" "failed: $reason"
  if [[ "$AUTO_ROLLBACK" != 1 || -z "$previous" || "$previous" == "$failed" || ! -d "$RELEASES/$previous" ]]; then
    fail 4 "выпуск $failed НЕУСПЕШЕН ($reason); предыдущей версии для возврата нет"
  fi
  step "Возврат предыдущей версии $previous"
  if activate "$previous" && verify "$previous"; then
    switch_current "$previous" ""
    log_history "$previous" "$(release_meta "$previous" COMMIT)" "restored after $failed"
    summary "**↩️ Работает предыдущая версия $previous**"
    fail 4 "выпуск $failed НЕУСПЕШЕН ($reason); предыдущая версия $previous возвращена и проверена"
  fi
  log_history "$previous" "$(release_meta "$previous" COMMIT)" "restore failed"
  fail 5 "выпуск $failed НЕУСПЕШЕН ($reason), и вернуть $previous не удалось — нужна ручная работа"
}

# ---- Команды -------------------------------------------------------------------------

cmd_deploy() {
  local tag=${1:-} image previous pinned commit recorded version
  step "1. Предварительная проверка"
  validate_tag "$tag"
  load_env
  lock
  image="$IMAGE_REPO:$tag"
  previous=$(state_get current)
  ok "тег $tag, настройки $ENV_FILE, работает сейчас: ${previous:-ничего}"
  summary "Выпуск \`$image\` на staging (сейчас: \`${previous:-—}\`)"

  step "2. Получение образа из registry"
  pull_image "$image"
  pinned=$(image_digest "$image") || fail 3 "не удалось получить digest приложения $image"
  commit=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$pinned")
  version=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$pinned")
  [[ "$commit" =~ ^[0-9a-f]{40}$ && "$version" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] \
    || fail 3 "в образе $image нет корректных метаданных версии и commit"
  if [[ -n "${EXPECTED_COMMIT:-}" && "$commit" != "$EXPECTED_COMMIT" ]]; then
    fail 3 "образ $image собран из commit $commit, ожидался $EXPECTED_COMMIT"
  fi
  step "3. Подготовка выпуска $tag"
  recorded=""
  if [[ -f "$RELEASES/$tag/RELEASE" ]]; then recorded=$(release_meta "$tag" IMAGE); fi
  if [[ "$recorded" == *@sha256:* && "$recorded" != "$pinned" ]]; then
    fail 3 "тег $tag уже использован с другим digest. Опубликуйте выпуск под новым тегом"
  fi
  if [[ "$recorded" != "$pinned" ]]; then prepare_release "$tag" "$pinned"; fi
  ok "$RELEASES/$tag (версия $(release_meta "$tag" VERSION), commit $(release_meta "$tag" COMMIT))"

  step "4. Резервная копия БД"
  backup_db "$previous"

  step "5. Развёртывание (по одному сервису)"
  activate "$tag" || recover "$tag" "$previous" "развёртывание / healthcheck"

  step "6. Проверка выпуска"
  verify "$tag" || recover "$tag" "$previous" "проверка после развёртывания"

  switch_current "$tag" "$previous"
  log_history "$tag" "$(release_meta "$tag" COMMIT)" "success"
  summary "" "**✅ Выпуск $tag успешен** (версия $(release_meta "$tag" VERSION))"
  printf '\n[OK] Выпуск %s успешен: http://127.0.0.1:%s\n' "$tag" "$HTTP_PORT"
}

cmd_rollback() {
  local current previous image
  step "1. Предварительная проверка"
  load_env
  lock
  current=$(state_get current)
  previous=$(state_get previous)
  [[ -n "$previous" && -d "$RELEASES/$previous" ]] || fail 2 "нет предыдущей версии для возврата"
  image=$(release_meta "$previous" IMAGE)
  ok "возврат: ${current:-—} -> $previous ($image)"
  summary "Возврат staging: \`${current:-—}\` → \`$previous\`"

  step "2. Образ предыдущей версии"
  if docker image inspect "$image" >/dev/null 2>&1; then
    ok "образ есть на сервере: $image"
  else
    pull_image "$image"
  fi

  step "3. Резервная копия БД"
  backup_db "$current"

  step "4. Развёртывание $previous"
  activate "$previous" || {
    log_history "$previous" "$(release_meta "$previous" COMMIT)" "rollback failed"
    fail 5 "не удалось развернуть $previous"
  }
  step "5. Проверка"
  verify "$previous" || {
    log_history "$previous" "$(release_meta "$previous" COMMIT)" "rollback failed"
    fail 5 "версия $previous не прошла проверку"
  }
  switch_current "$previous" "$current"
  log_history "$previous" "$(release_meta "$previous" COMMIT)" "rollback from ${current:-—}"
  summary "" "**↩️ Возврат выполнен: работает $previous**"
  printf '\n[OK] Работает предыдущая версия %s\n' "$previous"
}

cmd_status() {
  local current previous
  current=$(state_get current)
  previous=$(state_get previous)
  echo "Текущая версия:    ${current:-—}"
  echo "Предыдущая версия: ${previous:-—}"
  if [[ -n "$current" && -d "$RELEASES/$current" ]]; then
    echo "Образ:             $(release_meta "$current" IMAGE)"
    APP_IMAGE=$(release_meta "$current" IMAGE) compose_in "$RELEASES/$current" ps \
      --format 'table {{.Service}}\t{{.Image}}\t{{.Status}}' || true
    curl -fsS "http://127.0.0.1:$(env_value HTTP_PORT)/version" 2>/dev/null && echo || true
  fi
  echo "История выпусков (последние 10):"
  tail -n 10 "$STATE/history.tsv" 2>/dev/null | tr '\t' ' ' || true
}

cmd_down() {
  local current
  load_env
  lock
  current=$(state_get current)
  [[ -n "$current" && -d "$RELEASES/$current" ]] || fail 2 "нет зарегистрированного выпуска"
  APP_IMAGE=$(release_meta "$current" IMAGE) compose_in "$RELEASES/$current" down
}

case "${1:-}" in
  deploy) cmd_deploy "${2:-}" ;;
  rollback) cmd_rollback ;;
  status) cmd_status ;;
  down) cmd_down ;;
  *) echo "использование: $0 deploy <тег> | rollback | status | down" >&2; exit 2 ;;
esac
