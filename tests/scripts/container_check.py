"""Проверка исходной конфигурации, собранного образа и запущенного стенда."""

import argparse
import http.client
import json
import re
import socket
import subprocess  # nosec B404 -- команды вызываются с фиксированными аргументами
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ("db", "migrate", "app1", "app2", "nginx")
PERSISTENT = ("db", "app1", "app2", "nginx")
FORBIDDEN_NAMES = re.compile(r"password|secret|token|private_key", re.IGNORECASE)


class CheckFailure(Exception):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailure(message)


def run(*args, timeout=120):
    return subprocess.run(  # nosec B603 -- фиксированная программа и аргументы, shell выключен
        args, cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=True
    ).stdout


def docker(*args, timeout=120):
    return run("docker", *args, timeout=timeout)


def compose(*args, timeout=120):
    return docker("compose", *args, timeout=timeout)


def non_root(value):
    return bool(value) and value.split(":")[0] not in {"0", "root"}


def pinned(image):
    return "@sha256:" in image or bool(re.search(r":[0-9v][^/:]*$", image))


def canonical(package):
    return re.sub(r"[-_.]+", "-", package).lower()


def check_static(config):
    source = (ROOT / "Dockerfile").read_text()
    bases = re.findall(r"^FROM\s+(\S+)", source, flags=re.MULTILINE)
    require(
        bases and all(pinned(base) for base in bases),
        "Нужна точная версия каждого FROM",
    )
    users = re.findall(r"^USER\s+(\S+)", source, flags=re.MULTILINE)
    require(
        users and non_root(users[-1]), "Dockerfile должен запускать приложение без root"
    )
    require(
        re.search(r"^CMD\s+\[", source, re.MULTILINE), "CMD должен быть в exec-форме"
    )
    require(
        re.search(r"^HEALTHCHECK\s+(?!NONE\b)", source, re.MULTILINE),
        "Нет HEALTHCHECK в образе",
    )
    require(
        all(fragment in source for fragment in ("requirements.lock", "--no-deps")),
        "Нужно устанавливать зависимости из полного lock-файла",
    )
    for line in source.splitlines():
        code = line.strip()
        if code.startswith(("ARG ", "ENV ")):
            require(not FORBIDDEN_NAMES.search(code), "Секрет в ARG или ENV")
        if code.startswith(("COPY ", "ADD ")):
            require(".env" not in code, "COPY или ADD включает .env")
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    require("*" in ignored, ".dockerignore должен исключать файлы вне белого списка")
    included = {line[1:].removesuffix("/") for line in ignored if line.startswith("!")}
    require(
        included == {"requirements.lock", "alembic.ini", "alembic", "app", "static"},
        "В контекст сборки добавлены лишние файлы",
    )
    original = (ROOT / "docker-compose.yml").read_text()
    for line in original.splitlines():
        code = re.sub(r"\$\{[^}]*\}", "", line.split("#", 1)[0]).strip()
        key, _, value = code.partition(":")
        require(
            not (FORBIDDEN_NAMES.search(key) and value.strip())
            and not re.search(r"://[^/\s:@]+:[^/\s@]+@", code),
            "В docker-compose.yml обнаружено прямое значение учётных данных",
        )
    if (ROOT / ".git").exists():
        require(
            ".env" not in run("git", "ls-files", "--", ".env").splitlines(),
            ".env добавлен в Git",
        )

    services = config["services"]
    require(
        set(services) == set(SERVICES), "Неожиданный список сервисов Docker Compose"
    )
    backend = config["networks"]["backend"]
    require(
        backend.get("internal")
        and backend.get("driver_opts", {}).get(
            "com.docker.network.bridge.gateway_mode_ipv4"
        )
        == "isolated",
        "Сеть backend должна быть изолирована",
    )
    for name, spec in services.items():
        require(pinned(spec["image"]), f"{name}: точная версия образа обязательна")
        require(non_root(spec.get("user")), f"{name}: пользователь root")
        require(
            not spec.get("privileged") and not spec.get("network_mode"),
            f"{name}: небезопасный режим",
        )
        require("ALL" in spec.get("cap_drop", []), f"{name}: отсутствует cap_drop ALL")
        require(
            any(
                option.replace("=", ":") == "no-new-privileges:true"
                for option in spec.get("security_opt", [])
            ),
            f"{name}: отсутствует no-new-privileges",
        )
        limits = spec.get("deploy", {}).get("resources", {}).get("limits", {})
        require(
            all(
                float(limits.get(limit, 0)) > 0 for limit in ("cpus", "memory", "pids")
            ),
            f"{name}: не заданы лимиты",
        )
        require(
            spec.get("read_only") or name == "db",
            f"{name}: корневая ФС доступна для записи",
        )
        networks = {"backend", "frontend"} if name == "nginx" else {"backend"}
        require(
            set(spec["networks"]) == networks, f"{name}: лишняя или отсутствующая сеть"
        )
        mounts = spec.get("volumes", [])
        require(
            not any("docker.sock" in str(mount) for mount in mounts),
            f"{name}: доступ к Docker socket",
        )
        ports = spec.get("ports", [])
        if name == "nginx":
            require(
                len(ports) == 1 and ports[0]["target"] == 8080,
                "Nginx должен публиковать один порт",
            )
        else:
            require(not ports, f"{name}: запрещённый опубликованный порт")
        if name == "migrate":
            require(
                spec.get("restart") == "no",
                "Миграции должны завершаться как одноразовая задача",
            )
        else:
            probe = spec.get("healthcheck", {})
            require(
                probe.get("test")
                and probe["test"][0] != "NONE"
                and not probe.get("disable"),
                f"{name}: healthcheck отсутствует или отключён",
            )
    require(
        any(
            mount.get("type") == "volume"
            and mount.get("target") == "/var/lib/postgresql/data"
            for mount in services["db"].get("volumes", [])
        ),
        "PostgreSQL требует постоянный именованный том",
    )
    password = services["db"]["environment"]["POSTGRES_PASSWORD"]
    require(
        re.fullmatch(r"[A-Za-z0-9_-]{12,}", password)
        and password not in {"change-me-please", "postgres1234"},
        "Сгенерируйте пароль через make env-password",
    )
    require(
        services["migrate"]["depends_on"]["db"]["condition"] == "service_healthy",
        "Миграции должны ждать готовности БД",
    )
    for app in ("app1", "app2"):
        spec = services[app]
        require(
            spec["environment"].get("INSTANCE_ID") == app,
            "Экземпляры должны иметь разные INSTANCE_ID",
        )
        require(
            spec["depends_on"]["db"]["condition"] == "service_healthy",
            f"{app}: ожидание БД",
        )
        require(
            spec["depends_on"]["migrate"]["condition"]
            == "service_completed_successfully",
            f"{app}: ожидание миграций",
        )
        require(
            services["nginx"]["depends_on"][app]["condition"] == "service_healthy",
            f"nginx: ожидание {app}",
        )
    print("[OK] Dockerfile, .dockerignore и итоговая конфигурация Compose")


