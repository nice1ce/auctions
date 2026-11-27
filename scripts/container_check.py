"""make container-check — автоматическая проверка контейнерного окружения (Lab 4).

Окружение не принимается (код выхода 1), если нарушено хотя бы одно правило:

  1. образы с тегом latest или без точной версии;
  2. запуск процессов от root (в Dockerfile, в Compose и фактически в контейнерах);
  3. секреты в образе или в docker-compose.yml (ENV/ARG, история слоёв, .env в образе);
  4. отключённый или отсутствующий healthcheck;
  5. опубликованные порты, кроме порта nginx (порт БД и приложения — запрещены);
  а также отсутствие лимитов ресурсов, внутренней сети, volume для БД,
  непривилегированного режима и т. п. (полный список — docs/CONTAINERS.md).

Этапы:
  static  — Dockerfile, .dockerignore, docker-compose.yml (без запуска контейнеров);
  image   — сборка образа и проверка его содержимого;
  runtime — проверка запущенного окружения (если оно запущено или задан --runtime-only).

Использование:
  python3 scripts/container_check.py                    # static + image (+ runtime, если стенд запущен)
  python3 scripts/container_check.py --no-build         # не пересобирать образ
  python3 scripts/container_check.py --skip-runtime     # перед изменением окружения
  python3 scripts/container_check.py --runtime-only --wait 120
"""

import argparse
import http.client
import json
import re
import socket
import subprocess  # nosec B404 # -- вызываются только docker/git с фиксированными аргументами
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
COMPOSE_FILE = ROOT / "docker-compose.yml"
LOCK_FILE = ROOT / "requirements.lock"

# ---- Политика окружения (п. 13). Менять — только отдельным PR с обоснованием. ----

# Единственный сервис, которому разрешено публиковать порт, и разрешённые порты.
PUBLIC_PORTS = {"nginx": {8080}}
# Сервисы, которым разрешена файловая система с записью (с обоснованием).
WRITABLE_ROOTFS = {"db": "PostgreSQL пишет в /var/run/postgresql и /tmp"}
# Метка одноразовых сервисов (миграции): вместо healthcheck проверяется exit 0.
ONESHOT_LABEL = "ru.auctions.oneshot"
APP_IMAGE_PREFIX = "auctions-app:"
MIN_APP_INSTANCES = 2
GRACEFUL_SHUTDOWN_SECONDS = 20  # --timeout-graceful-shutdown в Dockerfile
BALANCE_WAIT_SECONDS = 30  # > fail_timeout (15 с) в nginx/default.conf
ROOT_USERS = {"", "root", "0"}
WEAK_PASSWORDS = {
    "auction",
    "postgres",
    "password",
    "changeme",
    "change-me",
    "change-me-please",
    "secret",
    "admin",
}
MIN_PASSWORD_LENGTH = 12
SECRET_NAME = re.compile(r"(PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|PRIVATE_KEY)", re.I)
URL_WITH_PASSWORD = re.compile(r"://[^:/@\s]+:[^@\s]+@")
ALLOWED_IN_APP_DIR = {"alembic.ini", "alembic", "app", "static"}
# Режим сети без адреса хоста (Docker >= 28): к контейнерам нельзя обратиться
# с хоста по IP, только через опубликованный порт nginx.
GATEWAY_MODE_OPTION = "com.docker.network.bridge.gateway_mode_ipv4"


class Report:
    def __init__(self) -> None:
        self.failures = 0
        self.warnings = 0

    def section(self, title: str) -> None:
        print(f"\n== {title}")

    def ok(self, message: str) -> None:
        print(f"  [OK]   {message}")

    def warn(self, message: str) -> None:
        self.warnings += 1
        print(f"  [WARN] {message}")

    def fail(self, message: str) -> None:
        self.failures += 1
        print(f"  [FAIL] {message}")

    def check(self, condition: bool, ok_message: str, fail_message: str) -> bool:
        if condition:
            self.ok(ok_message)
        else:
            self.fail(fail_message)
        return condition


