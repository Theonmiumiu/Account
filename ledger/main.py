import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ledger.config import DomainError
from ledger.db import LedgerDB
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
)


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InitRequest(StrictRequest):
    entry_id: str = Field(min_length=1)
    opening_balance_cents: StrictInt
    period_start_at: StrictInt
    timezone: str
    config: dict[str, StrictInt] = Field(default_factory=dict)


class TransactionRequest(StrictRequest):
    entry_id: str = Field(min_length=1)
    channel: Literal["normal", "travel", "loan"]
    amount_cents: StrictInt = Field(gt=0)
    category: Literal["food", "other"]
    note: str = ""
    travel_id: str | None = None


class EntryRequest(StrictRequest):
    entry_id: str = Field(min_length=1)


class TravelAllocateRequest(EntryRequest):
    amount_cents: StrictInt = Field(gt=0)
    note: str = ""


class TravelSettleRequest(EntryRequest):
    travel_id: str = Field(min_length=1)


class ConfigRequest(EntryRequest):
    changes: dict[str, StrictInt]


class CorrectionRequest(EntryRequest):
    reason: str = Field(min_length=1)


class RefundRequest(CorrectionRequest):
    amount_cents: StrictInt = Field(gt=0)


class NetAssetAdjustmentRequest(EntryRequest):
    amount_cents: StrictInt
    reason: str = Field(min_length=1)


def system_clock() -> int:
    return int(time.time())


def create_app(
    db_path: str | Path,
    clock: Callable[[], int] = system_clock,
) -> FastAPI:
    app = FastAPI(title="Local Ledger")
    db = LedgerDB(db_path)

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        fields = [
            {
                "field": ".".join(str(part) for part in error["loc"][1:]),
                "type": error["type"],
                "message": error["msg"],
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "request validation failed",
                    "fields": fields,
                }
            },
        )

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "internal server error",
                }
            },
        )

    def mutate_aligned(
        entry_id: str,
        data: dict,
        builder: Callable[[dict, int], dict],
    ):
        def build(state: dict) -> dict:
            now = clock()
            actions = []
            if state["initialized"]:
                aligned = build_cron_event(state, now)
                actions = aligned["payload"]["actions"]
                state = apply_event(state, aligned)
            event = builder(state, now)
            if actions:
                event.setdefault("payload", {})["pre_actions"] = actions
            return event

        return db.mutate(entry_id, data, build)

    def require_transaction(seq: int) -> dict:
        original = db.event(seq)
        if original is None:
            raise DomainError("TRANSACTION_NOT_FOUND", "transaction not found", 404)
        return original

    @app.post("/init")
    def init(body: InitRequest):
        data = body.model_dump()

        def build(state: dict) -> dict:
            if state["initialized"]:
                raise DomainError(
                    "ALREADY_INITIALIZED", "ledger is already initialized", 409
                )
            return build_init_event(data, clock())

        return db.mutate(body.entry_id, data, build)

    @app.post("/transactions")
    def transaction(body: TransactionRequest):
        data = body.model_dump()
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_transaction_event(state, data, now),
        )

    @app.post("/transactions/{seq}/reverse")
    def transaction_reverse(seq: int, body: CorrectionRequest):
        data = {**body.model_dump(), "original_seq": seq}
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_transaction_reverse_event(
                state, require_transaction(seq), data, now
            ),
        )

    @app.post("/transactions/{seq}/refund")
    def transaction_refund(seq: int, body: RefundRequest):
        data = {**body.model_dump(), "original_seq": seq}
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_transaction_refund_event(
                state, require_transaction(seq), data, now
            ),
        )

    @app.post("/adjustments/net-assets")
    def net_asset_adjustment(body: NetAssetAdjustmentRequest):
        data = body.model_dump()
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_net_asset_adjustment_event(state, data, now),
        )

    @app.post("/travel/allocate")
    def travel_allocate(body: TravelAllocateRequest):
        data = body.model_dump()
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_travel_allocation_event(state, data, now),
        )

    @app.post("/travel/settle")
    def travel_settle(body: TravelSettleRequest):
        data = body.model_dump()
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_travel_settlement_event(
                state, body.travel_id, now
            ),
        )

    @app.post("/cron/check")
    def cron(body: EntryRequest):
        data = body.model_dump()
        return db.mutate(
            body.entry_id,
            data,
            lambda state: build_cron_event(state, clock()),
        )

    @app.put("/config")
    def config(body: ConfigRequest):
        data = body.model_dump()
        return mutate_aligned(
            body.entry_id,
            data,
            lambda state, now: build_config_event(state, body.changes, now),
        )

    @app.get("/state")
    def state():
        return db.state()

    @app.get("/transactions")
    def transactions(
        limit: int = Query(default=20, ge=1, le=100),
        before_seq: int | None = Query(default=None, ge=1),
        q: str | None = Query(default=None, min_length=1, max_length=100),
        entity_id: str | None = Query(default=None, min_length=1),
        from_at: int | None = Query(default=None),
        to_at: int | None = Query(default=None),
    ):
        if from_at is not None and to_at is not None and from_at >= to_at:
            raise DomainError("INVALID_QUERY", "from_at must be before to_at", 400)
        return db.search(limit, before_seq, q, entity_id, from_at, to_at)

    @app.get("/periods/current/stats")
    def period_stats():
        state = db.state()
        period = state["current_period"]
        if period == 0:
            raise DomainError("NO_CURRENT_PERIOD", "no active period", 409)
        expected = state["period_configs"][str(period)]
        actual = state["period_stats"]
        return {
            "period": period,
            "food": {
                "actual_cents": actual["food_cents"],
                "expected_cents": expected["food_budget"],
                "deviation_cents": actual["food_cents"] - expected["food_budget"],
            },
            "other": {
                "actual_cents": actual["other_cents"],
                "expected_cents": expected["other_budget"],
                "deviation_cents": actual["other_cents"] - expected["other_budget"],
            },
            "loan_cents": actual["loan_cents"],
        }

    @app.get("/replay/verify")
    def verify():
        result = db.verify()
        if not result["ok"]:
            raise DomainError(
                "REPLAY_MISMATCH", "snapshot does not match full replay", 500
            )
        return result

    return app


app = create_app(os.environ.get("LEDGER_DB_PATH", "ledger.db"))
