# Continuous Integration (Lab 5)

## 1. Выбор системы CI

**GitHub Actions на раннерах GitHub.** Репозиторий уже на GitHub, поэтому CI
подключается без отдельного сервера: GitLab требует ~16 ГБ ОЗУ, а Jenkins/TeamCity
на ВМ за NAT не получили бы вебхуки GitHub без туннеля. Для публичного
репозитория раннеры, кэш, артефакты, секреты, CODEOWNERS и наборы правил
(rulesets) бесплатны. «Локальный docker hub» — собственный Docker Registry,
который поднимается в стадии `publish` (и так же на любой машине: `make registry-up`).

| Файл | Назначение |
|---|---|
| `.github/workflows/ci.yml` | pipeline: стадии проверок, сборка, публикация |
| `.github/workflows/guard.yml` | страж критических файлов (`pull_request_target`) |
| `.github/actions/setup-project/action.yml` | запуск DinD, подготовка `.env` и `make setup` внутри вложенного Docker |
| `.github/CODEOWNERS` | владельцы критических файлов |
| `.github/rulesets/main.json` | правила ветки `main` (импорт в GitHub) |
| `scripts/ci_guard.py` | поиск ослаблений приёмки в PR |
| `scripts/vuln_gate.py` | проверка зависимостей (pip-audit) и анализ образа (Trivy) |
| `scripts/local_registry.sh` | локальный Docker Registry с паролем, публикация образа |
| `scripts/ci_demo.sh` | демонстрационные ветки (п. 15–16) |
| `security/vulnerability-allowlist.toml` | обоснованные исключения уязвимостей |
| `.gitleaks.toml` | настройки поиска секретов |

## 2. Pipeline

Каждое проверочное задание запускает свой Docker daemon в контейнере DinD на
изолированном GitHub-hosted runner. `scripts/ci_dind.sh` выполняет команды
`make` во вложенном контейнере с Python и Docker CLI. Контейнеры PostgreSQL,
Compose и тестового registry использует этот же вложенный daemon. Checkout,
кэш и передачу артефактов выполняет GitHub Actions. Так выполняется уточнение
методички от 12 ноября 2026 года о проверках внутри DinD.

```
prepare ─► style ─┬─► tests ───────┐
                  ├─► migrations ──┤
                  ├─► backup ──────┤
                  ├─► security ────┼─► publish ─► локальный registry (+ GHCR для main)
                  └─► build ─┬─► image-scan ─┤
                             └─► container ──┘
guard (отдельный workflow, только для PR в main)
```

| Стадия | Команды (те же, что локально) | Отчёты (артефакты) |
|---|---|---|
| `prepare` | версия `0.1.0-<sha7>` из `.env.example` и commit SHA | сводка |
| `style` | `make policy`, `make lint`, `make format-check` | `ruff.xml` (JUnit), `black.diff` |
| `tests` | `make test` на PostgreSQL 17.2, **отдельная БД `auction_test`** | `junit.xml`, `coverage.xml`, `htmlcov/`, сводка |
| `migrations` | `make db-reset`, `make migrate-check`, `make migrate-roundtrip` | журнал |
| `backup` | `make migrate`, `make backup-check` | журнал |
| `security` | `make sast` (bandit), `make secrets-scan` (gitleaks, вся история), `make deps-audit` (pip-audit) | `bandit.json`, `gitleaks.sarif`, `pip-audit-*.json`, `deps-audit.md` |
| `build` | сборка образа по `Dockerfile`, тег `auctions-app:0.1.0-<sha7>`, кэш слоёв | образ (tar) для следующих стадий |
| `image-scan` | `make image-scan` (Trivy) | `trivy-image.json`, `image-scan.md` |
| `container` | `make container-check`, `container-up`, `container-stop-check`, `container-lb-check`, `container-persistence-check`, `container-restore-check` | вывод проверок, `compose.log` |
| `publish` | `make registry-up`, `make image-publish`; для `main` — push в GHCR | сводка с digest |

**Запуск:** `push` в любую ветку, создание и обновление PR в `main`, `push` в
`main` (после слияния), а также вручную (`workflow_dispatch`).

**Публикация** (`publish`) зависит от всех стадий (`needs`) и не выполняется,
если упала хотя бы одна. Проверяется ровно тот образ, который будет опубликован:
`build` сохраняет его в артефакт, `image-scan`, `container` и `publish`
загружают этот же tar (`container-check --no-build`).

**Тег образа** связан с commit SHA: `auctions-app:<версия>-<sha7>` и
`sha-<полный SHA>`, тег `latest` запрещён (`scripts/local_registry.sh`).

**Кэширование.** GitHub Actions сохраняет пакеты pip, локальный кэш Buildx и базу Trivy из `.ci-cache/`. Ключ Trivy обновляется раз в день.

## 3. Настройка репозитория (один раз)

