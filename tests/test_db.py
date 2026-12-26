import tempfile
import unittest
from pathlib import Path

from ledger.config import DomainError
from ledger.db import LedgerDB
from tests.test_domain import INIT


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LedgerDB(Path(self.tmp.name) / "ledger.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_retry_returns_same_receipt_and_conflict_is_rejected(self):
        request = INIT["payload"]
        first = self.db.mutate("init-1", request, lambda state: INIT)
        second = self.db.mutate("init-1", request, lambda state: INIT)

        self.assertEqual(first, second)
        self.assertEqual(len(self.db.events()), 1)
        with self.assertRaises(DomainError) as caught:
            self.db.mutate(
                "init-1",
                {**request, "opening_balance_cents": 1},
                lambda state: INIT,
            )
        self.assertEqual(caught.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_snapshot_matches_full_replay_and_tampering_fails(self):
        self.db.mutate("init-1", INIT["payload"], lambda state: INIT)
        self.assertTrue(self.db.verify()["ok"])

        with self.db.connect() as conn:
            conn.execute(
                "UPDATE transactions SET payload_json = "
                "json_set(payload_json, '$.opening_balance_cents', 1) "
                "WHERE entry_id = 'init-1'"
            )
        self.assertFalse(self.db.verify()["ok"])


    def test_verify_detects_snapshot_json_tampering(self):
        self.db.mutate("init-1", INIT["payload"], lambda state: INIT)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE snapshots SET state_json = "
                "json_set(state_json, '$.net_assets_cents', 1)"
            )
        self.assertFalse(self.db.verify()["ok"])

    def test_verify_rejects_malformed_snapshot_json(self):
        self.db.mutate("init-1", INIT["payload"], lambda state: INIT)
        with self.db.connect() as conn:
            conn.execute("UPDATE snapshots SET state_json = 'not-json'")
        self.assertFalse(self.db.verify()["ok"])

    def test_verify_requires_snapshot_to_cover_latest_event(self):
        self.db.mutate("init-1", INIT["payload"], lambda state: INIT)
        cron = {"event_type": "cron", "occurred_at": 101, "payload": {"actions": []}}
        self.db.mutate("cron-1", {}, lambda state: cron)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM snapshots WHERE last_event_seq = 2")
        self.assertFalse(self.db.verify()["ok"])


if __name__ == "__main__":
    unittest.main()
