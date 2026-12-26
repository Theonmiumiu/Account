import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from tests.test_domain import START


def run(*args: str) -> str:
    result = subprocess.run(args, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"command failed: {' '.join(args)}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout.strip()


def request(port: int, method: str, path: str, body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        encoded = None if body is None else json.dumps(body)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, encoded, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def wait_until_healthy(container: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = run(
            "docker",
            "inspect",
            "--format",
            "{{.State.Health.Status}}",
            container,
        )
        if status == "healthy":
            return
        if status == "unhealthy":
            break
        time.sleep(0.1)
    logs = run("docker", "logs", container)
    raise AssertionError(f"container did not become healthy: {status}\n{logs}")


def set_clock(container: str, now: int) -> None:
    run(
        "docker", "exec", "--env", f"NOW={now}", container,
        "python", "-c",
        'import os; from pathlib import Path; Path("/data/test-clock").write_text(os.environ["NOW"], encoding="utf-8")',
    )


def main():
    image = os.environ.get("LEDGER_IMAGE", "local-ledger:latest")
    clock_server = Path(__file__).with_name("clock_server.py").resolve()
    suffix = uuid.uuid4().hex[:12]
    container = f"ledger-docker-test-{suffix}"
    volume = f"ledger-docker-test-{suffix}"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    try:
        run(
            "docker",
            "run",
            "--detach",
            "--name",
            container,
            "--env",
            "LEDGER_TEST_CLOCK_FILE=/data/test-clock",
            "--volume",
            f"{volume}:/data",
            "--volume",
            f"{clock_server}:/app/clock_server.py:ro",
            "--publish",
            f"127.0.0.1:{port}:8000",
            image,
            "python",
            "/app/clock_server.py",
        )
        set_clock(container, START - 100)
        wait_until_healthy(container)
        assert request(port, "GET", "/state")[1]["initialized"] is False

        entry_id = str(uuid.uuid4())
        status, receipt = request(
            port,
            "POST",
            "/init",
            {
                "entry_id": entry_id,
                "opening_balance_cents": 900000,
                "period_start_at": START,
                "timezone": "Asia/Shanghai",
                "config": {},
            },
        )
        assert status == 200, receipt
        assert receipt["state"]["net_assets_cents"] == 900000
        status, early = request(
            port,
            "POST",
            "/transactions",
            {
                "entry_id": "docker-prestart",
                "channel": "normal",
                "amount_cents": 1,
                "category": "food",
                "note": "early",
            },
        )
        assert status == 409
        assert early["error"]["code"] == "PRESTART"

        run("docker", "restart", container)
        wait_until_healthy(container)
        assert request(port, "GET", "/state")[1]["net_assets_cents"] == 900000
        events = request(port, "GET", "/transactions?limit=10")[1]["items"]
        assert len(events) == 1
        assert events[0]["entry_id"] == entry_id
        assert request(port, "GET", "/replay/verify")[1]["ok"] is True

        set_clock(container, START)
        status, opened = request(
            port, "POST", "/cron/check", {"entry_id": "docker-open"}
        )
        assert status == 200
        assert opened["state"]["current_week"] == 1
        assert opened["state"]["net_assets_cents"] == 880000
        assert opened["actions"][0]["result"]["fixed_budget_cents"] == 20000

        status, loan = request(
            port,
            "POST",
            "/transactions",
            {
                "entry_id": "docker-loan",
                "channel": "loan",
                "amount_cents": 50000,
                "category": "food",
                "note": "docker loan",
            },
        )
        assert status == 200
        for entry_id, note in (
            ("docker-reverse", "docker-change-reverse"),
            ("docker-refund", "docker-change-refund"),
        ):
            status, _ = request(
                port,
                "POST",
                "/transactions",
                {
                    "entry_id": entry_id,
                    "channel": "normal",
                    "amount_cents": 1000,
                    "category": "food",
                    "note": note,
                },
            )
            assert status == 200

        first = request(port, "GET", "/transactions?q=docker-change-&limit=1")[1]
        assert len(first["items"]) == 1
        assert first["next_before_seq"] is not None
        second = request(
            port,
            "GET",
            f"/transactions?q=docker-change-&limit=1&before_seq={first['next_before_seq']}",
        )[1]
        assert len(second["items"]) == 1
        assert second["next_before_seq"] is None
        refund_target = first["items"][0]
        reverse_target = second["items"][0]

        status, refunded = request(
            port,
            "POST",
            f"/transactions/{refund_target['seq']}/refund",
            {
                "entry_id": "docker-refund-result",
                "amount_cents": 400,
                "reason": "merchant refund",
            },
        )
        assert status == 200
        assert refunded["state"]["net_assets_cents"] == 828400
        assert refunded["state"]["savings_cents"] == 400
        assert refunded["state"]["pool_cents"] == 138000

        status, reversed_receipt = request(
            port,
            "POST",
            f"/transactions/{reverse_target['seq']}/reverse",
            {"entry_id": "docker-reverse-result", "reason": "wrong entry"},
        )
        assert status == 200
        assert reversed_receipt["state"]["net_assets_cents"] == 829400
        assert reversed_receipt["state"]["pool_cents"] == 139000

        status, adjusted = request(
            port,
            "POST",
            "/adjustments/net-assets",
            {
                "entry_id": "docker-adjust-result",
                "amount_cents": -400,
                "reason": "cash count",
            },
        )
        assert status == 200
        assert adjusted["state"]["net_assets_cents"] == 829000
        assert request(port, "GET", "/replay/verify")[1]["ok"] is True

        with tempfile.TemporaryDirectory() as tmp:
            backup = Path(tmp) / "ledger-backup.db"
            run(
                "docker", "exec", "--env", "BACKUP=ledger-backup.db", container,
                "python", "-c",
                'import os, sqlite3; source = sqlite3.connect("/data/ledger.db"); '
                'target = sqlite3.connect("/data/" + os.environ["BACKUP"]); '
                "source.backup(target); target.close(); source.close()",
            )
            run("docker", "cp", f"{container}:/data/ledger-backup.db", str(backup))
            assert backup.stat().st_size > 0
            run(
                "docker", "exec", "--env", "BACKUP=ledger-backup.db", container,
                "python", "-c",
                'import os; from pathlib import Path; Path("/data/" + os.environ["BACKUP"]).unlink()',
            )

            status, changed = request(
                port,
                "PUT",
                "/config",
                {"entry_id": str(uuid.uuid4()), "changes": {"loan_cap": 60000}},
            )
            assert status == 200
            assert changed["state"]["config"]["loan_cap"] == 60000

            set_clock(container, START + 7 * 86400)
            status, advanced = request(
                port, "POST", "/cron/check", {"entry_id": "docker-week-2"}
            )
            assert status == 200
            assert advanced["state"]["current_week"] == 2
            assert advanced["state"]["pool_cents"] == 124000
            assert advanced["state"]["savings_cents"] == 2900
            assert [action["type"] for action in advanced["actions"]] == [
                "close_week",
                "loan_due",
            ]
            loan_action = advanced["actions"][1]
            assert loan_action["result"] == {
                "status": "paid",
                "paid_cents": 15000,
                "principal_cents": 12500,
                "interest_cents": 2500,
                "penalty_paid_cents": 0,
                "new_penalty_cents": 0,
            }
            assert request(port, "GET", "/replay/verify")[1]["ok"] is True

            run("docker", "stop", container)
            run(
                "docker", "run", "--rm", "--user", "root",
                "--volume", f"{volume}:/data", "--entrypoint", "python", image,
                "-c",
                'from pathlib import Path; [Path("/data/ledger.db" + suffix).unlink(missing_ok=True) for suffix in ("-wal", "-shm")]',
            )
            run("docker", "cp", str(backup), f"{container}:/data/ledger.db")
            run(
                "docker", "run", "--rm", "--user", "root",
                "--volume", f"{volume}:/data", "--entrypoint", "chown", image,
                "10001:10001", "/data/ledger.db",
            )
            run("docker", "start", container)
            wait_until_healthy(container)
            restored = request(port, "GET", "/state")[1]
            assert restored["net_assets_cents"] == 829000
            assert restored["current_week"] == 1
            assert restored["pool_cents"] == 139000
            assert restored["savings_cents"] == 400
            assert restored["config"]["loan_cap"] == 50000
            assert request(port, "GET", "/replay/verify")[1]["ok"] is True

        print("Docker end-to-end verification passed")
    finally:
        subprocess.run(
            ["docker", "rm", "--force", container],
            text=True,
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["docker", "volume", "rm", volume],
            text=True,
            capture_output=True,
            check=False,
        )


if __name__ == "__main__":
    main()
