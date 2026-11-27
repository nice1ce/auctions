#!/usr/bin/env bash
# Lab 6, п. 1–2: однократная подготовка предэксплуатационного сервера (staging).
#
#   sudo RUNNER_TOKEN=<токен> bash deploy/staging/setup-server.sh
#
# Токен регистрации runner'а (действует 1 час):
#   gh api -X POST repos/nice1ce/auctions/actions/runners/registration-token -q .token
#
# Что делает:
#   * системный пользователь deploy — отдельная учётная запись pipeline: без
#     sudo, без пароля, владеет только /srv/auctions-staging; состоит в группе
#     docker (иначе не управлять контейнерами — см. docs/CD.md, «Безопасность»);
#   * каталог окружения /srv/auctions-staging (выпуски, состояние, копии БД);
#   * staging.env из шаблона со сгенерированным паролем БД (права 600);
#   * GitHub Actions runner с меткой staging, работающий как служба от deploy.
#     Runner сам забирает задания у GitHub — входящие порты открывать не нужно.
# Повторный запуск безопасен: существующие пользователь, настройки и runner
# не перезаписываются.
set -euo pipefail

REPO_URL=${REPO_URL:-https://github.com/nice1ce/auctions}
DEPLOY_USER=${DEPLOY_USER:-deploy}
DEPLOY_ROOT=${DEPLOY_ROOT:-/srv/auctions-staging}
RUNNER_DIR=/home/$DEPLOY_USER/actions-runner
RUNNER_LABELS=${RUNNER_LABELS:-staging}
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "ОШИБКА: $*" >&2; exit 1; }
ok() { echo "[OK] $*"; }

[[ $EUID -eq 0 ]] || die "запустите через sudo"
command -v docker >/dev/null || die "Docker не установлен"
docker compose version >/dev/null || die "нет Docker Compose v2"
major=$(docker version -f '{{.Server.Version}}' | cut -d. -f1)
((major >= 28)) || die "нужен Docker Engine >= 28 (сейчас $(docker version -f '{{.Server.Version}}'))"

# ---- Учётная запись pipeline ---------------------------------------------------
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/$DEPLOY_USER" --shell /bin/bash "$DEPLOY_USER"
  passwd -l "$DEPLOY_USER" >/dev/null
fi
usermod -aG docker "$DEPLOY_USER"
ok "пользователь $DEPLOY_USER (вход по паролю заблокирован, без sudo, группа docker)"

# ---- Каталог окружения -----------------------------------------------------------
install -d -o "$DEPLOY_USER" -g "$DEPLOY_USER" -m 750 \
  "$DEPLOY_ROOT" "$DEPLOY_ROOT/releases" "$DEPLOY_ROOT/state" "$DEPLOY_ROOT/backups"
ok "каталог $DEPLOY_ROOT"

env_file=$DEPLOY_ROOT/staging.env
if [[ ! -f "$env_file" ]]; then
  password=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  sed "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$password/" "$HERE/staging.env.example" > "$env_file"
  ok "настройки $env_file созданы, пароль БД сгенерирован"
else
  ok "настройки $env_file уже есть — не изменены"
fi
chown "$DEPLOY_USER:$DEPLOY_USER" "$env_file"
chmod 600 "$env_file"

# ---- GitHub Actions runner -------------------------------------------------------
if [[ -f "$RUNNER_DIR/.runner" ]]; then
  ok "runner уже зарегистрирован ($RUNNER_DIR)"
elif [[ -z "${RUNNER_TOKEN:-}" ]]; then
  echo "[!] RUNNER_TOKEN не задан — runner не установлен (см. начало файла)"
else
  arch=$(uname -m)
  case "$arch" in x86_64) arch=x64 ;; aarch64) arch=arm64 ;; *) die "архитектура $arch" ;; esac
  release=$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest)
  version=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"].lstrip("v"))' <<<"$release")
  sha=$(python3 -c '
import json, re, sys
body = json.load(sys.stdin)["body"]
m = re.search(r"<!-- BEGIN SHA linux-'"$arch"' -->([0-9a-f]{64})<!-- END SHA", body)
print(m.group(1) if m else "")' <<<"$release")
  tarball=/tmp/actions-runner-$version.tar.gz
  curl -fsSL -o "$tarball" \
    "https://github.com/actions/runner/releases/download/v$version/actions-runner-linux-$arch-$version.tar.gz"
  if [[ -n "$sha" ]]; then
    echo "$sha  $tarball" | sha256sum -c --quiet || die "контрольная сумма runner не совпала"
    ok "runner $version, контрольная сумма проверена"
  else
    echo "[!] контрольная сумма runner $version не найдена в описании выпуска"
  fi
  install -d -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$RUNNER_DIR"
  sudo -u "$DEPLOY_USER" tar -xzf "$tarball" -C "$RUNNER_DIR"
  "$RUNNER_DIR/bin/installdependencies.sh" >/dev/null
  sudo -u "$DEPLOY_USER" "$RUNNER_DIR/config.sh" --unattended --replace \
    --url "$REPO_URL" --token "$RUNNER_TOKEN" \
    --name "staging-$(hostname)" --labels "$RUNNER_LABELS" --work _work
  (cd "$RUNNER_DIR" && ./svc.sh install "$DEPLOY_USER" >/dev/null && ./svc.sh start >/dev/null)
  ok "runner staging-$(hostname) запущен как служба от $DEPLOY_USER"
fi

echo
echo "Готово. Дальше: GitHub -> Settings -> Environments -> staging (см. docs/CD.md)."
