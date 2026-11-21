"""Проверка изменений критических файлов в PR или в локальной ветке."""

import argparse
import shutil
import subprocess  # nosec B404 -- Git вызывается с фиксированными аргументами

CRITICAL_FILES = {
    "Makefile",
    "pyproject.toml",
    ".gitleaks.toml",
    ".gitignore",
    ".dockerignore",
    ".env.example",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.dev.yml",
    "requirements.txt",
    "requirements-runtime.txt",
    "requirements.lock",
}
CRITICAL_DIRECTORIES = (".github/", "ci/", "scripts/", "tests/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--approved", action="store_true")
    options = parser.parse_args()
    git = shutil.which("git")
    if not git:
        raise SystemExit("Для проверки нужен Git")
    paths = (
        subprocess.check_output(  # nosec B603 -- git diff без shell, диапазон передаётся одним аргументом
            [
                git,
                "diff",
                "--no-ext-diff",
                "--no-renames",
                "--name-only",
                "-z",
                f"{options.base}...{options.head}",
                "--",
            ],
        )
        .decode("utf-8", errors="replace")
        .split("\0")
    )
    changes = sorted(
        path
        for path in paths
        if path in CRITICAL_FILES or path.startswith(CRITICAL_DIRECTORIES)
    )
    if not changes:
        print("[OK] критические файлы не менялись")
        return 0
    print("Изменения критических файлов:")
    for path in changes:
        print(f"- {path!r}")
    if options.approved:
        print(
            "[OK] поддерживающий назначил метку ci-policy-approved. Требуется ревью владельца."
        )
        return 0
    print("[FAIL] Для этих изменений нужны метка ci-policy-approved и ревью владельца.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
