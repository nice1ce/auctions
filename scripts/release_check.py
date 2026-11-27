"""Проверка работающего выпуска (Lab 6, п. 7–9).

  python3 scripts/release_check.py --url http://127.0.0.1:8081 \
      [--version 0.1.0-abc1234] [--commit <полный SHA>]

Через nginx, как пользователь:
  1. служебный адрес: /health и /health/ready;
  2. версия: /version на КАЖДОМ экземпляре совпадает с ожидаемой версией и
     commit (они зашиты в образ, значит, работает именно выпускаемый образ);
  3. основной пользовательский сценарий: регистрация и вход, продавец и
     покупатель, аукцион, лот, ставка, отказ в ставке ниже шага, продажа.

Любая ошибка — код выхода 1: выпуск не считается успешным.
"""

import argparse
import http.client
import json
import os
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit


class CheckFailed(Exception):
    pass


class Client:
    """Минимальный HTTP-клиент с cookie сессии (только стандартная библиотека)."""

    def __init__(self, base_url: str) -> None:
        parts = urlsplit(base_url)
        self.host, self.port = parts.hostname or "127.0.0.1", parts.port or 80
        self.cookies: dict[str, str] = {}

    def call(self, method: str, path: str, body: dict | None = None):
        """(код ответа, JSON или None, экземпляр приложения)."""
        headers = {"Content-Type": "application/json"}
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        data = json.dumps(body) if body is not None else None
        connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        except OSError as error:
            raise CheckFailed(f"{method} {path}: нет ответа ({error})") from None
        finally:
            connection.close()
        for cookie in response.headers.get_all("Set-Cookie") or []:
            name, _, rest = cookie.partition("=")
            value = rest.split(";", 1)[0].strip('"')
            if value and "max-age=0" not in cookie.lower():
                self.cookies[name.strip()] = value
            else:
                self.cookies.pop(name.strip(), None)
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return response.status, payload, response.getheader("X-Instance-Id", "?")

    def expect(self, method: str, path: str, status: int, body: dict | None = None):
        code, payload, instance = self.call(method, path, body)
        if code != status:
            raise CheckFailed(
                f"{method} {path}: ожидался {status}, получен {code} ({payload})"
            )
        return payload, instance


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failed = False

    def ok(self, message: str) -> None:
        print(f"   [OK] {message}")
        self.lines.append(f"| ✅ | {message} |")

    def fail(self, message: str) -> None:
        print(f"   [FAIL] {message}")
        self.lines.append(f"| ❌ | {message} |")
        self.failed = True

    def section(self, title: str) -> None:
        print(f"\n-- {title}")


def check_endpoints(client: Client, report: Report) -> None:
    report.section("служебный адрес")
    payload, instance = client.expect("GET", "/health", 200)
    report.ok(f"/health: {payload.get('status')} (экземпляр {instance})")
    payload, instance = client.expect("GET", "/health/ready", 200)
    report.ok(f"/health/ready: {payload.get('status')} (экземпляр {instance})")


def check_version(client: Client, report: Report, version: str, commit: str) -> None:
    report.section("работающая версия")
    # После перезапуска экземпляра nginx может до 15 с (fail_timeout) не
    # отправлять на него запросы — опрашиваем до 30 с, пока не ответят оба.
    seen: dict[str, dict] = {}
    deadline = time.monotonic() + 30
    requests = 0
    while requests < 12 or (len(seen) < 2 and time.monotonic() < deadline):
        payload, instance = client.expect("GET", "/version", 200)
        seen[payload.get("instance", instance)] = payload
        requests += 1
        if requests >= 12:
            time.sleep(1)
    if len(seen) < 2:
        raise CheckFailed(
            f"ответил только экземпляр {sorted(seen)} — ожидалось не менее 2"
        )
    for instance, payload in sorted(seen.items()):
        problems = []
        if version and payload.get("version") != version:
            problems.append(f"версия {payload.get('version')} != {version}")
        if commit and payload.get("commit") != commit:
            problems.append(f"commit {payload.get('commit')} != {commit}")
        if problems:
            raise CheckFailed(f"экземпляр {instance}: {'; '.join(problems)}")
        report.ok(
            f"{instance}: версия {payload.get('version')}, commit {str(payload.get('commit'))[:12]}"
        )