Выполняется владельцем репозитория. Команды `gh` — из корня клона.

1. **Слить файлы Lab 5 в `main`** до включения правил: workflow `guard`
   (`pull_request_target`) берётся из основной ветки, поэтому должен там быть.
2. **Убрать из git старые отчёты** (теперь они артефакты CI):
   `git rm -r --cached reports && git commit -m "reports — артефакты CI"`.
3. **Actions → General**: *Workflow permissions* — «Read repository contents»;
   *Fork pull request workflows* — «Require approval for all outside collaborators».
4. **Защищённые переменные** (Settings → Secrets and variables → Actions):
   ```bash
   gh secret set CI_DB_PASSWORD --body "$(openssl rand -hex 16)"         # БД в CI
   gh secret set LOCAL_REGISTRY_PASSWORD --body "$(openssl rand -hex 16)" # локальный registry
   gh variable set LOCAL_REGISTRY_USER --body ci                          # не секрет
   ```
   GHCR использует автоматический `GITHUB_TOKEN` (права `packages: write`
   выданы только стадии `publish`). Значения секретов маскируются в журналах.
5. **Метка подтверждения ослабления:**
   `gh label create acknowledged-weakening --color B60205 --description "Осознанное ослабление приёмки (решение владельца кода)"`
6. **Набор правил для `main`:**
   `gh api -X POST repos/nice1ce/auctions/rulesets --input .github/rulesets/main.json`
   (или Settings → Rules → Rulesets → New ruleset → Import a ruleset).
   Правила: только через PR, 1 одобрение, **обязательное одобрение владельца
   кода**, сброс одобрений при новых коммитах, одобрение последнего push другим
   участником, все стадии CI и `guard` — обязательные проверки, запрет force-push
   и удаления ветки, без исключений для администраторов.
7. **CODEOWNERS:** логины `nice1ce` и `the1RRK` должны иметь право записи;
   ошибки файла GitHub показывает на странице `.github/CODEOWNERS`.

## 4. Соответствие пунктам задания

| № | Требование | Реализация |
|---|---|---|
| 1 | Выбор CI | GitHub Actions (раздел 1) |
| 2 | Подключение репозитория и локального docker hub | workflow в репозитории; Docker Registry 2.8.3 с паролем (`make registry-up`) |
| 3 | Запуск при push, PR и изменении `main` | `on: push / pull_request / workflow_dispatch` |
| 4 | Те же команды, что локально | все стадии вызывают make-цели; локально всё сразу — `make ci` |
| 5 | Разделение pipeline | стадии `style`, `tests`, `migrations`, `backup`, `security`, `image-scan`, `container`, `build`, `publish` |
| 6 | Отдельная тестовая БД | `TEST_DATABASE_URL` → `auction_test`; conftest не запускается на рабочей БД |
| 7 | Отчёты тестов и анализаторов | артефакты `reports-*` (JUnit, покрытие, ruff, bandit, gitleaks, pip-audit, Trivy) + сводки |
| 8 | Кэширование зависимостей | pip, слои Docker, база Trivy |
| 9 | Тег из commit SHA | `<версия>-<sha7>`, `sha-<SHA>` |
| 10 | Нет публикации при падении проверки | `publish.needs` — все стадии; ruleset требует успешных проверок для слияния |
| 11 | Секреты в защищённых переменных | `CI_DB_PASSWORD`, `LOCAL_REGISTRY_PASSWORD`, `GITHUB_TOKEN`; в файлах паролей нет, gitleaks проверяет историю |
| 12 | Секреты, зависимости, образ | gitleaks, pip-audit, Trivy (раздел 5) |
| 13 | Защита критических файлов | CODEOWNERS + ruleset + страж (раздел 6) |
| 14 | Обязательная проверка изменений | `require_code_owner_review` в ruleset |
| 15 | Ослабление не проходит незаметно | страж блокирует PR; демонстрация — раздел 7 |
| 16 | Успешный и остановленный CI | `make ci-demo DEMO=good` / `DEMO=defect` |

## 5. Безопасность

| Проверка | Инструмент | Блокирует |
|---|---|---|
| Код | bandit 1.7.7 (`make sast`) | любую находку без обоснованного `# nosec` |
| Секреты | gitleaks 8.21.2 (`make secrets-scan`) | любой найденный секрет во **всей истории** git |
| Зависимости | pip-audit 2.10.1 (`make deps-audit`): `requirements.lock` (образ) и `.venv` (разработка) | любую известную уязвимость без исключения |
| Образ | Trivy 0.76.2 (`make image-scan`): пакеты ОС и Python | CRITICAL с доступным исправлением; HIGH и ниже — в отчёте |

Исключение (`security/vulnerability-allowlist.toml`) действует, только если у
него есть причина, меры защиты, кто одобрил и срок — просроченное исключение
снова блокирует CI. Добавление или продление исключения — ослабление (страж),
и файл защищён CODEOWNERS.

