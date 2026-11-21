import os
import re
import secrets
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
DATABASE_URL = re.compile(r"^((?:TEST_)?DATABASE_URL=[^:]+://[^:]+:)[^@]*(@.*)$")


def main() -> None:
    if not ENV_FILE.is_file():
        raise SystemExit("Создайте .env командой cp .env.example .env")
    password = secrets.token_urlsafe(24)
    text = ENV_FILE.read_text(encoding="utf-8")
    updated = []
    for line in text.splitlines():
        if line.startswith("POSTGRES_PASSWORD="):
            updated.append(f"POSTGRES_PASSWORD={password}")
        else:
            updated.append(DATABASE_URL.sub(lambda m: m[1] + password + m[2], line))
    if not any(line.startswith("POSTGRES_PASSWORD=") for line in updated):
        updated.append(f"POSTGRES_PASSWORD={password}")
    os.chmod(ENV_FILE, 0o600)
    ENV_FILE.write_text("\n".join(updated) + "\n", encoding="utf-8")
    print("Пароль PostgreSQL обновлён в .env.")


if __name__ == "__main__":
    main()