def check_scenario(client: Client, report: Report) -> None:
    report.section("основной пользовательский сценарий")
    stamp = f"{int(time.time())}-{secrets.token_hex(3)}"
    email, password = f"smoke-{stamp}@staging.local", secrets.token_urlsafe(16)

    client.expect(
        "POST", "/api/auth/register", 201, {"email": email, "password": password}
    )
    client.expect("POST", "/api/auth/logout", 204)
    client.expect(
        "POST", "/api/auth/login", 200, {"email": email, "password": password}
    )
    me, _ = client.expect("GET", "/api/auth/me", 200)
    if me.get("email") != email:
        raise CheckFailed(f"/api/auth/me вернул {me.get('email')}, ожидался {email}")
    report.ok("регистрация, выход, вход и сессия пользователя")

    seller, _ = client.expect(
        "POST",
        "/api/sellers",
        201,
        {"name": f"Smoke seller {stamp}", "email": f"s-{email}"},
    )
    buyer, _ = client.expect(
        "POST",
        "/api/buyers",
        201,
        {"name": f"Smoke buyer {stamp}", "email": f"b-{email}"},
    )
    now = datetime.now(UTC)
    auction, _ = client.expect(
        "POST",
        "/api/auctions",
        201,
        {
            "name": f"Smoke auction {stamp}",
            "start_at": (now - timedelta(minutes=1)).isoformat(),
            "end_at": (now + timedelta(days=1)).isoformat(),
        },
    )
    started, _ = client.expect("POST", f"/api/auctions/{auction['id']}/start", 200)
    if started.get("status") != "ACTIVE":
        raise CheckFailed(f"аукцион после запуска в статусе {started.get('status')}")
    lot, _ = client.expect(
        "POST",
        "/api/lots",
        201,
        {
            "auction_id": auction["id"],
            "seller_id": seller["id"],
            "name": f"Smoke lot {stamp}",
            "starting_price": "1000.00",
        },
    )
    report.ok(
        f"продавец, покупатель, аукцион {auction['id']} (ACTIVE) и лот {lot['id']}"
    )

    client.expect(
        "POST",
        f"/api/lots/{lot['id']}/bids",
        201,
        {"buyer_id": buyer["id"], "amount": "1100.00"},
    )
    client.expect(
        "POST",
        f"/api/lots/{lot['id']}/bids",
        409,
        {"buyer_id": buyer["id"], "amount": "1150.00"},
    )
    current, _ = client.expect("GET", f"/api/lots/{lot['id']}", 200)
    if Decimal(str(current.get("current_price"))) != Decimal("1100.00"):
        raise CheckFailed(
            f"текущая цена лота {current.get('current_price')}, ожидалось 1100.00"
        )
    bids, _ = client.expect("GET", f"/api/lots/{lot['id']}/bids", 200)
    if len(bids) != 1:
        raise CheckFailed(f"у лота {len(bids)} ставок, ожидалась 1")
    report.ok("ставка 1100 принята, ставка ниже шага отклонена (409), цена лота 1100")

    client.expect(
        "POST",
        "/api/sales",
        201,
        {"lot_id": lot["id"], "buyer_id": buyer["id"], "price": "1100.00"},
    )
    sold, _ = client.expect("GET", f"/api/lots/{lot['id']}", 200)
    if sold.get("status") != "SOLD":
        raise CheckFailed(f"лот после продажи в статусе {sold.get('status')}")
    client.expect("POST", f"/api/auctions/{auction['id']}/finish", 200)
    report.ok("продажа оформлена, лот SOLD, аукцион завершён")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--version", default="")
    parser.add_argument("--commit", default="")
    options = parser.parse_args()

    client, report = Client(options.url), Report()
    for check in (
        lambda: check_endpoints(client, report),
        lambda: check_version(client, report, options.version, options.commit),
        lambda: check_scenario(client, report),
    ):
        try:
            check()
        except CheckFailed as error:
            report.fail(str(error))
            break

    verdict = (
        "❌ проверка выпуска НЕ ПРОЙДЕНА" if report.failed else "✅ выпуск работает"
    )
    print(f"\n{verdict}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n| | Проверка выпуска |\n|---|---|\n" + "\n".join(report.lines))
            fh.write(f"\n\n**{verdict}**\n")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
