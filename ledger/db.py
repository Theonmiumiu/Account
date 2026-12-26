import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from ledger.config import DomainError, canonical_json, request_hash
from ledger.domain import apply_event
from ledger.replay import replay, state_hash


SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at INTEGER NOT NULL,
    amount_cents INTEGER,
    channel TEXT,
    category TEXT,
    entity_id TEXT,
    note TEXT,
    payload_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    last_event_seq INTEGER NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    state_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _decode(row: sqlite3.Row) -> dict:
    return {
        "seq": row["seq"],
        "entry_id": row["entry_id"],
        "event_type": row["event_type"],
        "occurred_at": row["occurred_at"],
        "amount_cents": row["amount_cents"],
        "channel": row["channel"],
        "category": row["category"],
        "entity_id": row["entity_id"],
        "note": row["note"],
        "payload": json.loads(row["payload_json"]),
    }


class LedgerDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _state(self, conn: sqlite3.Connection) -> dict:
        latest = conn.execute("SELECT MAX(seq) AS seq FROM transactions").fetchone()["seq"] or 0
        snapshot = conn.execute(
            "SELECT * FROM snapshots ORDER BY last_event_seq DESC LIMIT 1"
        ).fetchone()
        if snapshot and snapshot["last_event_seq"] == latest:
            return json.loads(snapshot["state_json"])
        rows = conn.execute("SELECT * FROM transactions ORDER BY seq").fetchall()
        return replay([_decode(row) for row in rows])

    def mutate(
        self,
        entry_id: str,
        request: dict,
        builder: Callable[[dict], dict],
    ) -> dict:
        digest = request_hash(request)
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM transactions WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            if existing:
                if existing["request_hash"] != digest:
                    raise DomainError(
                        "IDEMPOTENCY_CONFLICT",
                        "entry_id was used for another request",
                        409,
                    )
                receipt = json.loads(existing["receipt_json"])
                conn.execute("COMMIT")
                return receipt

            state = self._state(conn)
            event = builder(state)
            new_state = apply_event(state, event)
            payload = event.get("payload", {})
            receipt = {
                "entry_id": entry_id,
                "state": new_state,
                "actions": [
                    *payload.get("pre_actions", []),
                    *payload.get("actions", []),
                ],
            }
            cursor = conn.execute(
                """
                INSERT INTO transactions (
                    entry_id, request_hash, event_type, occurred_at,
                    amount_cents, channel, category, entity_id, note,
                    payload_json, receipt_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    digest,
                    event["event_type"],
                    event["occurred_at"],
                    event.get("amount_cents"),
                    event.get("channel"),
                    event.get("category"),
                    event.get("entity_id"),
                    event.get("note"),
                    canonical_json(payload),
                    canonical_json(receipt),
                ),
            )
            encoded = canonical_json(new_state)
            conn.execute(
                "INSERT INTO snapshots (last_event_seq, created_at, state_json, state_hash) "
                "VALUES (?, ?, ?, ?)",
                (cursor.lastrowid, int(time.time()), encoded, state_hash(new_state)),
            )
            if new_state["initialized"]:
                conn.executemany(
                    "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
                    [(key, str(value)) for key, value in new_state["config"].items()],
                )
            conn.execute("COMMIT")
            return receipt
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def events(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM transactions ORDER BY seq").fetchall()
            return [_decode(row) for row in rows]

    def event(self, seq: int) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM transactions WHERE seq = ?", (seq,)
            ).fetchone()
            return _decode(row) if row else None

    def search(
        self,
        limit: int,
        before_seq: int | None,
        q: str | None,
        entity_id: str | None,
        from_at: int | None,
        to_at: int | None,
    ) -> dict:
        clauses = []
        values = []
        if before_seq is not None:
            clauses.append("seq < ?")
            values.append(before_seq)
        if q is not None:
            clauses.append("instr(COALESCE(note, ''), ?) > 0")
            values.append(q)
        if entity_id is not None:
            clauses.append("entity_id = ?")
            values.append(entity_id)
        if from_at is not None:
            clauses.append("occurred_at >= ?")
            values.append(from_at)
        if to_at is not None:
            clauses.append("occurred_at < ?")
            values.append(to_at)

        sql = "SELECT * FROM transactions"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq DESC LIMIT ?"
        values.append(limit + 1)

        with self.connect() as conn:
            rows = conn.execute(sql, values).fetchall()
        items = [_decode(row) for row in rows[:limit]]
        return {
            "items": items,
            "next_before_seq": items[-1]["seq"] if len(rows) > limit else None,
        }

    def state(self) -> dict:
        with self.connect() as conn:
            return self._state(conn)

    def verify(self) -> dict:
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            snapshot = conn.execute(
                "SELECT * FROM snapshots ORDER BY last_event_seq DESC LIMIT 1"
            ).fetchone()
            rows = conn.execute("SELECT * FROM transactions ORDER BY seq").fetchall()
            conn.execute("COMMIT")
        finally:
            conn.close()

        rebuilt = replay([_decode(row) for row in rows])
        expected = state_hash(rebuilt)
        actual = snapshot["state_hash"] if snapshot else expected
        latest = rows[-1]["seq"] if rows else 0
        if not rows:
            ok = snapshot is None
        elif not snapshot or snapshot["last_event_seq"] != latest:
            ok = False
        else:
            try:
                decoded = json.loads(snapshot["state_json"])
            except (json.JSONDecodeError, TypeError):
                ok = False
            else:
                decoded_hash = state_hash(decoded)
                ok = actual == decoded_hash == expected
        return {
            "ok": ok,
            "last_event_seq": latest,
            "expected_hash": expected,
            "actual_hash": actual,
        }
