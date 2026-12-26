import copy
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from ledger.config import DomainError
from ledger.domain import (
    apply_event,
    build_config_event,
    build_cron_event,
    build_init_event,
    build_net_asset_adjustment_event,
    build_transaction_event,
    build_transaction_refund_event,
    build_transaction_reverse_event,
    build_travel_allocation_event,
    build_travel_settlement_event,
    empty_state,
)
from ledger.replay import replay, state_hash, verify_snapshot


INIT = {
    "event_type": "init",
    "occurred_at": 100,
    "payload": {
        "opening_balance_cents": 900000,
        "period_start_at": 1000,
        "timezone": "Asia/Shanghai",
        "config": {},
    },
}


class ReplayTests(unittest.TestCase):
    def test_opening_and_config_events_replay_without_mutating_input(self):
        original = empty_state()
        opened = apply_event(original, INIT)
        config_event = {
            "event_type": "config",
            "occurred_at": 101,
            "payload": {"changes": {"loan_cap": 60000}},
        }
        changed = apply_event(opened, config_event)

        self.assertEqual(opened["net_assets_cents"], 900000)
        self.assertEqual(changed["config"]["loan_cap"], 60000)
        self.assertFalse(original["initialized"])
        self.assertTrue(verify_snapshot([INIT], opened))
        self.assertEqual(state_hash(changed), state_hash(replay([INIT, config_event])))

    def test_tampering_is_detected(self):
        snapshot = replay([INIT])
        self.assertFalse(verify_snapshot([], snapshot))


