import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from ledger.main import create_app
from tests.test_domain import START


class FakeClock:
    def __init__(self):
        self.now = START - 100

    def __call__(self):
        return self.now


class SequenceClock:
    def __init__(self, values):
        self.values = iter(values)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return next(self.values)


class APITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.client = TestClient(
            create_app(Path(self.tmp.name) / "api.db", self.clock),
            raise_server_exceptions=False,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def init_body(self):
        return {
            "entry_id": "api-init",
            "opening_balance_cents": 900000,
            "period_start_at": START,
            "timezone": "Asia/Shanghai",
            "config": {},
        }

    def start(self):
        self.assertEqual(self.client.post("/init", json=self.init_body()).status_code, 200)
        self.clock.now = START
        self.assertEqual(
            self.client.post("/cron/check", json={"entry_id": "cron-1"}).status_code,
            200,
        )

    def record_expense(self, entry_id, note, amount=100):
        return self.client.post(
            "/transactions",
            json={
                "entry_id": entry_id,
                "channel": "normal",
                "amount_cents": amount,
                "category": "food",
                "note": note,
            },
        )

    def test_full_basic_flow(self):
        self.assertEqual(self.client.post("/init", json=self.init_body()).status_code, 200)
        prestart = self.client.post(
            "/transactions",
            json={
                "entry_id": "early",
                "channel": "normal",
                "amount_cents": 1,
                "category": "food",
                "note": "",
            },
        )
        self.assertEqual(prestart.status_code, 409)
        self.assertEqual(prestart.json()["error"]["code"], "PRESTART")

        self.clock.now = START
        cron = self.client.post("/cron/check", json={"entry_id": "cron-1"})
        self.assertEqual(cron.status_code, 200)
        response = self.client.post(
            "/transactions",
            json={
                "entry_id": "normal-1",
                "channel": "normal",
                "amount_cents": 100,
                "category": "food",
                "note": "meal",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"]["pool_cents"], 139900)
        self.assertEqual(self.client.get("/state").json()["net_assets_cents"], 879900)
        self.assertEqual(len(self.client.get("/transactions?limit=10").json()["items"]), 3)
        self.assertTrue(self.client.get("/replay/verify").json()["ok"])

    def test_past_start_catches_up_on_first_cron(self):
        self.clock.now = START + 8 * 86400
        self.assertEqual(self.client.post("/init", json=self.init_body()).status_code, 200)
        response = self.client.post("/cron/check", json={"entry_id": "past-cron"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"]["current_week"], 2)
        self.assertEqual(response.json()["state"]["current_period"], 1)

    def test_same_entry_id_returns_first_receipt(self):
        first = self.client.post("/init", json=self.init_body())
        second = self.client.post("/init", json=self.init_body())
        self.assertEqual(first.json(), second.json())

        conflict = self.client.post(
            "/init", json={**self.init_body(), "opening_balance_cents": 1}
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "IDEMPOTENCY_CONFLICT")

    def test_config_loan_travel_and_period_stats(self):
        self.start()
        configured = self.client.put(
            "/config",
            json={"entry_id": "config-1", "changes": {"loan_cap": 60000}},
        )
        self.assertEqual(configured.status_code, 200)
        self.assertEqual(configured.json()["state"]["config"]["loan_cap"], 60000)

        loan = self.client.post(
            "/transactions",
            json={
                "entry_id": "loan-1",
                "channel": "loan",
                "amount_cents": 50000,
                "category": "food",
                "note": "dinner",
            },
        )
        self.assertEqual(loan.status_code, 200)
        self.assertIn("loan:loan-1", loan.json()["state"]["loans"])

        self.assertEqual(
            self.client.post(
                "/travel/allocate",
                json={"entry_id": "trip-1", "amount_cents": 30000, "note": "trip"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/transactions",
                json={
                    "entry_id": "trip-spend-1",
                    "channel": "travel",
                    "travel_id": "travel:trip-1",
                    "amount_cents": 12000,
                    "category": "other",
                    "note": "train",
                },
            ).status_code,
            200,
        )
        settled = self.client.post(
            "/travel/settle",
            json={"entry_id": "settle-1", "travel_id": "travel:trip-1"},
        )
        self.assertEqual(settled.status_code, 200)
        self.assertEqual(settled.json()["state"]["net_assets_cents"], 818000)

        stats = self.client.get("/periods/current/stats")
        self.assertEqual(stats.status_code, 200)
        self.assertEqual(stats.json()["food"]["actual_cents"], 50000)
        self.assertEqual(stats.json()["food"]["deviation_cents"], -50000)

    def test_aligned_write_includes_detailed_pre_actions(self):
        self.start()
        self.assertEqual(
            self.client.post(
                "/transactions",
                json={
                    "entry_id": "receipt-loan",
                    "channel": "loan",
                    "amount_cents": 50000,
                    "category": "food",
                    "note": "dinner",
                },
            ).status_code,
            200,
        )
        self.clock.now = START + 7 * 86400
        response = self.client.post(
            "/transactions",
            json={
                "entry_id": "after-due-expense",
                "channel": "normal",
                "amount_cents": 100,
                "category": "food",
                "note": "meal",
            },
        )
        self.assertEqual(response.status_code, 200)
        actions = response.json()["actions"]
        self.assertEqual([action["type"] for action in actions], ["close_week", "loan_due"])
        self.assertEqual(
            actions[1]["result"],
            {
                "status": "paid",
                "paid_cents": 15000,
                "principal_cents": 12500,
                "interest_cents": 2500,
                "penalty_paid_cents": 0,
                "new_penalty_cents": 0,
            },
        )

    def test_deferred_loan_action_includes_penalty_result(self):
        self.start()
        self.client.post(
            "/transactions",
            json={
                "entry_id": "deferred-loan",
                "channel": "loan",
                "amount_cents": 50000,
                "category": "food",
                "note": "dinner",
            },
        )
        self.client.post(
            "/transactions",
            json={
                "entry_id": "drain-before-due",
                "channel": "normal",
                "amount_cents": 140000,
                "category": "other",
                "note": "drain",
            },
        )
        self.clock.now = START + 7 * 86400
        response = self.client.post("/cron/check", json={"entry_id": "defer-cron"})
        action = response.json()["actions"][1]
        self.assertEqual(action["type"], "loan_due")
        self.assertEqual(
            action["result"],
            {
                "status": "deferred",
                "paid_cents": 0,
                "principal_cents": 0,
                "interest_cents": 0,
                "penalty_paid_cents": 0,
                "new_penalty_cents": 1000,
            },
        )

    def test_period_actions_include_amount_results(self):
        self.assertEqual(self.client.post("/init", json=self.init_body()).status_code, 200)
        self.clock.now = START
        opened = self.client.post("/cron/check", json={"entry_id": "result-open-1"})
        self.assertEqual(
            opened.json()["actions"][0]["result"],
            {"fixed_budget_cents": 20000, "pool_cents": 140000},
        )

        self.clock.now = START + 28 * 86400
        changed = self.client.post("/cron/check", json={"entry_id": "result-open-2"})
        period_actions = [
            action
            for action in changed.json()["actions"]
            if action["type"] in {"close_period", "open_period"}
        ]
        self.assertEqual(
            [action["result"] for action in period_actions],
            [
                {"saved_cents": 140000},
                {"fixed_budget_cents": 20000, "pool_cents": 140000},
            ],
        )

    def test_transaction_cursor_pagination(self):
        self.start()
        for index, note in enumerate(("meal alpha", "meal beta", "meal gamma", "other")):
            self.clock.now = START + (index + 1) * 10
            self.assertEqual(
                self.record_expense(f"page-{index}", note).status_code, 200
            )

        first = self.client.get("/transactions", params={"q": "meal", "limit": 2})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(
            [item["note"] for item in first.json()["items"]],
            ["meal gamma", "meal beta"],
        )
        cursor = first.json()["next_before_seq"]
        self.assertIsNotNone(cursor)

        second = self.client.get(
            "/transactions",
            params={"q": "meal", "limit": 2, "before_seq": cursor},
        )
        self.assertEqual(
            [item["note"] for item in second.json()["items"]], ["meal alpha"]
        )
        self.assertIsNone(second.json()["next_before_seq"])

    def test_transaction_filters_and_literal_note_search(self):
        self.start()
        self.clock.now = START + 10
        self.record_expense("search-alpha", "meal 100% actual")
        self.clock.now = START + 20
        self.record_expense("search-beta", "meal beta")
        self.clock.now = START + 30
        self.record_expense("search-gamma", "meal gamma")
        self.clock.now = START + 40
        self.record_expense("search-percent", "100 plain")
        allocated = self.client.post(
            "/travel/allocate",
            json={
                "entry_id": "entity-search",
                "amount_cents": 1000,
                "note": "entity trip",
            },
        )
        self.assertEqual(allocated.status_code, 200)

        ranged = self.client.get(
            "/transactions",
            params={"q": "meal", "from_at": START + 20, "to_at": START + 40},
        )
        self.assertEqual(
            [item["note"] for item in ranged.json()["items"]],
            ["meal gamma", "meal beta"],
        )
        literal = self.client.get("/transactions", params={"q": "%"})
        self.assertEqual(
            [item["note"] for item in literal.json()["items"]],
            ["meal 100% actual"],
        )
        entity = self.client.get(
            "/transactions", params={"entity_id": "travel:entity-search"}
        )
        self.assertEqual(len(entity.json()["items"]), 1)
        self.assertEqual(entity.json()["items"][0]["event_type"], "travel_allocate")

    def test_transaction_rejects_invalid_time_range(self):
        response = self.client.get(
            "/transactions", params={"from_at": START + 1, "to_at": START + 1}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "INVALID_QUERY")

    def test_normal_expense_reverse_restores_pool_and_current_stats(self):
        self.start()
        self.record_expense("reverse-target", "wrong meal", 1000)
        original = self.client.get(
            "/transactions", params={"q": "wrong meal"}
        ).json()["items"][0]

        response = self.client.post(
            f"/transactions/{original['seq']}/reverse",
            json={"entry_id": "reverse-1", "reason": "duplicate entry"},
        )
        self.assertEqual(response.status_code, 200)
        state = response.json()["state"]
        self.assertEqual(state["net_assets_cents"], 880000)
        self.assertEqual(state["pool_cents"], 140000)
        self.assertEqual(state["savings_cents"], 0)
        self.assertEqual(state["period_stats"]["food_cents"], 0)
        self.assertEqual(state["week"]["food_cents"], 0)
        self.assertEqual(state["week"]["pool_spent_cents"], 0)
        self.assertEqual(state["week"]["pacing_delta_cents"], 35000)
        self.assertTrue(state["corrections"][str(original["seq"])]["reversed"])
        self.assertTrue(self.client.get("/replay/verify").json()["ok"])

        retry = self.client.post(
            f"/transactions/{original['seq']}/reverse",
            json={"entry_id": "reverse-1", "reason": "duplicate entry"},
        )
        self.assertEqual(retry.json(), response.json())
        duplicate = self.client.post(
            f"/transactions/{original['seq']}/reverse",
            json={"entry_id": "reverse-2", "reason": "duplicate entry"},
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json()["error"]["code"], "ALREADY_REVERSED")
        refunded = self.client.post(
            f"/transactions/{original['seq']}/refund",
            json={"entry_id": "refund-after-reverse", "amount_cents": 1, "reason": "refund"},
        )
        self.assertEqual(refunded.status_code, 409)
        self.assertEqual(refunded.json()["error"]["code"], "ALREADY_REVERSED")

    def test_partial_refunds_increase_savings_and_respect_original_amount(self):
        self.start()
        self.record_expense("refund-target", "merchant meal", 1000)
        original = self.client.get(
            "/transactions", params={"q": "merchant meal"}
        ).json()["items"][0]

        first = self.client.post(
            f"/transactions/{original['seq']}/refund",
            json={"entry_id": "refund-1", "amount_cents": 400, "reason": "partial refund"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["state"]["net_assets_cents"], 879400)
        self.assertEqual(first.json()["state"]["savings_cents"], 400)
        self.assertEqual(first.json()["state"]["pool_cents"], 139000)
        self.assertEqual(first.json()["state"]["period_stats"]["food_cents"], 1000)

        second = self.client.post(
            f"/transactions/{original['seq']}/refund",
            json={"entry_id": "refund-2", "amount_cents": 600, "reason": "remaining refund"},
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["state"]["net_assets_cents"], 880000)
        self.assertEqual(second.json()["state"]["savings_cents"], 1000)
        self.assertEqual(
            second.json()["state"]["corrections"][str(original["seq"])]["refunded_cents"],
            1000,
        )
        excess = self.client.post(
            f"/transactions/{original['seq']}/refund",
            json={"entry_id": "refund-3", "amount_cents": 1, "reason": "excess"},
        )
        self.assertEqual(excess.status_code, 409)
        self.assertEqual(excess.json()["error"]["code"], "REFUND_EXCEEDS_ORIGINAL")
        reverse = self.client.post(
            f"/transactions/{original['seq']}/reverse",
            json={"entry_id": "reverse-refunded", "reason": "wrong entry"},
        )
        self.assertEqual(reverse.status_code, 409)
        self.assertEqual(reverse.json()["error"]["code"], "TRANSACTION_REFUNDED")
        self.assertTrue(self.client.get("/replay/verify").json()["ok"])

    def test_correction_rejects_missing_and_unsupported_targets(self):
        self.start()
        missing = self.client.post(
            "/transactions/9999/reverse",
            json={"entry_id": "missing-reverse", "reason": "missing"},
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "TRANSACTION_NOT_FOUND")

        self.client.post(
            "/transactions",
            json={
                "entry_id": "unsupported-loan",
                "channel": "loan",
                "amount_cents": 50000,
                "category": "food",
                "note": "loan",
            },
        )
        loan = self.client.get(
            "/transactions", params={"entity_id": "loan:unsupported-loan"}
        ).json()["items"][0]
        unsupported = self.client.post(
            f"/transactions/{loan['seq']}/reverse",
            json={"entry_id": "unsupported-reverse", "reason": "wrong loan"},
        )
        self.assertEqual(unsupported.status_code, 409)
        self.assertEqual(unsupported.json()["error"]["code"], "UNSUPPORTED_CORRECTION")

        blank = self.client.post(
            "/adjustments/net-assets",
            json={"entry_id": "blank-reason", "amount_cents": 100, "reason": " "},
        )
        self.assertEqual(blank.status_code, 400)
        self.assertEqual(blank.json()["error"]["code"], "INVALID_REASON")

    def test_net_asset_adjustment_is_signed_and_separate_from_pool(self):
        self.start()
        increased = self.client.post(
            "/adjustments/net-assets",
            json={"entry_id": "adjust-up", "amount_cents": 5000, "reason": "cash found"},
        )
        self.assertEqual(increased.status_code, 200)
        self.assertEqual(increased.json()["state"]["net_assets_cents"], 885000)
        self.assertEqual(increased.json()["state"]["pool_cents"], 140000)
        self.assertEqual(increased.json()["state"]["savings_cents"], 0)

        decreased = self.client.post(
            "/adjustments/net-assets",
            json={"entry_id": "adjust-down", "amount_cents": -2000, "reason": "cash count"},
        )
        self.assertEqual(decreased.status_code, 200)
        self.assertEqual(decreased.json()["state"]["net_assets_cents"], 883000)
        zero = self.client.post(
            "/adjustments/net-assets",
            json={"entry_id": "adjust-zero", "amount_cents": 0, "reason": "no change"},
        )
        self.assertEqual(zero.status_code, 400)
        self.assertEqual(zero.json()["error"]["code"], "INVALID_AMOUNT")
        self.assertTrue(self.client.get("/replay/verify").json()["ok"])

    def test_cross_period_reverse_preserves_closed_period_statistics(self):
        self.start()
        self.record_expense("old-expense", "last period meal", 1000)
        original = self.client.get(
            "/transactions", params={"q": "last period meal"}
        ).json()["items"][0]
        self.clock.now = START + 28 * 86400
        aligned = self.client.post("/cron/check", json={"entry_id": "align-period-2"})
        before = aligned.json()["state"]
        self.assertEqual(before["current_period"], 2)

        response = self.client.post(
            f"/transactions/{original['seq']}/reverse",
            json={"entry_id": "reverse-old", "reason": "old entry was wrong"},
        )
        self.assertEqual(response.status_code, 200)
        state = response.json()["state"]
        self.assertEqual(state["net_assets_cents"], before["net_assets_cents"] + 1000)
        self.assertEqual(state["pool_cents"], before["pool_cents"] + 1000)
        self.assertEqual(state["savings_cents"], before["savings_cents"])
        self.assertEqual(state["period_stats"], {"food_cents": 0, "other_cents": 0, "loan_cents": 0})
        self.assertEqual(state["week"]["food_cents"], 0)
        self.assertEqual(state["week"]["pool_spent_cents"], 0)

    def test_previous_week_reverse_preserves_current_week_statistics(self):
        self.start()
        self.record_expense("previous-week-expense", "previous week", 1000)
        original = self.client.get(
            "/transactions", params={"q": "previous week"}
        ).json()["items"][0]
        self.clock.now = START + 7 * 86400
        self.assertEqual(
            self.client.post(
                "/cron/check", json={"entry_id": "open-previous-week-test"}
            ).status_code,
            200,
        )
        self.record_expense("current-week-expense", "current week", 200)

        response = self.client.post(
            f"/transactions/{original['seq']}/reverse",
            json={"entry_id": "reverse-previous-week", "reason": "wrong entry"},
        )
        self.assertEqual(response.status_code, 200)
        state = response.json()["state"]
        self.assertEqual(state["net_assets_cents"], 879800)
        self.assertEqual(state["pool_cents"], 139800)
        self.assertEqual(state["period_stats"]["food_cents"], 200)
        self.assertEqual(state["week"]["food_cents"], 200)
        self.assertEqual(state["week"]["pool_spent_cents"], 200)
        self.assertEqual(state["week"]["pacing_delta_cents"], 34800)
        self.assertTrue(self.client.get("/replay/verify").json()["ok"])

    def test_correction_idempotency_includes_original_sequence(self):
        self.start()
        self.record_expense("sequence-a", "sequence a", 100)
        self.record_expense("sequence-b", "sequence b", 200)
        items = self.client.get("/transactions", params={"q": "sequence"}).json()["items"]
        seq_a = next(item["seq"] for item in items if item["note"] == "sequence a")
        seq_b = next(item["seq"] for item in items if item["note"] == "sequence b")
        body = {"entry_id": "shared-correction-id", "reason": "wrong"}
        self.assertEqual(
            self.client.post(f"/transactions/{seq_a}/reverse", json=body).status_code,
            200,
        )
        conflict = self.client.post(f"/transactions/{seq_b}/reverse", json=body)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "IDEMPOTENCY_CONFLICT")

    def test_correction_idempotency_conflict_precedes_missing_target(self):
        self.start()
        self.record_expense("reverse-conflict-target", "reverse conflict", 100)
        self.record_expense("refund-conflict-target", "refund conflict", 100)
        items = self.client.get("/transactions", params={"q": "conflict"}).json()["items"]
        sequences = {item["note"]: item["seq"] for item in items}
        cases = [
            (
                "reverse",
                "reverse-conflict-target",
                {"entry_id": "reverse-conflict-id", "reason": "wrong"},
                "reverse conflict",
            ),
            (
                "refund",
                "refund-conflict-target",
                {"entry_id": "refund-conflict-id", "amount_cents": 1, "reason": "refund"},
                "refund conflict",
            ),
        ]
        for operation, _, body, note in cases:
            with self.subTest(operation=operation):
                original_seq = sequences[note]
                first = self.client.post(
                    f"/transactions/{original_seq}/{operation}", json=body
                )
                self.assertEqual(first.status_code, 200)
                conflict = self.client.post(
                    f"/transactions/999999/{operation}", json=body
                )
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(
                    conflict.json()["error"]["code"], "IDEMPOTENCY_CONFLICT"
                )

    def test_one_mutation_reads_clock_once(self):
        clock = SequenceClock([START - 100, START, START + 7 * 86400])
        client = TestClient(create_app(Path(self.tmp.name) / "sequence.db", clock))
        self.assertEqual(client.post("/init", json=self.init_body()).status_code, 200)

        response = client.post(
            "/transactions",
            json={
                "entry_id": "one-clock-read",
                "channel": "normal",
                "amount_cents": 100,
                "category": "food",
                "note": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(clock.calls, 2)
        latest = client.get("/transactions?limit=1").json()["items"][0]
        self.assertEqual(latest["occurred_at"], START)

    def test_validation_error_uses_stable_shape(self):
        self.start()
        response = self.client.post(
            "/transactions",
            json={
                "entry_id": "bad-amount",
                "channel": "normal",
                "amount_cents": 0,
                "category": "food",
                "note": "",
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_ERROR")
        self.assertEqual(
            response.json()["error"]["fields"][0]["field"], "amount_cents"
        )

    def test_request_models_reject_unknown_fields_and_numeric_strings(self):
        self.start()
        string_amount = self.client.post(
            "/transactions",
            json={
                "entry_id": "string-amount",
                "channel": "normal",
                "amount_cents": "100",
                "category": "food",
                "note": "",
            },
        )
        self.assertEqual(string_amount.status_code, 422)

        self.assertEqual(
            self.client.post(
                "/travel/allocate",
                json={"entry_id": "strict-trip", "amount_cents": 1000},
            ).status_code,
            200,
        )
        manual_settlement = self.client.post(
            "/travel/settle",
            json={
                "entry_id": "manual-settlement",
                "travel_id": "travel:strict-trip",
                "amount_cents": 500,
            },
        )
        self.assertEqual(manual_settlement.status_code, 422)
        self.assertEqual(
            manual_settlement.json()["error"]["fields"][0]["field"],
            "amount_cents",
        )
        state = self.client.get("/state").json()
        self.assertEqual(state["travels"]["travel:strict-trip"]["status"], "open")


if __name__ == "__main__":
    unittest.main()
