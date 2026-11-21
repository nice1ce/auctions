#!/usr/bin/env bash
set -euo pipefail

read -r -a compose <<< "${COMPOSE:-docker compose}"
compose() { "${compose[@]}" "$@"; }
mode=${1:?укажите проверку}
published=$(compose port nginx 8080)
url="http://127.0.0.1:${published##*:}"

die() { echo "[FAIL] $*" >&2; exit 1; }
api() { curl --noproxy '*' -fsS --max-time 10 "$@"; }
instance() {
  api -o /dev/null -D - "$url/health" \
    | awk 'tolower($1) == "x-instance-id:" { sub(/\r$/, "", $2); print $2 }'
}
responses() {
  local value
  for _ in $(seq "$1"); do
    value=$(instance)
    [[ -n "$value" ]] || die 'В ответе отсутствует X-Instance-Id'
    printf '%s\n' "$value"
  done
}
wait_healthy() {
  local service_id status
  service_id=$(compose ps -q "$1")
  for _ in $(seq 60); do
    status=$(docker inspect -f '{{.State.Health.Status}}' "$service_id")
    [[ "$status" == healthy ]] && return
    sleep 2
  done
  die "$1 не стал healthy"
}
sql() {
  compose exec -T db sh -c \
    'psql -q -AtX -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<<"$1"
}
fingerprint() {
  sql "SELECT md5(string_agg(value, '|' ORDER BY value)) FROM (
        SELECT 'auction:' || a::text AS value FROM auctions a
        UNION ALL SELECT 'seller:' || s::text FROM sellers s
        UNION ALL SELECT 'buyer:' || b::text FROM buyers b
        UNION ALL SELECT 'lot:' || l::text FROM lots l
        UNION ALL SELECT 'bid:' || d::text FROM bids d
        UNION ALL SELECT 'sale:' || x::text FROM sales x
        UNION ALL SELECT 'user:' || u::text FROM users u
        UNION ALL SELECT 'alembic:' || v::text FROM alembic_version v
      ) AS rows"
}
seed() {
  marker="ci-check-$(date +%s)-$$"
  api -X POST -H 'Content-Type: application/json' -d \
    "{\"name\":\"$marker\",\"email\":\"$marker@example.test\"}" "$url/api/sellers" >/dev/null
  before=$(fingerprint)
}
version() { api "$url/version" | python3 -c 'import json, sys; print(json.load(sys.stdin)["version"])'; }

case "$mode" in
  stop)
    id=$(compose ps -q app1)
    since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    compose stop app1
    [[ $(docker inspect -f '{{.State.ExitCode}}' "$id") == 0 ]] || die 'app1 завершился с ошибкой'
    log=$(docker logs --since "$since" "$id" 2>&1)
    [[ "$log" == *'Application shutdown complete'* && "$log" == *'соединения с БД закрыты'* ]] \
      || die 'нет записи о штатном завершении'
    [[ $(responses 10 | sort -u) == app2 ]] || die 'app2 не принял все запросы'
    compose start app1
    wait_healthy app1
    echo '[OK] SIGTERM, выход 0, 10/10 запросов обслужил app2'
    ;;
  balance)
    [[ $(responses 20 | sort -u) == $'app1\napp2' ]] || die 'нет балансировки'
    compose kill app1
    [[ $(responses 20 | sort -u) == app2 ]] || die 'нет переключения на app2'
    compose start app1
    wait_healthy app1
    active=
    for _ in $(seq 20); do
      active=$(responses 8 | sort -u)
      [[ "$active" == $'app1\napp2' ]] && break
      sleep 2
    done
    [[ "$active" == $'app1\napp2' ]] || die 'после запуска app1 не получает запросы'
    codes=$(api --no-fail --parallel --parallel-immediate --parallel-max 120 \
      -o /dev/null -w '%{http_code}\n' "$url/api/auctions?check=[1-120]" | sort | uniq -c | xargs)
    echo "Коды ответов в нагрузочной проверке: $codes"
    [[ "$codes" =~ ^[0-9]+\ 200\ [0-9]+\ 429$ ]] || die 'ожидались ответы 200 и 429'
    sleep 3
    echo '[OK] балансировка, отказ узла, возврат узла и ограничение частоты'
    ;;
  persistence)
    seed
    initial=$(version)
    old_container=$(compose ps -q db)
    compose down
    make --no-print-directory container-up
    [[ $(compose ps -q db) != "$old_container" && $(fingerprint) == "$before" ]] \
      || die 'данные изменились после пересоздания'
    updated="$initial-update-check"
    make --no-print-directory container-up APP_VERSION="$updated"
    [[ $(version) == "$updated" && $(fingerprint) == "$before" ]] || die 'обновление не подтверждено'
    make --no-print-directory container-up APP_VERSION="$initial"
    [[ $(version) == "$initial" && $(fingerprint) == "$before" ]] || die 'откат не подтверждён'
    echo '[OK] данные сохранились после пересоздания, обновления и отката'
    ;;
  restore)
    seed
    suffix="$(date +%s)-$$"
    copy="backups/restore-$suffix.sql"
    restored="auctions_lab5_restored_$suffix"
    bash scripts/container_db.sh backup "$copy"
    compose down
    export DB_VOLUME=$restored
    compose up -d db
    wait_healthy db
    [[ $(sql "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'") == 0 ]] \
      || die 'новый том не пуст'
    bash scripts/container_db.sh restore "$copy"
    make --no-print-directory container-up DB_VOLUME="$restored"
    volume=$(docker inspect -f '{{range .Mounts}}{{.Name}}{{end}}' "$(compose ps -q db)")
    [[ "$volume" == "$restored" && $(fingerprint) == "$before" ]] || die 'данные восстановления отличаются'
    api "$url/health/ready" >/dev/null
    echo "[OK] данные восстановлены в отдельный том $restored. Исходный том сохранён."
    ;;
  *) die "Неизвестная проверка $mode" ;;
esac