def check_image(config, build):
    image = config["services"]["migrate"]["image"]
    rows = (ROOT / "requirements.lock").read_text().splitlines()
    entries = [row for row in rows if row.strip() and not row.startswith("#")]
    require(
        entries and all(re.fullmatch(r"[\w.-]+==[^\s=]+", row) for row in entries),
        "В lock нужны точные версии",
    )
    lock = {canonical(k): v for k, v in (row.split("==") for row in entries)}
    if build:
        compose("build", "migrate", timeout=900)
    image_config = json.loads(docker("image", "inspect", image))[0]["Config"]
    require(non_root(image_config.get("User")), "Образ запускает приложение от root")
    require(
        image_config.get("Healthcheck", {}).get("Test", ["NONE"])[0] != "NONE",
        "В образе выключен healthcheck",
    )
    require(
        not any(
            FORBIDDEN_NAMES.search(item.partition("=")[0])
            for item in image_config.get("Env", [])
        ),
        "Секрет в окружении образа",
    )
    password = config["services"]["db"]["environment"]["POSTGRES_PASSWORD"]
    require(
        password not in docker("history", "--no-trunc", image), "Пароль в слоях образа"
    )
    probe = """
import importlib.metadata
import json
import os
from pathlib import Path
packages = {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()}
print(json.dumps([os.getuid(), sorted(os.listdir("/app")), os.access("/app", os.W_OK), packages]))
"""
    uid, names, writable, installed = json.loads(
        docker(
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python",
            image,
            "-c",
            probe,
        )
    )
    require(
        uid != 0 and not writable,
        "Код в образе доступен для записи или приложение работает от root",
    )
    require(
        names == ["alembic", "alembic.ini", "app", "static"],
        "В /app находятся лишние файлы",
    )
    require(
        {canonical(k): v for k, v in installed.items() if canonical(k) != "pip"}
        == lock,
        "Пакеты образа не совпадают с requirements.lock",
    )
    print("[OK] пользователь образа, содержимое /app и установленные зависимости")