def run(args: list[str], *, check: bool = False, timeout: int = 900):
    """Запускает docker/git без shell; вывод возвращается строкой."""
    return subprocess.run(  # nosec B603 # -- argv формируется в коде, без shell
        args,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def compose(*args: str, check: bool = False, timeout: int = 900):
    return run(["docker", "compose", *args], check=check, timeout=timeout)


# ---- Образы и пользователи ----------------------------------------------------


def split_image(ref: str) -> tuple[str, str | None, str | None]:
    """'repo/name:tag@sha256:...' -> ('repo/name', 'tag', 'sha256:...')."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    name, tag = ref, None
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = ref.rsplit(":", 1)
    return name, tag, digest


def image_problem(ref: str) -> str | None:
    """Причина, по которой ссылка на образ не фиксирует версию (или None)."""
    _, tag, digest = split_image(ref)
    if tag is None and digest is None:
        return "тег не указан (неявно используется latest)"
    if tag is not None and tag.lower() == "latest":
        return "используется тег latest"
    if tag is not None and not re.search(r"\d", tag):
        return f"тег «{tag}» не содержит номера версии"
    return None


def is_root_user(user: str | None) -> bool:
    if user is None:
        return True
    name = str(user).strip().split(":", 1)[0]
    return name in ROOT_USERS


def parse_duration(value) -> float:
    """'1m30s' / '30s' / '500ms' / число наносекунд -> секунды."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return value / 1e9
    total = 0.0
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|us|ns|h|m|s)", str(value)):
        factor = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "ns": 1e-9}
        total += float(amount) * factor[unit]
    return total


def normalize_package(line: str) -> str | None:
    line = line.split("#", 1)[0].strip()
    if not line or line.startswith("-"):
        return None
    name, _, version = line.partition("==")
    name = re.sub(r"[-_.]+", "-", name.split("[", 1)[0]).lower().strip()
    return f"{name}=={version.strip()}"


# ---- 1. Статические проверки ---------------------------------------------------


def dockerfile_instructions(text: str) -> list[tuple[str, str]]:
    """Список (ИНСТРУКЦИЯ, аргументы) с учётом переносов строк и комментариев."""
    instructions, buffer = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not buffer and (not line or line.startswith("#")):
            continue
        if buffer and line.startswith("#"):
            continue
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        buffer += line
        keyword, _, rest = buffer.partition(" ")
        instructions.append((keyword.upper(), rest.strip()))
        buffer = ""
    return instructions


