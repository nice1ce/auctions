"""Сканирование Python-зависимостей и Docker-образа с сохранением отчётов."""

import argparse
import os
import subprocess  # nosec B404 -- команды передаются списком аргументов
from pathlib import Path
from tempfile import TemporaryDirectory


def run(*args):
    return subprocess.run(args, check=False).returncode  # nosec B603 -- без shell


def deps(python, reports):
    audit = (
        python,
        "-m",
        "pip_audit",
        "--strict",
        "--progress-spinner",
        "off",
        "-f",
        "json",
    )
    runtime = run(
        *audit,
        "--no-deps",
        "--disable-pip",
        "-r",
        "requirements.lock",
        "-o",
        str(reports / "pip-audit-runtime.json"),
    )
    development = run(*audit, "-o", str(reports / "pip-audit-dev.json"))
    return runtime or development


def image_scan(image, reports):
    state = Path(".ci-state").resolve()
    cache = state / "trivy"
    cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=state) as tmp:
        archive = Path(tmp) / "image.tar"
        saved = run("docker", "save", "--output", str(archive), image)
        if saved:
            return saved
        return run(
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
            "--ignore-unfixed",
            "--severity",
            "CRITICAL",
            "--exit-code",
            "1",
            "--timeout",
            "10m",
            "--format",
            "json",
            "--output",
            "/reports/trivy-image.json",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("deps").add_argument("--python", required=True)
    sub.add_parser("image").add_argument("image")
    options = parser.parse_args()
    reports = Path("reports").resolve()
    reports.mkdir(exist_ok=True)
    if options.mode == "deps":
        return deps(options.python, reports)
    return image_scan(options.image, reports)


if __name__ == "__main__":
    raise SystemExit(main())