START = int(
    datetime(2026, 12, 26, 15, 30, 45, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
)


class TimeModelTests(unittest.TestCase):
    def request(self, start=START, timezone="Asia/Shanghai"):
        return {
            "opening_balance_cents": 900000,
            "period_start_at": start,
            "timezone": timezone,
            "config": {},
        }

    def test_init_accepts_arbitrary_time_equal_to_now(self):
        event = build_init_event(self.request(), START)
        state = apply_event(empty_state(), event)
        self.assertEqual(state["period_start_at"], START)

    def test_init_accepts_past_start_and_catches_up(self):
        now = START + 123
        state = apply_event(empty_state(), build_init_event(self.request(), now))
        state = apply_event(state, build_cron_event(state, now))
        self.assertEqual(state["current_week"], 1)
        self.assertEqual(state["current_period"], 1)

    def test_week_boundary_is_fixed_168_hours_across_dst(self):
        start = int(
            datetime(
                2026, 10, 25, 15, 30, 45, tzinfo=ZoneInfo("America/New_York")
            ).timestamp()
        )
        event = {
            "event_type": "init",
            "occurred_at": start,
            "payload": self.request(start, "America/New_York"),
        }
        state = apply_event(empty_state(), event)
        state = apply_event(state, build_cron_event(state, start + 7 * 86400))
        self.assertEqual(state["current_week"], 2)


class BudgetTests(unittest.TestCase):
    def initialized(self):
        return apply_event(
            empty_state(),
            build_init_event(
                {
                    "opening_balance_cents": 900000,
                    "period_start_at": START,
                    "timezone": "Asia/Shanghai",
                    "config": {},
                },
                START - 1,
            ),
        )

    def open_state(self):
        state = self.initialized()
        return apply_event(state, build_cron_event(state, START))

    def test_start_opens_period_and_deducts_fixed_budget(self):
        initial = self.initialized()
        state = apply_event(initial, build_cron_event(initial, START))

        self.assertEqual(state["current_period"], 1)
        self.assertEqual(state["current_week"], 1)
        self.assertEqual(state["pool_cents"], 140000)
        self.assertEqual(state["net_assets_cents"], 880000)

    def test_normal_expense_uses_pool_and_period_close_saves_remainder(self):
        state = self.open_state()
        expense = build_transaction_event(
            state,
            {"channel": "normal", "amount_cents": 10001, "category": "food", "note": "meal"},
            START + 60,
        )
        state = apply_event(state, expense)

        self.assertEqual(state["pool_cents"], 129999)
        self.assertEqual(state["week"]["reference_cents"], 35000)
        self.assertEqual(state["week"]["pacing_delta_cents"], 24999)

        later = apply_event(state, build_cron_event(state, START + 28 * 86400))
        self.assertEqual(later["savings_cents"], 129999)
        self.assertEqual(later["pool_cents"], 140000)
        self.assertEqual(later["net_assets_cents"], 849999)

    def test_pool_is_a_hard_limit(self):
        state = self.open_state()
        with self.assertRaises(DomainError) as caught:
            build_transaction_event(
                state,
                {"channel": "normal", "amount_cents": 140001, "category": "other", "note": ""},
                START,
            )
        self.assertEqual(caught.exception.code, "INSUFFICIENT_POOL")

    def test_budget_config_change_applies_to_next_period(self):
        state = self.open_state()
        state = apply_event(
            state,
            build_config_event(
                state,
                {"period_budget": 200000, "fixed_budget": 10000},
                START + 1,
            ),
        )
        self.assertEqual(state["pool_cents"], 140000)

        state = apply_event(state, build_cron_event(state, START + 28 * 86400))
        self.assertEqual(state["savings_cents"], 140000)
        self.assertEqual(state["pool_cents"], 190000)
        self.assertEqual(state["period_configs"]["2"]["period_budget"], 200000)


class CorrectionReplayTests(unittest.TestCase):
    def events(self, channel="normal"):
        init = build_init_event(
            {
                "opening_balance_cents": 900000,
                "period_start_at": START,
                "timezone": "Asia/Shanghai",
                "config": {},
            },
            START - 1,
        )
        init["seq"] = 1
        state = apply_event(empty_state(), init)
        opened = build_cron_event(state, START)
        opened["seq"] = 2
        state = apply_event(state, opened)
        original = build_transaction_event(
            state,
            {
                "entry_id": "correction-original",
                "channel": channel,
                "amount_cents": 1000,
                "category": "food",
                "note": "meal",
            },
            START + 1,
        )
        original["seq"] = 3
        return [init, opened, original]

    def correction(self, kind="refund"):
        events = self.events()
        state = replay(events)
        builders = {
            "reverse": (
                build_transaction_reverse_event,
                {"reason": "wrong entry"},
            ),
            "refund": (
                build_transaction_refund_event,
                {"amount_cents": 100, "reason": "merchant refund"},
            ),
        }
        builder, request = builders[kind]
        event = builder(state, events[-1], request, START + 2)
        event["seq"] = 4
        return events, event

    def adjustment(self):
        events = self.events()
        state = replay(events)
        event = build_net_asset_adjustment_event(
            state, {"amount_cents": 100, "reason": "cash count"}, START + 2
        )
        event["seq"] = 4
        return events, event

    def test_replay_requires_an_earlier_normal_transaction(self):
        for target, original_channel in ((9999, "normal"), (1, "normal"), (3, "loan")):
            with self.subTest(target=target, original_channel=original_channel):
                events, correction = self.correction()
                if original_channel == "loan":
                    events = self.events("loan")
                    correction["entity_id"] = events[-1]["entity_id"]
                correction["payload"]["original_seq"] = target
                with self.assertRaises(DomainError) as caught:
                    replay([*events, correction])
                self.assertEqual(caught.exception.code, "REPLAY_MISMATCH")

    def test_replay_checks_original_correction_details(self):
        mutations = (
            ("channel", "loan"),
            ("category", "other"),
            ("original_amount_cents", 999),
            ("original_occurred_at", START + 2),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                events, correction = self.correction()
                changed = copy.deepcopy(correction)
                if field.startswith("original_"):
                    changed["payload"][field] = value
                else:
                    changed[field] = value
                with self.assertRaises(DomainError) as caught:
                    replay([*events, changed])
                self.assertEqual(caught.exception.code, "REPLAY_MISMATCH")

    def test_replay_rejects_invalid_correction_amounts(self):
        events, refund = self.correction()
        state = replay(events)
        for amount in (0, -1):
            with self.subTest(kind="refund", amount=amount):
                changed = copy.deepcopy(refund)
                changed["amount_cents"] = amount
                with self.assertRaises(DomainError) as caught:
                    apply_event(state, changed)
                self.assertEqual(caught.exception.code, "INVALID_AMOUNT")

        events, adjustment = self.adjustment()
        adjustment["amount_cents"] = 0
        with self.assertRaises(DomainError) as caught:
            apply_event(replay(events), adjustment)
        self.assertEqual(caught.exception.code, "INVALID_AMOUNT")

    def test_replay_rejects_blank_correction_reasons(self):
        corrections = [self.correction("reverse"), self.correction("refund"), self.adjustment()]
        for events, correction in corrections:
            with self.subTest(kind=correction["event_type"]):
                correction["payload"]["reason"] = " "
                correction["note"] = " "
                with self.assertRaises(DomainError) as caught:
                    apply_event(replay(events), correction)
                self.assertEqual(caught.exception.code, "INVALID_REASON")

    def test_new_accounting_events_require_initialized_state(self):
        _, refund = self.correction()
        _, adjustment = self.adjustment()
        for event in (refund, adjustment):
            with self.subTest(kind=event["event_type"]):
                with self.assertRaises(DomainError) as caught:
                    apply_event(empty_state(), event)
                self.assertEqual(caught.exception.code, "NOT_INITIALIZED")


class LoanTests(unittest.TestCase):
    def open_state(self):
        return BudgetTests().open_state()

    def loan(self, state, entry_id="loan-request-1", amount=50000):
        return build_transaction_event(
            state,
            {
                "entry_id": entry_id,
                "channel": "loan",
                "amount_cents": amount,
                "category": "food",
                "note": "dinner",
            },
            START + 60,
        )

    def test_interest_and_first_repayment(self):
        state = self.open_state()
        state = apply_event(state, self.loan(state))
        self.assertEqual(state["net_assets_cents"], 830000)

        state = apply_event(state, build_cron_event(state, START + 7 * 86400))
        loan = state["loans"]["loan:loan-request-1"]
        self.assertEqual(loan["principal_remaining_cents"], 37500)
        self.assertEqual(state["savings_cents"], 2500)
        self.assertEqual(state["pool_cents"], 125000)
        self.assertEqual(state["net_assets_cents"], 830000)

    def test_deferral_accumulates_due_installments_and_one_penalty_per_week(self):
        state = self.open_state()
        state = apply_event(state, self.loan(state))
        state["pool_cents"] = 0

        state = apply_event(state, build_cron_event(state, START + 7 * 86400))
        loan = state["loans"]["loan:loan-request-1"]
        self.assertEqual(loan["unpaid_penalty_cents"], 1000)
        self.assertEqual(state["pool_cents"], 0)

        state["pool_cents"] = 31000
        state = apply_event(state, build_cron_event(state, START + 14 * 86400))
        loan = state["loans"]["loan:loan-request-1"]
        self.assertEqual(loan["principal_remaining_cents"], 25000)
        self.assertEqual(state["savings_cents"], 6000)
        self.assertEqual(state["pool_cents"], 0)

    def test_zero_cent_installments_are_paid_without_penalty(self):
        state = self.open_state()
        state = apply_event(state, self.loan(state, "one-cent-loan", 1))
        state["pool_cents"] = 0

        state = apply_event(state, build_cron_event(state, START + 7 * 86400))
        loan = state["loans"]["loan:one-cent-loan"]
        self.assertEqual(loan["principal_schedule"], [0, 0, 0, 1])
        self.assertEqual(loan["next_installment"], 1)
        self.assertEqual(loan["unpaid_penalty_cents"], 0)
        self.assertEqual(loan["principal_remaining_cents"], 1)

    def test_recorded_action_result_tampering_is_rejected(self):
        state = self.open_state()
        state = apply_event(state, self.loan(state))
        cron = build_cron_event(state, START + 7 * 86400)
        aligned = apply_event(state, cron)
        transaction = build_transaction_event(
            aligned,
            {
                "channel": "normal",
                "amount_cents": 100,
                "category": "food",
                "note": "after due",
            },
            START + 7 * 86400,
        )
        transaction["payload"]["pre_actions"] = cron["payload"]["actions"]
        for event in (cron, transaction):
            with self.subTest(kind=event["event_type"]):
                changed = copy.deepcopy(event)
                actions = (
                    changed["payload"]["pre_actions"]
                    if "pre_actions" in changed["payload"]
                    else changed["payload"]["actions"]
                )
                loan_action = next(
                    action for action in actions if action["type"] == "loan_due"
                )
                loan_action["result"]["paid_cents"] += 1
                with self.assertRaises(DomainError) as caught:
                    apply_event(state, changed)
                self.assertEqual(caught.exception.code, "REPLAY_MISMATCH")

    def test_cap_uses_only_unpaid_principal(self):
        state = self.open_state()
        state = apply_event(state, self.loan(state))
        with self.assertRaises(DomainError) as caught:
            self.loan(state, "loan-request-2")
        self.assertEqual(caught.exception.code, "LOAN_CAP_EXCEEDED")

        state = apply_event(state, build_cron_event(state, START + 7 * 86400))
        state = apply_event(state, self.loan(state, "loan-request-3", 12500))
        self.assertEqual(
            state["loans"]["loan:loan-request-3"]["principal_remaining_cents"],
            12500,
        )


class TravelTests(unittest.TestCase):
    def open_state(self):
        return BudgetTests().open_state()

    def allocate(self, state, entry_id="trip-a", amount=30000):
        return build_travel_allocation_event(
            state,
            {"entry_id": entry_id, "amount_cents": amount, "note": "trip"},
            START,
        )

    def spend(self, state, travel_id="travel:trip-a", amount=12000):
        return build_transaction_event(
            state,
            {
                "channel": "travel",
                "travel_id": travel_id,
                "amount_cents": amount,
                "category": "other",
                "note": "train",
            },
            START + 1,
        )

    def test_expenses_do_not_change_assets_and_settlement_refunds(self):
        state = self.open_state()
        state = apply_event(state, self.allocate(state))
        self.assertEqual(state["net_assets_cents"], 850000)

        state = apply_event(state, self.spend(state))
        self.assertEqual(state["net_assets_cents"], 850000)
        self.assertEqual(state["pool_cents"], 140000)

        state = apply_event(
            state,
            build_travel_settlement_event(state, "travel:trip-a", START + 2),
        )
        self.assertEqual(state["net_assets_cents"], 868000)
        self.assertEqual(state["travels"]["travel:trip-a"]["pending_cents"], 0)
        with self.assertRaises(DomainError):
            build_travel_settlement_event(state, "travel:trip-a", START + 3)

    def test_settlement_can_charge_excess(self):
        state = self.open_state()
        state = apply_event(state, self.allocate(state, "trip-b", 1000))
        state = apply_event(state, self.spend(state, "travel:trip-b", 1500))
        state = apply_event(
            state,
            build_travel_settlement_event(state, "travel:trip-b", START + 1),
        )
        self.assertEqual(state["net_assets_cents"], 878500)

    def test_parallel_travels_are_independent(self):
        state = self.open_state()
        state = apply_event(state, self.allocate(state, "trip-a", 3000))
        state = apply_event(state, self.allocate(state, "trip-b", 5000))
        state = apply_event(state, self.spend(state, "travel:trip-a", 1000))
        state = apply_event(
            state,
            build_travel_settlement_event(state, "travel:trip-a", START + 2),
        )
        self.assertEqual(state["travels"]["travel:trip-a"]["status"], "settled")
        self.assertEqual(state["travels"]["travel:trip-b"]["pending_cents"], 5000)


if __name__ == "__main__":
    unittest.main()