def check_dockerfile(report: Report) -> None:
    report.section("Dockerfile")
    if not report.check(DOCKERFILE.exists(), "Dockerfile найден", "нет Dockerfile"):
        return
    instructions = dockerfile_instructions(DOCKERFILE.read_text(encoding="utf-8"))
    stages: set[str] = set()
    seen: set[str] = set()
    users: list[str] = []
    healthchecks: list[str] = []
    for keyword, args in instructions:
        if keyword == "FROM":
            parts = args.split()
            ref = parts[0]
            if len(parts) >= 3 and parts[1].upper() == "AS":
                stages.add(parts[2].lower())
            if ref.lower() in stages or ref == "scratch" or ref in seen:
                continue
            seen.add(ref)
            problem = image_problem(ref)
            report.check(
                problem is None,
                f"FROM {ref}: версия зафиксирована",
                f"FROM {ref}: {problem}",
            )
            if problem is None and "@sha256:" not in ref:
                report.warn(
                    f"FROM {ref}: digest не указан — для полной воспроизводимости "
                    "добавьте @sha256:... (make pin-digest)"
                )
        elif keyword == "USER":
            users.append(args)
        elif keyword == "HEALTHCHECK":
            healthchecks.append(args)
        elif keyword in ("ENV", "ARG"):
            for name, value in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=(\S*)", args):
                if SECRET_NAME.search(name) and value:
                    report.fail(f"{keyword} {name}: секрет зашит в образ")
                if URL_WITH_PASSWORD.search(value):
                    report.fail(f"{keyword} {name}: строка подключения с паролем")
            if keyword == "ARG" and "=" not in args and SECRET_NAME.search(args):
                report.fail(f"ARG {args}: секреты нельзя передавать через build-arg")
        elif keyword in ("COPY", "ADD"):
            if re.search(r"(^|\s)\.env\b", args):
                report.fail(f"{keyword} {args}: копирование .env в образ")
            if keyword == "ADD" and re.search(r"https?://", args):
                report.warn(f"ADD {args}: загрузка по URL невоспроизводима")

    report.check(
        bool(users) and not is_root_user(users[-1]),
        f"процесс запускается от непривилегированного пользователя (USER {users[-1] if users else '-'})",
        "последняя инструкция USER отсутствует или указывает root",
    )
    report.check(
        bool(healthchecks) and healthchecks[-1].upper() != "NONE",
        "HEALTHCHECK задан",
        "HEALTHCHECK отсутствует или отключён (NONE)",
    )
    cmds = [a for k, a in instructions if k in ("CMD", "ENTRYPOINT")]
    report.check(
        bool(cmds) and all(c.startswith("[") for c in cmds),
        "CMD в exec-форме: сигнал остановки получает сам процесс приложения",
        "CMD/ENTRYPOINT в shell-форме: SIGTERM получит /bin/sh, а не приложение",
    )
    pip_lines = " ".join(
        a for k, a in instructions if k == "RUN" and "pip install" in a
    )
    report.check(
        "requirements.lock" in pip_lines and "--no-deps" in pip_lines,
        "зависимости ставятся из полного lock-файла (--no-deps)",
        "зависимости должны ставиться из requirements.lock с --no-deps",
    )
    report.check(
        LOCK_FILE.exists(), "requirements.lock найден", "нет requirements.lock"
    )
    if LOCK_FILE.exists():
        unpinned = [
            line.strip()
            for line in LOCK_FILE.read_text(encoding="utf-8").splitlines()
            if normalize_package(line) and "==" not in line
        ]
        report.check(
            not unpinned,
            "все пакеты в requirements.lock с точными версиями",
            f"пакеты без точной версии в requirements.lock: {unpinned}",
        )


def check_dockerignore(report: Report) -> None:
    report.section(".dockerignore")
    if not report.check(
        DOCKERIGNORE.exists(), ".dockerignore найден", "нет .dockerignore"
    ):
        return
    patterns = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    whitelist = bool(patterns) and patterns[0] == "*"
    if whitelist:
        report.ok("белый список: в контекст сборки попадает только разрешённое")
    else:
        for required in (".env", ".git", "backups"):
            report.check(
                any(p.strip("/") in (required, f"**/{required}") for p in patterns),
                f"{required} исключён из контекста сборки",
                f"{required} не исключён из контекста сборки",
            )
    reincluded = [p for p in patterns if p.startswith("!") and ".env" in p]
    report.check(
        not reincluded,
        ".env не возвращается в контекст исключениями «!»",
        f".env возвращается в контекст сборки: {reincluded}",
    )


def check_compose_source(report: Report) -> None:
    report.section("docker-compose.yml: секреты в исходном файле")
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    # Подстановки ${VAR...} — это ссылки на окружение, а не значения: убираем их.
    stripped = re.sub(r"\$\{[^}]*\}", "", text)
    problems = []
    for lineno, line in enumerate(stripped.splitlines(), 1):
        code = line.split("#", 1)[0]
        match = re.search(
            r"([A-Za-z0-9_]+)['\"]?\s*[:=]\s*['\"]?([^\s'\"]+)", code.strip(" -")
        )
        if match and SECRET_NAME.search(match.group(1)) and match.group(2):
            problems.append(f"строка {lineno}: значение {match.group(1)} в файле")
        if URL_WITH_PASSWORD.search(code):
            problems.append(f"строка {lineno}: строка подключения с паролем")
    report.check(
        not problems,
        "пароли и токены в файле не хранятся (только ссылки ${...} на .env)",
        "; ".join(problems),
    )
    tracked = run(["git", "ls-files", "--error-unmatch", ".env"])
    report.check(
        tracked.returncode != 0,
        ".env не добавлен в git",
        ".env находится в репозитории — удалите: git rm --cached .env",
    )


