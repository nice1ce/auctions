"""Сканирование Python-зависимостей и Docker-образа с сохранением отчётов."""

import argparse
import json
import os
import re
import subprocess  # nosec B404 -- команды передаются списком аргументов
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

POLICY = Path("security/vulnerability-allowlist.toml")
FIELDS = ("id", "package", "reason", "mitigation", "expires", "approved_by")
CACHE = Path(".ci-cache").resolve()


def run(*args):
    return subprocess.run(args, check=False).returncode  # nosec B603 -- без shell


def package_key(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def load_exceptions():
    entries = tomllib.loads(POLICY.read_text(encoding="utf-8")).get("exception", [])
    today = datetime.now(UTC).date()
    allowed = set()
    for entry in entries:
        if not all(str(entry.get(key, "")).strip() for key in FIELDS):
            raise ValueError(f"неполная запись исключения: {entry.get('id', '?')}")
        ident = entry["id"]
        if not re.fullmatch(
            r"CVE-\d{4}-\d{4,}|GHSA-[a-z0-9]{4}(?:-[a-z0-9]{4}){2}", ident
        ):
            raise ValueError(f"некорректный идентификатор исключения: {ident}")
        if date.fromisoformat(str(entry["expires"])) < today:
            raise ValueError(f"истёк срок исключения уязвимости {ident}")
        package = package_key(entry["package"])
        if (package, ident) in allowed:
            raise ValueError(f"повтор исключения для {package}: {ident}")
        allowed.add((package, ident))
    return allowed


def excepted(allowed, package, ids):
    return any((package_key(package), ident) in allowed for ident in ids)


def save_summary(path, title, lines):
    summary = "\n".join((f"## {title}", "", *lines, ""))
    path.write_text(summary, encoding="utf-8")
    print(summary)


def deps(python, reports, allowed):
    cache = CACHE / "pip-audit"
    cache.mkdir(parents=True, exist_ok=True)
    command = (
        python,
        "-m",
        "pip_audit",
        "--strict",
        "--progress-spinner",
        "off",
        "--cache-dir",
        str(cache),
        "--aliases",
        "on",
        "-f",
        "json",
    )
    lines = []
    blocked = False
    for mode, args in (
        ("runtime", ("--no-deps", "--disable-pip", "-r", "requirements.lock")),
        ("dev", ()),
    ):
        path = reports / f"pip-audit-{mode}.json"
        path.unlink(missing_ok=True)
        code = run(*command, *args, "-o", str(path))
        if code not in (0, 1) or not path.is_file():
            lines.append(f"- {mode}: ошибка pip-audit (код {code})")
            blocked = True
            continue
        dependencies = json.loads(path.read_text(encoding="utf-8"))["dependencies"]
        findings = [
            (item, vuln) for item in dependencies for vuln in item.get("vulns", [])
        ]
        lines.append(f"- {mode}: пакетов {len(dependencies)}, находок {len(findings)}")
        skipped = [item["name"] for item in dependencies if "skip_reason" in item]
        if skipped:
            lines.append(f"  - Пропущены пакеты: {', '.join(sorted(skipped))}")
            blocked = True
        if code == 1 and not findings:
            blocked = True
            lines.append("  - pip-audit завершился с ошибкой без отчёта о находках")
        for item, vuln in findings:
            ident = vuln["id"]
            ignored = excepted(allowed, item["name"], [ident, *vuln.get("aliases", [])])
            blocked |= not ignored
            fixes = ", ".join(vuln.get("fix_versions", [])) or "—"
            status = "согласованное исключение" if ignored else "блокирует"
            lines.append(
                f"  - {item['name']} {item['version']}: {ident} ({status}, исправления: {fixes})"
            )
    save_summary(reports / "deps-audit.md", "Аудит Python-зависимостей", lines)
    return int(blocked)


def image_scan(image, reports, allowed):
    cache = CACHE / "trivy"
    cache.mkdir(parents=True, exist_ok=True)
    path = reports / "trivy-image.json"
    path.unlink(missing_ok=True)
    with TemporaryDirectory(dir=CACHE) as tmp:
        archive = Path(tmp) / "image.tar"
        saved = run("docker", "save", "--output", str(archive), image)
        if saved:
            return saved
        code = run(
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--volume",
            f"{archive}:/image.tar:ro",
            "--volume",
            f"{reports}:/reports",
            "--volume",
            f"{cache}:/cache",
            "aquasec/trivy:0.76.2",
            "--cache-dir",
            "/cache",
            "image",
            "--input",
            "/image.tar",
            "--scanners",
            "vuln",
            "--exit-code",
            "0",
            "--timeout",
            "10m",
            "--format",
            "json",
            "--output",
            "/reports/trivy-image.json",
        )
        if code or not path.is_file():
            return code or 1
    results = json.loads(path.read_text(encoding="utf-8")).get("Results", [])
    lines = []
    blocked = False
    for result in results:
        findings = result.get("Vulnerabilities") or []
        lines.append(f"- {result['Target']}: находок {len(findings)}")
        for vuln in findings:
            ident, package = vuln["VulnerabilityID"], vuln["PkgName"]
            critical = vuln["Severity"] == "CRITICAL" and bool(vuln.get("FixedVersion"))
            ignored = critical and excepted(allowed, package, [ident])
            blocking = critical and not ignored
            blocked |= blocking
            if blocking:
                status = " (блокирует)"
            elif ignored:
                status = " (согласованное исключение)"
            else:
                status = ""
            lines.append(
                f"  - {vuln['Severity']} {package} {vuln['InstalledVersion']}: {ident}{status}"
            )
    save_summary(
        reports / "image-scan.md", "Анализ образа Trivy", lines or ["Находок нет."]
    )
    return int(blocked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("deps").add_argument("--python", required=True)
    sub.add_parser("image").add_argument("image")
    options = parser.parse_args()
    reports = Path("reports").resolve()
    reports.mkdir(exist_ok=True)
    try:
        allowed = load_exceptions()
        if options.mode == "deps":
            return deps(options.python, reports, allowed)
        return image_scan(options.image, reports, allowed)
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"Ошибка проверки уязвимостей: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