def inspect_services():
    projects = compose("ps", "--all", "--quiet").split()
    if not projects:
        return {}
    return {
        item["Config"]["Labels"]["com.docker.compose.service"]: item
        for item in json.loads(docker("inspect", *projects))
    }


def is_healthy(item):
    return item.get("State", {}).get("Health", {}).get("Status") == "healthy"


def reachable(ip, port):
    if not ip:
        return False
    try:
        with socket.create_connection((ip, port), timeout=1):
            return True
    except OSError:
        return False


def check_runtime(services, wait):
    until = time.monotonic() + wait
    while not all(is_healthy(services.get(name, {})) for name in PERSISTENT):
        require(time.monotonic() < until, "Запущенные сервисы не готовы")
        time.sleep(2)
        services = inspect_services()
    migration = services["migrate"]["State"]
    require(
        migration["Status"] == "exited" and migration["ExitCode"] == 0,
        "Миграции не завершились успешно",
    )
    for name in PERSISTENT:
        item = services[name]
        host = item["HostConfig"]
        require(not host["Privileged"], f"{name}: контейнер запущен в privileged")
        require(
            all(host[key] > 0 for key in ("NanoCpus", "Memory", "PidsLimit")),
            f"{name}: лимиты не применены",
        )
        process_status = (
            'for file in /proc/[0-9]*/status; do cat "$file" 2>/dev/null || true; done'
            " | awk '/^Uid:/ { print $2 }'"
        )
        processes = docker("exec", item["Id"], "sh", "-c", process_status).splitlines()
        require(
            processes
            and all(row.strip().isdigit() and int(row) > 0 for row in processes),
            f"{name}: процессы root",
        )
        if name != "nginx":
            settings = item["NetworkSettings"]
            require(
                not any((settings["Ports"] or {}).values()), f"{name}: опубликован порт"
            )
            for network in settings["Networks"].values():
                port = 5432 if name == "db" else 8000
                require(
                    not reachable(network["IPAddress"], port),
                    f"{name}: прямой доступ с хоста",
                )
    endpoint = compose("port", "nginx", "8080").strip()
    port = int(endpoint.rsplit(":", 1)[1])
    instances = set()
    for _ in range(10):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", "/health/ready")
            response = connection.getresponse()
            require(response.status == 200, "Nginx или приложение не готовы")
            instances.add(response.getheader("X-Instance-Id"))
            response.read()
        finally:
            connection.close()
    require(instances == {"app1", "app2"}, "Не подтверждена балансировка")
    print("[OK] nginx, два экземпляра приложения, БД, миграции и ограничения")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--skip-runtime", action="store_true")
    parser.add_argument("--static-only", action="store_true")
    parser.add_argument("--runtime-only", action="store_true")
    parser.add_argument("--wait", type=int, default=0)
    args = parser.parse_args()
    try:
        if not args.runtime_only:
            config = json.loads(compose("config", "--format", "json"))
            check_static(config)
            if not args.static_only:
                check_image(config, not args.no_build)
        if not args.static_only and not args.skip_runtime:
            services = inspect_services()
            if services or args.runtime_only:
                check_runtime(services, args.wait)
    except (
        CheckFailure,
        KeyError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as error:
        print(f"container-check: [FAIL] {error}")
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr.strip())
        return 1
    print("container-check: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