def load_compose_config(report: Report) -> dict | None:
    result = compose("config", "--format", "json", timeout=60)
    if result.returncode != 0:
        report.fail(
            "docker compose config завершился с ошибкой (заполните .env по "
            f".env.example): {result.stderr.strip()}"
        )
        return None
    return json.loads(result.stdout)


def service_networks(service: dict) -> list[str]:
    networks = service.get("networks") or {}
    return list(networks) if isinstance(networks, dict) else list(networks)


def check_compose(report: Report, config: dict) -> None:
    services: dict = config.get("services", {})
    networks: dict = config.get("networks", {})
    internal_networks = {n for n, v in networks.items() if (v or {}).get("internal")}

    report.section("docker-compose.yml: состав окружения")
    app_services = sorted(
        name
        for name, s in services.items()
        if str(s.get("image", "")).startswith(APP_IMAGE_PREFIX)
        and s.get("labels", {}).get(ONESHOT_LABEL) != "true"
    )
    report.check("db" in services, "сервис db (PostgreSQL)", "нет сервиса db")
    report.check(
        "nginx" in services, "сервис nginx (единая точка входа)", "нет сервиса nginx"
    )
    report.check(
        len(app_services) >= MIN_APP_INSTANCES,
        f"экземпляров приложения: {len(app_services)} ({', '.join(app_services)})",
        f"нужно не менее {MIN_APP_INSTANCES} экземпляров приложения, найдено: {app_services}",
    )
    ids = [services[n].get("environment", {}).get("INSTANCE_ID") for n in app_services]
    report.check(
        all(ids) and len(set(ids)) == len(ids),
        f"у экземпляров разные INSTANCE_ID: {ids}",
        f"INSTANCE_ID должен быть задан и уникален для каждого экземпляра: {ids}",
    )
    report.check(
        bool(internal_networks),
        f"внутренняя сеть без выхода наружу: {sorted(internal_networks)}",
        "нет внутренней сети (internal: true) для приложения и БД",
    )
    not_isolated = sorted(
        n
        for n in internal_networks
        if (networks[n].get("driver_opts") or {}).get(GATEWAY_MODE_OPTION) != "isolated"
    )
    report.check(
        not not_isolated,
        "внутренняя сеть изолирована от хоста (gateway_mode_ipv4: isolated)",
        f"сети {not_isolated}: к контейнерам можно обратиться с хоста напрямую — "
        f"задайте driver_opts {GATEWAY_MODE_OPTION}: isolated",
    )

    db = services.get("db", {})
    db_volumes = [
        v
        for v in db.get("volumes", [])
        if v.get("target") == "/var/lib/postgresql/data" and v.get("type") == "volume"
    ]
    report.check(
        bool(db_volumes),
        f"данные БД в именованном volume «{db_volumes[0]['source'] if db_volumes else ''}»",
        "данные PostgreSQL должны храниться в именованном volume",
    )

    for name, service in sorted(services.items()):
        report.section(f"сервис {name}")
        oneshot = service.get("labels", {}).get(ONESHOT_LABEL) == "true"

        image = str(service.get("image", ""))
        problem = image_problem(image) if image else "образ не указан"
        report.check(
            problem is None, f"образ {image}", f"образ {image or '-'}: {problem}"
        )

        report.check(
            not is_root_user(service.get("user")),
            f"пользователь {service.get('user')}",
            f"user не задан или root ({service.get('user')!r}) — запуск от root запрещён",
        )

        if oneshot:
            report.check(
                service.get("restart", "no") == "no",
                "одноразовый сервис: restart: no, проверяется код выхода",
                "одноразовый сервис должен иметь restart: no",
            )
        else:
            health = service.get("healthcheck") or {}
            test = health.get("test") or []
            disabled = health.get("disable") or (test and test[0] == "NONE")
            report.check(
                bool(test) and not disabled,
                f"healthcheck: {' '.join(test[1:])[:70]}",
                "healthcheck отсутствует или отключён",
            )

        ports = service.get("ports") or []
        allowed = PUBLIC_PORTS.get(name, set())
        extra = [p for p in ports if int(p.get("target", 0)) not in allowed]
        if allowed:
            report.check(
                not extra,
                f"опубликованы только разрешённые порты: {sorted(allowed)}",
                f"лишние опубликованные порты: {extra}",
            )
        else:
            report.check(
                not ports,
                "порты не публикуются",
                f"публикация портов запрещена для {name}: {ports}",
            )
            public_nets = [
                n for n in service_networks(service) if n not in internal_networks
            ]
            report.check(
                not public_nets,
                "подключён только к внутренним сетям",
                f"подключён к внешним сетям {public_nets} — доступ должен идти через nginx",
            )
        if service.get("network_mode") == "host":
            report.fail("network_mode: host запрещён")

        limits = (service.get("deploy") or {}).get("resources", {}).get("limits", {})
        report.check(
            all(limits.get(k) for k in ("cpus", "memory", "pids")),
            f"лимиты: cpus={limits.get('cpus')}, memory={int(limits.get('memory', 0)) // 2**20}M, pids={limits.get('pids')}",
            f"не заданы лимиты cpus/memory/pids: {limits}",
        )

        report.check(
            not service.get("privileged"),
            "не privileged",
            "privileged: true запрещён",
        )
        report.check(
            "ALL" in (service.get("cap_drop") or []),
            "cap_drop: ALL",
            "нужно сбросить все capabilities (cap_drop: [ALL])",
        )
        report.check(
            "no-new-privileges:true" in (service.get("security_opt") or []),
            "no-new-privileges",
            "нужно security_opt: no-new-privileges:true",
        )
        if name in WRITABLE_ROOTFS:
            report.ok(f"запись в корневую ФС разрешена: {WRITABLE_ROOTFS[name]}")
        else:
            report.check(
                bool(service.get("read_only")),
                "корневая ФС только для чтения",
                "нужно read_only: true",
            )
        sockets = [
            v
            for v in service.get("volumes", [])
            if "docker.sock" in str(v.get("source"))
        ]
        if sockets:
            report.fail("монтирование docker.sock запрещено")

        if name in app_services:
            grace = parse_duration(service.get("stop_grace_period"))
            report.check(
                grace > GRACEFUL_SHUTDOWN_SECONDS,
                f"stop_grace_period {grace:.0f}s > graceful shutdown {GRACEFUL_SHUTDOWN_SECONDS}s",
                f"stop_grace_period ({grace:.0f}s) должен превышать {GRACEFUL_SHUTDOWN_SECONDS}s",
            )
            deps = service.get("depends_on") or {}
            report.check(
                deps.get("db", {}).get("condition") == "service_healthy"
                and any(
                    d.get("condition") == "service_completed_successfully"
                    for d in deps.values()
                ),
                "порядок запуска: после healthy БД и успешных миграций",
                "приложение должно ждать healthy БД и успешного завершения миграций",
            )
        if name == "nginx":
            deps = service.get("depends_on") or {}
            report.check(
                all(
                    deps.get(a, {}).get("condition") == "service_healthy"
                    for a in app_services
                ),
                "nginx запускается после healthy экземпляров приложения",
                "nginx должен зависеть от healthy экземпляров приложения",
            )

    report.section("секреты окружения")
    password = (db.get("environment") or {}).get("POSTGRES_PASSWORD", "")
    report.check(
        len(password) >= MIN_PASSWORD_LENGTH and password.lower() not in WEAK_PASSWORDS,
        "POSTGRES_PASSWORD не из списка стандартных и не короче "
        f"{MIN_PASSWORD_LENGTH} символов",
        "POSTGRES_PASSWORD слабый или стандартный — сгенерируйте: make env-password",
    )
    report.check(
        bool(re.fullmatch(r"[A-Za-z0-9_\-]*", password)),
        "пароль безопасен для подстановки в DATABASE_URL",
        "пароль содержит символы, требующие URL-кодирования (используйте [A-Za-z0-9_-])",
    )


