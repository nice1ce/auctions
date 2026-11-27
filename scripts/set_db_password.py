import argparse
import os
import re
import secrets
from pathlib import Path
from tempfile import NamedTemporaryFile

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
DATABASE_URL = re.compile(r"^((?:TEST_)?DATABASE_URL=[^:]+://[^:]+:)[^@]*(@.*)$")


def main() -> None:
    parser = argparse.ArgumentParser(description="Обновить пароль PostgreSQL в .env")
    parser.add_argument(
        "--from-env", metavar="ИМЯ", help="взять пароль из переменной окружения"
    )
    parser.add_argument("--app-version", metavar="ТЕГ", help="тег образа приложения")
    args = parser.parse_args()
    if not ENV_FILE.is_file():
        raise SystemExit("Создайте .env командой cp .env.example .env")
    password = (
        os.environ.get(args.from_env, "")
        if args.from_env
        else secrets.token_urlsafe(24)
    )
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,}", password):
        raise SystemExit(
            "Пароль должен содержать от 12 символов A–Z, a–z, 0–9, _ или -"
        )
    if args.app_version and not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", args.app_version
    ):
        raise SystemExit("Недопустимый тег APP_VERSION")
    text = ENV_FILE.read_text(encoding="utf-8")
    updated = []
    for line in text.splitlines():
        if line.startswith("POSTGRES_PASSWORD="):
            updated.append(f"POSTGRES_PASSWORD={password}")
        elif args.app_version and line.startswith("APP_VERSION="):
            updated.append(f"APP_VERSION={args.app_version}")
        else:
            updated.append(DATABASE_URL.sub(lambda m: m[1] + password + m[2], line))
    if not any(line.startswith("POSTGRES_PASSWORD=") for line in updated):
        updated.append(f"POSTGRES_PASSWORD={password}")
    if args.app_version and not any(
        line.startswith("APP_VERSION=") for line in updated
    ):
        updated.append(f"APP_VERSION={args.app_version}")
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=ENV_FILE.parent, delete=False
    ) as temporary:
        target = Path(temporary.name)
        try:
            temporary.write("\n".join(updated) + "\n")
            temporary.close()
            target.replace(ENV_FILE)
        finally:
            target.unlink(missing_ok=True)
    print("Пароль PostgreSQL обновлён в .env.")


if __name__ == "__main__":
    main()
