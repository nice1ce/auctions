# ЛР5. Continuous Integration

## Установить исходники в GitHub

Используйте свежую распаковку архива рядом с папкой для клона.
Команды ниже устанавливают комплект в учебную ветку `lb5` существующего репозитория.
Перед первым push проверьте список изменений.

```bash
git clone --branch lb5 https://github.com/nice1ce/auctions.git auctions-ci
cp -a lab5-auctions/. auctions-ci/
cd auctions-ci
git rm --ignore-unmatch -- ci.yml guard.yml alembic/__init__.py alembic/versions/06e6709db00f_add_views_count_to_lot.py
git rm -r --cached --ignore-unmatch -- reports
git ls-files -z -- '*.pyc' | xargs -0 -r git rm --cached --ignore-unmatch --
git add .
git diff --cached --stat
git commit -m "Complete Lab 5 CI in Docker-in-Docker"
git push origin lb5
```

При первом push GitHub создаст запуск CI для `lb5`. На вкладке **Actions → CI**
видны результаты стадий и архивы отчётов.

## Настроить CI и защиту ветки

1. В **Settings → Secrets and variables → Actions** добавьте `CI_DB_PASSWORD` и
   `LOCAL_REGISTRY_PASSWORD`. Для PostgreSQL используйте от 12 букв, цифр, `_` или `-`.
   Команда `openssl rand -hex 24` генерирует подходящее значение. Для registry
   можно добавить переменную `LOCAL_REGISTRY_USER` со своим именем пользователя.
   Если секрет недоступен в PR из форка, контейнер проверки создаёт временный пароль для этого запуска.
2. Создайте label `ci-policy-approved` в GitHub. В `.github/CODEOWNERS` указан
   владелец `@nice1ce`. При необходимости добавьте другого участника с правом записи.
3. В **Settings → Rules → Rulesets** создайте branch ruleset для `lb5`. Включите
   **Require a pull request before merging**, одно одобрение, ревью CODEOWNERS
   и сброс старых одобрений при новых коммитах. Ограничьте удаление и force push.
4. Включите **Require status checks to pass** и добавьте **Lab 5 required**
   и **lab5/policy-guard**. GitHub предложит статусы после первого запуска CI
   и Guard на пробном PR в `lb5`. Выберите GitHub Actions источником статусов,
   если этот выбор доступен. Установите режим **Active**.

После установки в `main` примените к ней тот же ruleset. Публикация в GHCR
выполняется на push в `main` встроенным токеном с `packages: write`.
Если пакет `auctions-app` уже существует, предоставьте репозиторию право
записи в настройках этого пакета.

[Правила GitHub Rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets) · [GitHub Container Registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)

## Стадии и отчёты

| Стадия | Команды | Отчёт в GitHub Actions |
|---|---|---|
| style | `make policy lint format-check` | reports-style |
| tests | `make test` на отдельной `auction_test` | reports-tests |
| migrations | `make db-reset migrate-check migrate-roundtrip` | reports-migrations |
| backup | `make migrate backup-check` | reports-backup |
| security | `make sast secrets-scan deps-audit` | reports-security |
| build | `docker build`, `docker save` | commit-image |
| image-scan | `make image-scan` | reports-image-scan |
| container | `make container-up` и сценарии стенда | reports-container |
| publish | `make registry-up image-publish` | reports-publish |

GitHub запускает отдельный Docker daemon для каждой задачи. Команды исполняются
в его контейнере Python с теми же целями Makefile, что и локально.
Кэш pip привязан к версии Python и файлам зависимостей. После сборки
проверяется и публикуется сохранённый образ. Теги включают краткий и полный SHA.
Локальный registry с паролем работает внутри задания publish, а адрес и digest
образа видны в его журнале. Стадия GHCR запускается после успешной публикации
в учебный registry.

## Повторить проверку в DinD на Linux

Из корня Git-клона выполните команды ниже. Каждая проверка использует
отдельную БД в тестовом стенде. Запуск DinD требует доступа к Docker.

```bash
export GIT_SHA=$(git rev-parse HEAD)
export APP_VERSION=0.1.0-${GIT_SHA:0:12}
bash scripts/dind.sh start
for stage in style tests migrations backup security build image-scan container publish; do
  bash scripts/dind.sh run bash scripts/ci_stage.sh "$stage" || break
done
bash scripts/dind.sh stop
```

## Демонстрация на защите

Начинайте каждый сценарий с чистой ветки `lb5`. После команды откройте PR
в `lb5` и проверьте результаты в **Checks** и **Actions**. При демонстрации
публикации откройте отчёт `reports-publish` и найдите теги с SHA.

| Действие | Команда | Результат |
|---|---|---|
| Корректное изменение | `make ci-demo DEMO=good` | Проверки и публикация проходят |
| Дефект в правиле ставки | `make ci-demo DEMO=defect` | Тест падает, сборка и публикация пропускаются |
| Синтетический секрет | `make ci-demo DEMO=secret` | Gitleaks обнаруживает учебный маркер, публикация пропускается |
| Удалённый тест | `make ci-demo DEMO=delete-test` | Статус `lab5/policy-guard` блокирует слияние |
| Отключённая проверка | `make ci-demo DEMO=disable-check` | Статус `lab5/policy-guard` блокирует слияние |
| Снижено покрытие | `make ci-demo DEMO=lower-coverage` | Страж и `make policy` блокируют изменение |

```bash
git switch lb5
make ci-demo DEMO=good
git push -u origin HEAD
```

Для следующих демонстраций повторите команды с нужным значением `DEMO`.
После проверки закройте дефектные PR. Guard берёт свой код из целевой ветки,
читает список изменённых файлов и записывает результат для SHA PR. Критические
правки требуют метки владельца и одобрения CODEOWNERS.

В отчётах защиты полезно показать успешный запуск, упавший тест или обращение
Gitleaks, пропущенную стадию `publish` и блокировку слияния при удалении теста.