# ---- 2. Образ ----------------------------------------------------------------------


def check_image(report: Report, config: dict, build: bool) -> None:
    services = config.get("services", {})
    builder = next((n for n, s in services.items() if s.get("build")), None)
    if builder is None:
        report.fail("ни у одного сервиса нет секции build")
        return
    image = services[builder]["image"]
    password = (services.get("db", {}).get("environment") or {}).get(
        "POSTGRES_PASSWORD", ""
    )

    report.section(f"образ {image}")
    if build:
        print(f"  ... docker compose build {builder}")
        result = compose("build", builder)
        if not report.check(
            result.returncode == 0,
            "образ собран",
            f"сборка образа завершилась ошибкой:\n{result.stderr[-3000:]}",
        ):
            return

    inspect = run(["docker", "image", "inspect", image])
    if not report.check(
        inspect.returncode == 0,
        "образ найден локально",
        "образ не найден — запустите без --no-build",
    ):
        return
    cfg = json.loads(inspect.stdout)[0]["Config"]

    report.check(
        not is_root_user(cfg.get("User")),
        f"USER образа: {cfg.get('User')}",
        f"образ запускается от root (User={cfg.get('User')!r})",
    )
    health = (cfg.get("Healthcheck") or {}).get("Test") or []
    report.check(
        bool(health) and health[0] != "NONE",
        "HEALTHCHECK в образе",
        "в образе нет HEALTHCHECK",
    )
    env_secrets = [
        e.split("=", 1)[0]
        for e in cfg.get("Env") or []
        if SECRET_NAME.search(e.split("=", 1)[0]) or URL_WITH_PASSWORD.search(e)
    ]
    report.check(
        not env_secrets,
        "в ENV образа нет секретов",
        f"секреты в ENV образа: {env_secrets}",
    )

    history = run(
        ["docker", "history", "--no-trunc", "--format", "{{.CreatedBy}}", image]
    )
    leaked = bool(password) and password in history.stdout
    report.check(
        not leaked and not URL_WITH_PASSWORD.search(history.stdout),
        "пароль БД не встречается в истории слоёв образа",
        "пароль БД или строка подключения найдены в истории слоёв образа",
    )

    def in_image(*cmd: str):
        return run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--entrypoint",
                cmd[0],
                image,
            ]
            + list(cmd[1:]),
            timeout=120,
        )

    uid = in_image("id", "-u").stdout.strip()
    report.check(
        uid not in ("", "0"),
        f"процесс в контейнере запускается с uid={uid}",
        f"процесс в контейнере запускается от root (uid={uid!r})",
    )
    listing = in_image("ls", "-A", "/app").stdout.split()
    unexpected = sorted(set(listing) - ALLOWED_IN_APP_DIR)
    report.check(
        bool(listing) and not unexpected,
        f"в /app только код приложения: {sorted(listing)}",
        f"лишние файлы в /app: {unexpected}",
    )
    # .env, .git и ключи — по всей ФС образа; дампы БД — там, куда их могли
    # скопировать вместе с кодом (системные *.sql пакетов ОС не в счёт).
    secret_names = ("-name", ".env", "-o", "-name", ".env.*", "-o", "-name", ".git")
    key_names = ("-o", "-name", "id_rsa*", "-o", "-name", "id_ed25519*")
    found = in_image(
        "find", "/", "-xdev", "(", *secret_names, *key_names, ")"
    ).stdout.split()
    found += in_image(
        "sh",
        "-c",
        "find /app /opt /srv /home /root /tmp -name '*.sql' 2>/dev/null; true",
    ).stdout.split()
    report.check(
        not found,
        "в образе нет .env, дампов БД, .git и ключей",
        f"в образе найдены файлы с секретами/данными: {found}",
    )
    writable = in_image(
        "sh", "-c", "touch /app/app/.w 2>/dev/null && echo yes || echo no"
    )
    report.check(
        writable.stdout.strip() == "no",
        "код приложения недоступен процессу на запись",
        "процесс может изменять код приложения в /app",
    )

    freeze = in_image("pip", "freeze")
    installed = {normalize_package(line) for line in freeze.stdout.splitlines()} - {
        None
    }
    locked = {
        normalize_package(line)
        for line in LOCK_FILE.read_text(encoding="utf-8").splitlines()
    } - {None}
    report.check(
        freeze.returncode == 0 and installed == locked,
        f"установленные пакеты совпадают с requirements.lock ({len(locked)} шт.)",
        "пакеты в образе расходятся с requirements.lock "
        f"(лишние: {sorted(installed - locked)}, нет: {sorted(locked - installed)}); "
        "обновите lock: make lock",
    )


