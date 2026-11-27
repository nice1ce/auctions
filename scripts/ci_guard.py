"""Страж критических файлов приёмки (Lab 5, п. 13–15).

Сравнивает PR (head) с точкой ответвления от основной ветки и находит попытки
ослабить приёмку: удаление тестов, пропуск тестов, отключение проверок,
снижение порогов, ослабление правил анализаторов и pipeline.

В CI запускается из workflow `guard` (событие pull_request_target): и сам
workflow, и этот скрипт берутся из ОСНОВНОЙ ветки, а код PR только читается
через `git show` и не выполняется — изменить или отключить стража в том же PR
нельзя.

Ослабление блокирует PR. Если оно действительно нужно, владелец кода ставит на
PR метку `acknowledged-weakening` — изменение остаётся видимым (метка, сводка
стража), а слияние всё равно требует одобрения владельца кода (CODEOWNERS).

  python3 scripts/ci_guard.py --base origin/main --head HEAD
"""

import argparse
import ast
import json
import os
import re
import subprocess  # nosec B404 # -- вызывается только git с фиксированными аргументами
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from shutil import which

ROOT = Path(__file__).resolve().parent.parent
ACK_LABEL = "acknowledged-weakening"

# Критические файлы приёмки (совпадают с .github/CODEOWNERS).
CRITICAL = (
    "tests/",
    "Makefile",
    "pyproject.toml",
    "scripts/",
    "security/",
    ".gitleaks.toml",
    ".github/",
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yml",
    "nginx/",
    "deploy/",
    "requirements.txt",
    "requirements-runtime.txt",
    "requirements.lock",
    "alembic/versions/",
    "CONTRIBUTING.md",
)
# Изменение этих файлов меняет сами правила приёмки — нужна явная отметка.
RULE_FILES = (
    "scripts/check_policy.py",
    "scripts/ci_guard.py",
    "scripts/container_check.py",
    "scripts/vuln_gate.py",
    "scripts/mutation_check.py",
    ".github/CODEOWNERS",
    ".github/workflows/guard.yml",
    ".github/rulesets/main.json",
    ".gitleaks.toml",
)
CHECK_TARGETS = (
    "verify",
    "policy",
    "lint",
    "format-check",
    "sast",
    "test",
    "migrate-check",
    "migrate-roundtrip",
    "backup-check",
    "deps-audit",
    "secrets-scan",
    "image-scan",
    "container-check",
)
SKIP = re.compile(
    r"pytest\.mark\.(skip|skipif|xfail)\b|pytest\.(skip|xfail|importorskip)\("
)
SUPPRESSION = re.compile(r"#\s*(noqa|nosec|pragma:\s*no\s*cover|type:\s*ignore)\b")
IGNORE_ERRORS = re.compile(r"\|\|\s*true|--exit-zero|^\t-")
DISABLED_STEP = re.compile(
    r"continue-on-error:\s*true|^\s*if:\s*(\$\{\{\s*)?false", re.MULTILINE
)


@dataclass
class Finding:
    weakening: bool
    area: str
    message: str


