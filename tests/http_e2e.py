import http.client
import json
import socket
import tempfile
import threading
import time
from pathlib import Path

import uvicorn

from ledger.main import create_app
from tests.test_domain import START


class Clock:
    def __init__(self):
        self.now = START - 100

    def __call__(self):
        return self.now


def request(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    encoded = None if body is None else json.dumps(body)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, encoded, headers)
    response = conn.getresponse()
    data = json.loads(response.read())
    conn.close()
    return response.status, data


def main():
    clock = Clock()
    with tempfile.TemporaryDirectory() as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        config = uvicorn.Config(
            create_app(Path(tmp) / "e2e.db", clock),
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    if request(port, "GET", "/state")[0] == 200:
                        break
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise AssertionError("server did not start")
                time.sleep(0.05)

            init = {
                "entry_id": "e2e-init",
                "opening_balance_cents": 900000,
                "period_start_at": START,
                "timezone": "Asia/Shanghai",
                "config": {},
            }
            assert request(port, "POST", "/init", init)[0] == 200
            clock.now = START
            assert request(
                port, "POST", "/cron/check", {"entry_id": "e2e-cron-1"}
            )[0] == 200
            assert request(
                port,
                "POST",
                "/transactions",
                {
                    "entry_id": "e2e-loan",
                    "channel": "loan",
                    "amount_cents": 50000,
                    "category": "food",
                    "note": "dinner",
                },
            )[0] == 200
            assert request(
                port,
                "POST",
                "/travel/allocate",
                {"entry_id": "e2e-trip", "amount_cents": 30000, "note": "trip"},
            )[0] == 200
            assert request(
                port,
                "POST",
                "/transactions",
                {
                    "entry_id": "e2e-trip-spend",
                    "channel": "travel",
                    "travel_id": "travel:e2e-trip",
                    "amount_cents": 12000,
                    "category": "other",
                    "note": "train",
                },
            )[0] == 200
            status, settled = request(
                port,
                "POST",
                "/travel/settle",
                {"entry_id": "e2e-settle", "travel_id": "travel:e2e-trip"},
            )
            assert status == 200
            assert settled["state"]["net_assets_cents"] == 818000

            status, drained = request(
                port,
                "POST",
                "/transactions",
                {
                    "entry_id": "e2e-drain",
                    "channel": "normal",
                    "amount_cents": 140000,
                    "category": "other",
                    "note": "drain",
                },
            )
            assert status == 200 and drained["state"]["pool_cents"] == 0

            for week in range(1, 4):
                clock.now = START + week * 7 * 86400
                status, deferred = request(
                    port,
                    "POST",
                    "/cron/check",
                    {"entry_id": f"e2e-defer-{week}"},
                )
                assert status == 200
                loan = deferred["state"]["loans"]["loan:e2e-loan"]
                assert loan["unpaid_penalty_cents"] == week * 1000

            clock.now = START + 28 * 86400
            status, receipt = request(
                port, "POST", "/cron/check", {"entry_id": "e2e-period-2"}
            )
            assert status == 200
            assert receipt["state"]["savings_cents"] == 13000
            assert receipt["state"]["pool_cents"] == 77000
            assert receipt["state"]["net_assets_cents"] == 658000
            loan = receipt["state"]["loans"]["loan:e2e-loan"]
            assert loan["principal_remaining_cents"] == 0

            for entry_id, note in (
                ("e2e-http-reverse", "http-reverse"),
                ("e2e-http-refund", "http-refund"),
            ):
                assert request(
                    port,
                    "POST",
                    "/transactions",
                    {
                        "entry_id": entry_id,
                        "channel": "normal",
                        "amount_cents": 1000,
                        "category": "other",
                        "note": note,
                    },
                )[0] == 200

            first = request(port, "GET", "/transactions?q=http-&limit=1")[1]
            assert len(first["items"]) == 1
            assert first["next_before_seq"] is not None
            second = request(
                port,
                "GET",
                f"/transactions?q=http-&limit=1&before_seq={first['next_before_seq']}",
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
                    "entry_id": "e2e-refund-result",
                    "amount_cents": 400,
                    "reason": "merchant refund",
                },
            )
            assert status == 200
            assert refunded["state"]["net_assets_cents"] == 656400
            assert refunded["state"]["savings_cents"] == 13400
            assert refunded["state"]["pool_cents"] == 75000

            status, reversed_receipt = request(
                port,
                "POST",
                f"/transactions/{reverse_target['seq']}/reverse",
                {"entry_id": "e2e-reverse-result", "reason": "wrong entry"},
            )
            assert status == 200
            assert reversed_receipt["state"]["net_assets_cents"] == 657400
            assert reversed_receipt["state"]["pool_cents"] == 76000

            status, adjusted = request(
                port,
                "POST",
                "/adjustments/net-assets",
                {
                    "entry_id": "e2e-adjust-result",
                    "amount_cents": -400,
                    "reason": "cash count",
                },
            )
            assert status == 200
            assert adjusted["state"]["net_assets_cents"] == 657000
            assert request(port, "GET", "/replay/verify")[1]["ok"] is True
            print("HTTP end-to-end verification passed")
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            if thread.is_alive():
                raise AssertionError("server did not stop")


if __name__ == "__main__":
    main()