# ---- 3. Запущенное окружение ---------------------------------------------------


def compose_containers() -> list[dict]:
    result = compose("ps", "--all", "--format", "json", timeout=60)
    text = result.stdout.strip()
    if result.returncode != 0 or not text:
        return []
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def wait_for_health(services: dict, timeout: int) -> list[dict]:
    deadline = time.monotonic() + timeout
    while True:
        containers = compose_containers()
        pending = [
            c
            for c in containers
            if services.get(c["Service"], {}).get("labels", {}).get(ONESHOT_LABEL)
            != "true"
            and (c.get("State") != "running" or c.get("Health") not in ("healthy", ""))
        ]
        if not pending or time.monotonic() > deadline:
            return containers
        time.sleep(3)


def http_get(port: int, path: str) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}
    finally:
        connection.close()


def reachable_from_host(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=1):
            return True
    except OSError:
        return False


def check_runtime(report: Report, config: dict, wait: int) -> None:
    services = config.get("services", {})
    report.section("запущенное окружение")
    containers = wait_for_health(services, wait)
    if not report.check(
        bool(containers),
        "окружение запущено",
        "окружение не запущено (make container-up)",
    ):
        return
    by_service = {c["Service"]: c for c in containers}
    for name in sorted(services):
        container = by_service.get(name)
        if container is None:
            report.fail(f"{name}: контейнер не создан")
            continue
        oneshot = services[name].get("labels", {}).get(ONESHOT_LABEL) == "true"
        if oneshot:
            report.check(
                container.get("State") == "exited" and container.get("ExitCode") == 0,
                f"{name}: выполнен успешно (exit 0)",
                f"{name}: состояние {container.get('State')}, exit {container.get('ExitCode')}",
            )
            continue
        report.check(
            container.get("State") == "running"
            and container.get("Health") == "healthy",
            f"{name}: running, healthy",
            f"{name}: состояние {container.get('State')}, health {container.get('Health')!r}",
        )

        inspect = run(["docker", "inspect", container["ID"]])
        if inspect.returncode != 0:
            report.fail(f"{name}: docker inspect завершился ошибкой")
            continue
        info = json.loads(inspect.stdout)[0]
        host = info["HostConfig"]
        report.check(
            not is_root_user(info["Config"].get("User")),
            f"{name}: Config.User={info['Config'].get('User')}",
            f"{name}: контейнер запущен от root",
        )
        top = run(["docker", "top", container["ID"], "-eo", "uid,pid,comm"])
        uids = {
            line.split()[0]
            for line in top.stdout.splitlines()[1:]
            if line.strip() and line.split()[0].isdigit()
        }
        report.check(
            bool(uids) and "0" not in uids,
            f"{name}: процессы работают с uid {sorted(uids)}",
            f"{name}: обнаружены процессы root (uid {sorted(uids)})",
        )
        report.check(
            host.get("Memory", 0) > 0
            and host.get("NanoCpus", 0) > 0
            and (host.get("PidsLimit") or 0) > 0,
            f"{name}: лимиты применены (memory={host.get('Memory', 0) // 2**20}M, "
            f"cpus={host.get('NanoCpus', 0) / 1e9}, pids={host.get('PidsLimit')})",
            f"{name}: лимиты ресурсов не применены",
        )
        report.check(
            not host.get("Privileged"),
            f"{name}: не privileged",
            f"{name}: privileged",
        )
        if name not in PUBLIC_PORTS:
            ports = [
                int(p.split("/")[0])
                for p in (info["Config"].get("ExposedPorts") or {})
                if p.endswith("/tcp")
            ]
            addresses = [
                net["IPAddress"]
                for net in (info["NetworkSettings"].get("Networks") or {}).values()
                if net.get("IPAddress")
            ]
            open_from_host = [
                f"{ip}:{port}"
                for ip in addresses
                for port in ports
                if reachable_from_host(ip, port)
            ]
            report.check(
                not open_from_host,
                f"{name}: с хоста напрямую недоступен (только через nginx)",
                f"{name}: доступен с хоста напрямую по {open_from_host} — нужен "
                "Docker >= 28 и gateway_mode_ipv4: isolated; после изменения сети: "
                "make container-down && make container-up",
            )
        bound = {
            port.split("/")[0]
            for port, bindings in (info["NetworkSettings"].get("Ports") or {}).items()
            if bindings
        }
        allowed = {str(p) for p in PUBLIC_PORTS.get(name, set())}
        report.check(
            bound <= allowed,
            f"{name}: опубликованные порты {sorted(bound) or 'нет'}",
            f"{name}: опубликованы запрещённые порты {sorted(bound - allowed)}",
        )

    published = compose("port", "nginx", "8080", timeout=30).stdout.strip()
    if not report.check(
        bool(published), f"nginx доступен на {published}", "порт nginx не опубликован"
    ):
        return
    port = int(published.rsplit(":", 1)[1])
    # nginx исключает узел после ошибки на fail_timeout (15 с): сразу после
    # перезапуска экземпляра ждём до BALANCE_WAIT_SECONDS, пока ответят все.
    instances, statuses = set(), []
    deadline = time.monotonic() + BALANCE_WAIT_SECONDS
    while len(statuses) < 10 or (
        len(instances) < MIN_APP_INSTANCES and time.monotonic() < deadline
    ):
        try:
            status, headers = http_get(port, "/health")
        except OSError as error:
            status, headers = 0, {"error": str(error)}
        statuses.append(status)
        if headers.get("x-instance-id"):
            instances.add(headers["x-instance-id"])
        if len(statuses) >= 10:
            time.sleep(1)
    failed = [s for s in statuses if s != 200]
    report.check(
        not failed,
        f"{len(statuses)}/{len(statuses)} запросов через nginx успешны",
        f"ответы через nginx: {statuses}",
    )
    report.check(
        len(instances) >= MIN_APP_INSTANCES,
        f"запросы распределяются между экземплярами: {sorted(instances)}",
        f"ответил(и) только {sorted(instances)} за {BALANCE_WAIT_SECONDS} с — балансировка не работает",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--no-build", action="store_true", help="не собирать образ")
    parser.add_argument("--static-only", action="store_true")
    parser.add_argument("--runtime-only", action="store_true")
    parser.add_argument(
        "--skip-runtime",
        action="store_true",
        help="не проверять запущенное окружение (перед его изменением)",
    )
    parser.add_argument("--wait", type=int, default=0, help="ждать healthy, секунд")
    options = parser.parse_args()

    report = Report()
    config = load_compose_config(report)
    if config is not None:
        if not options.runtime_only:
            check_dockerfile(report)
            check_dockerignore(report)
            check_compose_source(report)
            check_compose(report, config)
            if not options.static_only and report.failures == 0:
                check_image(report, config, build=not options.no_build)
        running = bool(compose_containers())
        skip = options.static_only or options.skip_runtime
        if options.runtime_only or (running and not skip):
            check_runtime(report, config, options.wait)

    print()
    if report.failures:
        print(
            f"container-check: НЕ ПРИНЯТО — нарушений: {report.failures}, "
            f"предупреждений: {report.warnings}"
        )
        return 1
    print(f"container-check: OK (предупреждений: {report.warnings})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
