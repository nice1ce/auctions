#!/usr/bin/env bash
set -euo pipefail
read -r -a compose <<< "${COMPOSE:-docker compose}"
command_name=${1:?укажите backup или restore}
file=${2:?укажите путь к копии}

case "$command_name" in
  backup)
    mkdir -p "$(dirname "$file")"
    tmp=$(mktemp "$file.XXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    "${compose[@]}" exec -T db sh -c \
      'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-privileges' >"$tmp"
    mv "$tmp" "$file"
    echo "Резервная копия записана в $file"
    ;;
  restore)
    test -s "$file"
    "${compose[@]}" exec -T db sh -c \
      'psql -q -X -v ON_ERROR_STOP=1 --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <"$file"
    echo "Восстановлено из $file"
    ;;
  *)
    echo "Неизвестная команда $command_name" >&2
    exit 2
    ;;
esac