def git(*args: str) -> str:
    git_path = which("git")
    if git_path is None:
        raise SystemExit("Git не найден в PATH")
    result = subprocess.run(  # nosec B603 # -- argv формируется в коде, без shell
        [str(Path(git_path).resolve()), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout


def show(ref: str, path: str) -> str | None:
    try:
        return git("show", f"{ref}:{path}")
    except RuntimeError:
        return None


def files_at(ref: str, prefix: str) -> list[str]:
    try:
        return git("ls-tree", "-r", "--name-only", ref, "--", prefix).split()
    except RuntimeError:
        return []


# ---- Тесты --------------------------------------------------------------------------


def count_tests(ref: str) -> int:
    total = 0
    for path in files_at(ref, "tests"):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(show(ref, path) or "")
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test"):
                    total += 1
    return total


def added_lines(base: str, head: str, *paths: str) -> list[tuple[str, str]]:
    """(файл, строка) для добавленных строк в diff."""
    diff = git("diff", "--unified=0", "--no-color", base, head, "--", *paths)
    result, current = [], ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
        elif line.startswith("+") and not line.startswith("+++"):
            result.append((current, line[1:]))
    return result


def check_tests(base: str, head: str) -> list[Finding]:
    findings = []
    for line in git(
        "diff", "--name-status", "-M", base, head, "--", "tests"
    ).splitlines():
        parts = line.split("\t")
        status, old = parts[0], parts[1]
        new = parts[2] if len(parts) > 2 else ""
        if status == "D" or (status.startswith("R") and not new.startswith("tests/")):
            findings.append(Finding(True, "тесты", f"удалён тестовый файл {old}"))
    before, after = count_tests(base), count_tests(head)
    if after < before:
        findings.append(
            Finding(True, "тесты", f"число тестов уменьшилось: {before} → {after}")
        )
    else:
        findings.append(Finding(False, "тесты", f"число тестов: {before} → {after}"))
    for path, line in added_lines(base, head, "tests"):
        if SKIP.search(line):
            findings.append(
                Finding(
                    True, "тесты", f"{path}: добавлен пропуск теста: {line.strip()}"
                )
            )
    for path, line in added_lines(base, head, "app", "tests", "scripts", "alembic"):
        match = SUPPRESSION.search(line)
        if match:
            findings.append(
                Finding(
                    True,
                    "анализаторы",
                    f"{path}: добавлено отключение проверки «{match.group(0)}»",
                )
            )
    return findings


# ---- Пороги и правила анализаторов -----------------------------------------------


def load_toml(ref: str, path: str) -> dict:
    text = show(ref, path)
    try:
        return tomllib.loads(text) if text else {}
    except tomllib.TOMLDecodeError:
        return {}


def dig(data: dict, *keys, default=None):
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return default
        data = data[key]
    return data


def check_pyproject(base: str, head: str) -> list[Finding]:
    old, new = load_toml(base, "pyproject.toml"), load_toml(head, "pyproject.toml")
    findings = []
    old_cov = dig(old, "tool", "coverage", "report", "fail_under", default=0)
    new_cov = dig(new, "tool", "coverage", "report", "fail_under", default=0)
    if new_cov < old_cov:
        findings.append(
            Finding(True, "покрытие", f"порог покрытия снижен: {old_cov} → {new_cov}")
        )
    old_opts = set(dig(old, "tool", "pytest", "ini_options", "addopts", default=[]))
    new_opts = set(dig(new, "tool", "pytest", "ini_options", "addopts", default=[]))
    for option in sorted(old_opts - new_opts):
        findings.append(Finding(True, "pytest", f"удалена опция pytest {option}"))
    for option in sorted(new_opts - old_opts):
        if re.search(r"--(no-cov|deselect|ignore|cov-fail-under|exitfirst)", option):
            findings.append(Finding(True, "pytest", f"добавлена опция {option}"))
    old_select = set(dig(old, "tool", "ruff", "lint", "select", default=[]))
    new_select = set(dig(new, "tool", "ruff", "lint", "select", default=[]))
    for rule in sorted(old_select - new_select):
        findings.append(Finding(True, "ruff", f"отключена группа правил {rule}"))
    for key in ("ignore", "extend-ignore", "per-file-ignores"):
        old_ign = dig(old, "tool", "ruff", "lint", key, default=[])
        new_ign = dig(new, "tool", "ruff", "lint", key, default=[])
        added = sorted(set(map(str, new_ign)) - set(map(str, old_ign)))
        for rule in added:
            findings.append(
                Finding(True, "ruff", f"новое исключение ruff {key}: {rule}")
            )
    for tool, key in (("ruff", "extend-exclude"), ("black", "extend-exclude")):
        old_ex = dig(old, "tool", tool, key, default="")
        new_ex = dig(new, "tool", tool, key, default="")
        if str(new_ex) != str(old_ex):
            findings.append(
                Finding(
                    True, tool, f"изменены исключённые пути: {old_ex!r} → {new_ex!r}"
                )
            )
    return findings


def check_policy_script(base: str, head: str) -> list[Finding]:
    def min_coverage(ref: str) -> int:
        match = re.search(
            r"^MIN_COVERAGE\s*=\s*(\d+)",
            show(ref, "scripts/check_policy.py") or "",
            re.M,
        )
        return int(match.group(1)) if match else 0

    old, new = min_coverage(base), min_coverage(head)
    if new < old:
        return [
            Finding(True, "покрытие", f"MIN_COVERAGE в check_policy.py: {old} → {new}")
        ]
    return []


# ---- Makefile ---------------------------------------------------------------------------


def make_targets(text: str) -> dict[str, tuple[set[str], list[str]]]:
    """{цель: (зависимости, строки рецепта)}."""
    targets, current = {}, None
    for line in text.splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+):(?!=)\s*([^#]*)", line)
        if match and not line.startswith("\t"):
            current = match.group(1)
            deps = set(match.group(2).split())
            targets[current] = (deps, [])
        elif line.startswith("\t") and current:
            targets[current][1].append(line)
        elif line.strip() and not line.startswith("#"):
            current = None
    return targets


def check_makefile(base: str, head: str) -> list[Finding]:
    old = make_targets(show(base, "Makefile") or "")
    new = make_targets(show(head, "Makefile") or "")
    findings = []
    for target in CHECK_TARGETS:
        if target in old and target not in new:
            findings.append(
                Finding(True, "Makefile", f"удалена цель проверки {target}")
            )
            continue
        if target not in old:
            continue
        removed = old[target][0] - new[target][0]
        if removed:
            findings.append(
                Finding(True, "Makefile", f"из {target} убраны шаги: {sorted(removed)}")
            )
        before = sum(bool(IGNORE_ERRORS.search(r)) for r in old[target][1])
        after = sum(bool(IGNORE_ERRORS.search(r)) for r in new[target][1])
        if after > before:
            findings.append(
                Finding(True, "Makefile", f"в {target} добавлено игнорирование ошибок")
            )
    return findings


# ---- Pipeline ------------------------------------------------------------------------------


def workflow_jobs(text: str) -> dict[str, str]:
    """{job id: текст блока} для jobs верхнего уровня."""
    jobs, current, in_jobs = {}, None, False
    for line in text.splitlines():
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
            continue
        if in_jobs and re.match(r"^\S", line):
            in_jobs = False
        if not in_jobs:
            continue
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            jobs[current] = ""
        elif current:
            jobs[current] += line + "\n"
    return jobs


def job_needs(block: str) -> set[str]:
    match = re.search(r"^    needs:\s*\[([^\]]*)\]", block, re.M)
    if match:
        return {n.strip() for n in match.group(1).split(",") if n.strip()}
    match = re.search(r"^    needs:\s*(\S+)\s*$", block, re.M)
    return {match.group(1)} if match else set()


def check_workflows(base: str, head: str) -> list[Finding]:
    findings = []
    for path in files_at(base, ".github/workflows"):
        old_text, new_text = show(base, path) or "", show(head, path)
        if new_text is None:
            findings.append(Finding(True, "pipeline", f"удалён workflow {path}"))
            continue
        old_jobs, new_jobs = workflow_jobs(old_text), workflow_jobs(new_text)
        for job in sorted(set(old_jobs) - set(new_jobs)):
            findings.append(Finding(True, "pipeline", f"{path}: удалена стадия {job}"))
        for job in sorted(set(old_jobs) & set(new_jobs)):
            lost = job_needs(old_jobs[job]) - job_needs(new_jobs[job])
            if lost:
                findings.append(
                    Finding(
                        True, "pipeline", f"{path}: {job} больше не ждёт {sorted(lost)}"
                    )
                )
            before = len(DISABLED_STEP.findall(old_jobs[job]))
            after = len(DISABLED_STEP.findall(new_jobs[job]))
            if after > before:
                findings.append(
                    Finding(
                        True,
                        "pipeline",
                        f"{path}: в {job} шаг отключён (continue-on-error / if: false)",
                    )
                )
        old_make = set(re.findall(r"\bmake\s+([a-z][a-z0-9-]*)", old_text))
        new_make = set(re.findall(r"\bmake\s+([a-z][a-z0-9-]*)", new_text))
        for target in sorted(old_make - new_make):
            findings.append(
                Finding(True, "pipeline", f"{path}: убран запуск make {target}")
            )
    return findings


# ---- Исключения безопасности ------------------------------------------------------------


def check_security(base: str, head: str) -> list[Finding]:
    path = "security/vulnerability-allowlist.toml"
    old = {e.get("id"): e for e in load_toml(base, path).get("exception", [])}
    new = {e.get("id"): e for e in load_toml(head, path).get("exception", [])}
    findings = []
    for ident in sorted(set(new) - set(old)):
        findings.append(
            Finding(True, "безопасность", f"новое исключение уязвимости {ident}")
        )
    for ident in sorted(set(new) & set(old)):
        if str(new[ident].get("expires")) > str(old[ident].get("expires")):
            findings.append(
                Finding(True, "безопасность", f"продлено исключение {ident}")
            )
    return findings


def check_rule_files(base: str, head: str) -> list[Finding]:
    changed = git("diff", "--name-only", base, head).split()
    return [
        Finding(True, "правила приёмки", f"изменён файл правил {path}")
        for path in changed
        if path in RULE_FILES
    ]


def critical_changes(base: str, head: str) -> list[str]:
    changed = git("diff", "--name-only", base, head).split()
    return [p for p in changed if any(p == c or p.startswith(c) for c in CRITICAL)]


# ---- Отчёт -------------------------------------------------------------------------------


def report(findings: list[Finding], critical: list[str], acknowledged: bool) -> int:
    weakening = [f for f in findings if f.weakening]
    lines = ["### Страж критических файлов", ""]
    if critical:
        lines.append(
            "Изменены критические файлы — нужно одобрение владельца кода (CODEOWNERS):"
        )
        lines += [f"- `{p}`" for p in critical]
        lines.append("")
    if findings:
        lines += ["| | Область | Что найдено |", "|---|---|---|"]
        for f in findings:
            mark = (
                "❌"
                if f.weakening and not acknowledged
                else ("⚠️" if f.weakening else "ℹ️")
            )
            lines.append(f"| {mark} | {f.area} | {f.message} |")
        lines.append("")
    if weakening and acknowledged:
        verdict = (
            f"⚠️ Ослаблений: {len(weakening)}, подтверждено меткой `{ACK_LABEL}`. "
            "Слияние возможно только после одобрения владельца кода."
        )
    elif weakening:
        verdict = (
            f"❌ НЕ ПРИНЯТО: найдено ослаблений приёмки — {len(weakening)}. "
            f"Если это осознанное решение, владелец кода ставит метку `{ACK_LABEL}`."
        )
    else:
        verdict = "✅ Ослаблений приёмки не найдено."
    lines.append(verdict)
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if os.environ.get("GITHUB_ACTIONS"):
        for f in weakening:
            print(
                f"::{'warning' if acknowledged else 'error'} title=ci-guard::{f.message}"
            )
    return 1 if weakening and not acknowledged else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    options = parser.parse_args()
    labels = json.loads(os.environ.get("PR_LABELS") or "[]")
    base = git("merge-base", options.base, options.head).strip()
    head = options.head
    findings = (
        check_tests(base, head)
        + check_pyproject(base, head)
        + check_policy_script(base, head)
        + check_makefile(base, head)
        + check_workflows(base, head)
        + check_security(base, head)
        + check_rule_files(base, head)
    )
    return report(findings, critical_changes(base, head), ACK_LABEL in labels)


if __name__ == "__main__":
    sys.exit(main())
