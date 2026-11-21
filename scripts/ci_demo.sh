#!/usr/bin/env bash
set -euo pipefail
demo=${1:?укажите тип демонстрации}
case "$demo" in
  good|defect|secret|delete-test|skip-test|lower-coverage|disable-check|weaken-lint) ;;
  *) echo "Неизвестная демонстрация $demo" >&2; exit 2 ;;
esac
if [[ -n $(git status --porcelain) ]]; then
  echo 'Перед демонстрацией закоммитьте изменения в рабочем дереве.' >&2
  exit 1
fi
git switch -c "demo/lab5-$demo-$(date +%s)"
python3 - "$demo" <<'PY'
from pathlib import Path
from secrets import token_hex
import sys

def replace(path, old, new):
    file = Path(path)
    source = file.read_text()
    if source.count(old) != 1:
        raise SystemExit(f"Не найдена однозначная точка изменения в {path}")
    file.write_text(source.replace(old, new))

match sys.argv[1]:
    case "good":
        with Path("README.md").open("a") as readme:
            readme.write("\nПроверочный коммит для демонстрации CI ЛР5.\n")
    case "defect":
        replace("app/services.py", "if bid.amount < minimum:", "if bid.amount <= minimum:")
    case "secret":
        fake = "LAB5_DEMO_" + token_hex(12)
        Path("demo-secret.txt").write_text(f'lab5_demo_token = "{fake}"\n')
    case "delete-test":
        Path("tests/test_business_rule.py").unlink()
    case "skip-test":
        test = Path("tests/test_health.py")
        test.write_text("import pytest\n\npytestmark = pytest.mark.skip\n\n" + test.read_text())
    case "lower-coverage":
        replace("pyproject.toml", "fail_under = 85", "fail_under = 50")
    case "disable-check":
        replace(".github/workflows/ci.yml", "needs: [checks, image, validation]", "needs: [image]")
    case "weaken-lint":
        replace("pyproject.toml", 'select = ["E", "F", "W", "B"]', 'select = ["F"]')
PY
git add -A
git commit -m "demo(lab5): $demo"
git status --short --branch
