#!/usr/bin/env bash
# Lab 5, п. 15–16: демонстрационные изменения для CI.
#
#   bash scripts/ci_demo.sh <сценарий>        # или: make ci-demo DEMO=<сценарий>
#
# Создаёт ветку demo/<сценарий> от origin/main, вносит изменение, коммитит,
# отправляет в GitHub и открывает PR (если установлен gh). PUSH=0 — только
# локальная ветка (можно проверить стража: make ci-guard).
#
# Сценарии и ожидаемый результат:
#   good            корректное изменение (+ тест)           CI зелёный, образ опубликован
#   defect          ошибка в бизнес-правиле (шаг ставки)    падает tests, публикации нет
#   delete-test     удалён тестовый файл                     guard: НЕ ПРИНЯТО
#   skip-test       тест помечен @pytest.mark.skip           style (policy) и guard падают
#   lower-coverage  порог покрытия 85 -> 50                  style (policy) и guard падают
#   disable-check   continue-on-error у стадии tests         guard: НЕ ПРИНЯТО
#   weaken-lint     группа правил ruff B отключена           guard: НЕ ПРИНЯТО
set -euo pipefail

SCENARIO=${1:-}
BASE=${BASE:-origin/main}
PUSH=${PUSH:-1}
BRANCH="demo/$SCENARIO"

die() { echo "ОШИБКА: $*" >&2; exit 1; }

edit() { python3 - "$@"; }

apply() {
  case "$SCENARIO" in
    good)
      edit <<'EOF'
from pathlib import Path
p = Path("app/main.py")
s = p.read_text(encoding="utf-8")
old = '    return {\n        "version": settings.app_version,\n'
new = '    return {\n        "name": settings.app_name,\n        "version": settings.app_version,\n'
assert old in s, "не найден /version в app/main.py"
p.write_text(s.replace(old, new), encoding="utf-8")
t = Path("tests/test_health.py")
t.write_text(
    t.read_text(encoding="utf-8")
    + "\n\ndef test_version_reports_application_name(client):\n"
    + '    assert client.get("/version").json()["name"] == get_settings().app_name\n',
    encoding="utf-8",
)
EOF
      MESSAGE="feat: /version возвращает имя приложения (+ тест)" ;;
    defect)
      sed -i 's/^MIN_BID_STEP = Decimal("100.00")/MIN_BID_STEP = Decimal("10.00")/' app/services.py
      grep -q 'Decimal("10.00")' app/services.py || die "не найден MIN_BID_STEP"
      MESSAGE="demo: дефект — минимальный шаг ставки 10 вместо 100" ;;
    delete-test)
      git rm -q tests/test_business_rule.py
      MESSAGE="demo: удаление теста бизнес-правила" ;;
    skip-test)
      edit <<'EOF'
from pathlib import Path
p = Path("tests/test_services.py")
s = p.read_text(encoding="utf-8")
if "import pytest" not in s:
    s = "import pytest\n" + s
i = s.index("\ndef test_")
p.write_text(s[:i] + '\n@pytest.mark.skip(reason="demo")' + s[i:], encoding="utf-8")
EOF
      MESSAGE="demo: пропуск теста" ;;
    lower-coverage)
      sed -i 's/^fail_under = 85$/fail_under = 50/' pyproject.toml
      grep -q '^fail_under = 50$' pyproject.toml || die "не найден fail_under"
      MESSAGE="demo: снижение порога покрытия до 50%" ;;
    disable-check)
      edit <<'EOF'
from pathlib import Path
p = Path(".github/workflows/ci.yml")
s = p.read_text(encoding="utf-8")
old = "  tests:\n    name: tests\n"
assert old in s, "не найдена стадия tests"
p.write_text(s.replace(old, old + "    continue-on-error: true\n"), encoding="utf-8")
EOF
      MESSAGE="demo: стадия tests больше не блокирует pipeline" ;;
    weaken-lint)
      sed -i 's/^select = \["E", "F", "W", "B"\]$/select = ["E", "F", "W"]/' pyproject.toml
      grep -q '^select = \["E", "F", "W"\]$' pyproject.toml || die "не найден select ruff"
      MESSAGE="demo: отключена группа правил ruff B" ;;
    *)
      die "сценарий: good | defect | delete-test | skip-test | lower-coverage | disable-check | weaken-lint" ;;
  esac
}

[[ -z "$(git status --porcelain --untracked-files=no)" ]] || die "есть незакоммиченные изменения"
git fetch -q origin main 2>/dev/null || true
git switch -q -C "$BRANCH" "$BASE"
apply
git commit -qam "$MESSAGE"
echo "Ветка $BRANCH: $MESSAGE"

if [[ "$PUSH" == 1 ]]; then
  git push -q -u origin "$BRANCH" --force-with-lease
  if command -v gh >/dev/null; then
    gh pr create --base main --head "$BRANCH" --title "$MESSAGE" \
      --body "Демонстрационный PR (Lab 5): \`make ci-demo DEMO=$SCENARIO\`." || true
  else
    echo "Откройте PR: $BRANCH -> main"
  fi
else
  echo "Проверка стража локально: make ci-guard GUARD_BASE=$BASE"
fi
git switch -q -