FastAPI, Starlette, Black и pytest обновлены. Версии рантайма согласованы
с `requirements.lock`. Повторный `make deps-audit` прошёл для lock-файла
и окружения разработки. Прежние исключения для Starlette и pytest удалены,
формат и правила согласования новых исключений сохранены.

## 6. Защита критических файлов приёмки

Критические файлы: тесты, `Makefile`, `pyproject.toml`, `scripts/`, `.github/`,
`security/`, `.gitleaks.toml`, Docker/Compose/nginx, зависимости, миграции,
`CONTRIBUTING.md`.

Три уровня защиты:

1. **CODEOWNERS + ruleset.** Изменение критического файла нельзя слить без
   одобрения владельца кода, а свой PR автор одобрить не может — изменение
   всегда видит второй участник. Прямой push в `main` запрещён.
2. **Страж (`guard`).** Ищет ослабления: удаление тестовых файлов, уменьшение
   числа тестов, `skip`/`xfail`, новые `# noqa`/`# nosec`/`# pragma: no cover`,
   снижение порога покрытия, удаление опций pytest, отключение правил ruff,
   изменение исключённых путей, удаление шагов из `make verify`, `|| true` и
   `--exit-zero` в целях проверок, удаление стадий и запусков make из pipeline,
   `continue-on-error` и `if: false`, сокращение `needs` у `publish`, новые
   исключения уязвимостей, изменение файлов правил (стража, CODEOWNERS,
   ruleset, `.gitleaks.toml`, скриптов политик).
   Workflow запускается по `pull_request_target`, то есть **код стража берётся
   из `main`**: PR, который правит `ci_guard.py` или `guard.yml`, проверяется
   прежней версией стража. Код PR только читается (`git show`) и не
   выполняется. Осознанное ослабление возможно лишь явно: владелец кода ставит
   метку `acknowledged-weakening`, а слияние всё равно требует его одобрения.
3. **Проверки в самом pipeline.** `make policy` запрещает пропуск тестов,
   снижение порога покрытия и исключения анализаторов без обоснования;
   `make container-check` — нарушения правил контейнеров.

Локально: `make ci-guard` (сравнение текущей ветки с `origin/main`).

## 7. Демонстрация (п. 15–16)

```bash
make ci-demo DEMO=good           # корректное изменение: /version + тест
make ci-demo DEMO=defect         # дефект: шаг ставки 10 вместо 100
make ci-demo DEMO=delete-test    # удаление теста
make ci-demo DEMO=skip-test      # пропуск теста
make ci-demo DEMO=lower-coverage # порог покрытия 85 -> 50
make ci-demo DEMO=disable-check  # continue-on-error у стадии tests
make ci-demo DEMO=weaken-lint    # отключены правила ruff B
```

Каждая команда создаёт ветку `demo/<сценарий>` от `origin/main`, отправляет её
и открывает PR (если установлен `gh`). `PUSH=0` — только локальная ветка.

| Сценарий | Что остановит | Результат |
|---|---|---|
| `good` | — | все стадии зелёные, образ опубликован в локальный registry; PR ждёт одобрения владельца кода (затронут `tests/`) |
| `defect` | `tests` (граничные значения ставки) | `publish` не запускается, слияние невозможно |
| `delete-test` | `guard`: удалён файл, тестов стало меньше | PR заблокирован |
| `skip-test` | `style` (`make policy`), `guard` | PR заблокирован |
| `lower-coverage` | `style` (`make policy`), `guard` | PR заблокирован |
| `disable-check` | `guard` (сам pipeline PR уже ослаблен — его ловит страж из `main`) | PR заблокирован |
| `weaken-lint` | `guard` | PR заблокирован |

Как проверено перед сдачей (локальная копия репозитория вместо GitHub):
страж на всех семи сценариях и ещё на семи способах ослабления (удаление
`sast` из `verify`, `|| true`, новое исключение уязвимости, удаление стадии,
`# noqa`, правка `guard.yml`, расширение `.gitleaks.toml`); PR, который
одновременно подменяет `ci_guard.py` и удаляет тест, — страж из `main` его
блокирует; шлюзы уязвимостей — на отчётах в форматах pip-audit и Trivy;
стадия `container` целиком — на имитационном стенде.

## 8. Замечания

* PR из форков не получают секретов — стадии с БД в них не запустятся; работа
  ведётся в ветках этого репозитория.
* Если при первом запуске pip-audit или Trivy найдут новую уязвимость, нужно
  обновить пакет либо добавить обоснованное исключение отдельным PR (страж и
  владелец кода его увидят).
* Для полной фиксации цепочки поставки действия (`uses:`) и образы
  инструментов можно закрепить по SHA/digest (`make pin-digest`).
