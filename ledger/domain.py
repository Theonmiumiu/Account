import copy
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ledger.config import DEFAULT_CONFIG, DomainError, validate_config


WEEK_SECONDS = 7 * 86400


def empty_state() -> dict:
    return {
        "initialized": False,
        "opening_balance_cents": 0,
        "period_start_at": None,
        "timezone": None,
        "config": dict(DEFAULT_CONFIG),
        "period_configs": {},
        "net_assets_cents": 0,
        "savings_cents": 0,
        "pool_cents": 0,
        "current_week": 0,
        "current_period": 0,
        "next_loan_order": 0,
        "loans": {},
        "travels": {},
        "week": {
            "food_cents": 0,
            "other_cents": 0,
            "pool_spent_cents": 0,
            "reference_cents": 0,
            "pacing_delta_cents": 0,
        },
        "period_stats": {"food_cents": 0, "other_cents": 0, "loan_cents": 0},
    }


def apply_event(state: dict, event: dict) -> dict:
    result = copy.deepcopy(state)
    kind = event["event_type"]
    payload = event.get("payload", {})
    for action in payload.get("pre_actions", []):
        _apply_recorded_action(result, action)

    if kind == "init":
        if result["initialized"]:
            raise DomainError("ALREADY_INITIALIZED", "ledger is already initialized", 409)
        config = dict(DEFAULT_CONFIG)
        changes = payload.get("config", {})
        if changes:
            config.update(validate_config(changes))
        result.update(
            {
                "initialized": True,
                "opening_balance_cents": payload["opening_balance_cents"],
                "net_assets_cents": payload["opening_balance_cents"],
                "period_start_at": payload["period_start_at"],
                "timezone": payload["timezone"],
                "config": config,
            }
        )
    elif kind == "config":
        _require_initialized(result)
        result["config"].update(validate_config(payload["changes"]))
    elif kind == "cron":
        _require_initialized(result)
        for action in payload.get("actions", []):
            _apply_recorded_action(result, action)
    elif kind == "transaction":
        _apply_transaction(result, event)
    elif kind == "transaction_reverse":
        _apply_transaction_reverse(result, event)
    elif kind == "transaction_refund":
        _apply_transaction_refund(result, event)
    elif kind == "net_asset_adjustment":
        _apply_net_asset_adjustment(result, event)
    elif kind == "travel_allocate":
        result["net_assets_cents"] -= event["amount_cents"]
        result["travels"][event["entity_id"]] = {
            "allocation_cents": event["amount_cents"],
            "spent_cents": 0,
            "pending_cents": event["amount_cents"],
            "status": "open",
        }
    elif kind == "travel_settle":
        travel = result["travels"].get(event["entity_id"])
        if not travel:
            raise DomainError("TRAVEL_NOT_FOUND", "travel not found", 404)
        if travel["status"] != "open":
            raise DomainError("TRAVEL_CLOSED", "travel is already settled", 409)
        result["net_assets_cents"] += travel["allocation_cents"] - travel["spent_cents"]
        travel["pending_cents"] = 0
        travel["status"] = "settled"
    else:
        raise DomainError("UNKNOWN_EVENT", f"unsupported event: {kind}", 500)
    return result


def build_init_event(request: dict, now: int) -> dict:
    try:
        zone = ZoneInfo(request["timezone"])
        datetime.fromtimestamp(request["period_start_at"], zone)
    except (ZoneInfoNotFoundError, KeyError, TypeError, ValueError, OSError) as exc:
        raise DomainError("INVALID_INIT", "invalid timezone or period_start_at") from exc
    if type(request.get("opening_balance_cents")) is not int:
        raise DomainError("INVALID_INIT", "opening_balance_cents must be integer cents")
    changes = request.get("config", {})
    if changes:
        validate_config(changes)
    return {"event_type": "init", "occurred_at": now, "payload": dict(request)}


def build_config_event(state: dict, changes: dict, now: int) -> dict:
    _require_initialized(state)
    return {
        "event_type": "config",
        "occurred_at": now,
        "payload": {"changes": validate_config(changes)},
    }


def build_cron_event(state: dict, now: int) -> dict:
    _require_initialized(state)
    actions = []
    preview = copy.deepcopy(state)
    if now >= state["period_start_at"]:
        week = state["current_week"] + 1
        while _week_boundary(state, week) <= now:
            if week == 1:
                boundary_actions = [
                    _action("open_period", week, 1, _week_boundary(state, week))
                ]
            elif (week - 1) % 4 == 0:
                old_period = (week - 2) // 4 + 1
                boundary_actions = [
                    _action("close_period", week, old_period, _week_boundary(state, week)),
                    _action("open_period", week, old_period + 1, _week_boundary(state, week)),
                ]
            else:
                boundary_actions = [
                    _action("close_week", week, (week - 1) // 4 + 1, _week_boundary(state, week))
                ]
            for action in boundary_actions:
                action["result"] = _apply_action(preview, action)
                actions.append(action)
            for loan_id, loan in sorted(
                preview["loans"].items(), key=lambda item: item[1]["order"]
            ):
                if loan["status"] == "open" and week > loan["created_week"]:
                    action = _action(
                        "loan_due", week, (week - 1) // 4 + 1, _week_boundary(state, week)
                    )
                    action["loan_id"] = loan_id
                    action["result"] = _apply_loan_due(preview, action)
                    actions.append(action)
            week += 1
    return {"event_type": "cron", "occurred_at": now, "payload": {"actions": actions}}


def build_travel_allocation_event(state: dict, request: dict, now: int) -> dict:
    _require_active_period(state, now)
    amount = request["amount_cents"]
    if type(amount) is not int or amount <= 0:
        raise DomainError("INVALID_AMOUNT", "amount_cents must be positive integer cents")
    return {
        "event_type": "travel_allocate",
        "occurred_at": now,
        "amount_cents": amount,
        "entity_id": f"travel:{request['entry_id']}",
        "note": request.get("note", ""),
        "payload": {},
    }


def build_travel_settlement_event(state: dict, travel_id: str, now: int) -> dict:
    _require_active_period(state, now)
    travel = state["travels"].get(travel_id)
    if not travel:
        raise DomainError("TRAVEL_NOT_FOUND", "travel not found", 404)
    if travel["status"] != "open":
        raise DomainError("TRAVEL_CLOSED", "travel is already settled", 409)
    return {
        "event_type": "travel_settle",
        "occurred_at": now,
        "entity_id": travel_id,
        "payload": {},
    }


def build_transaction_event(state: dict, request: dict, now: int) -> dict:
    _require_active_period(state, now)
    amount = request["amount_cents"]
    if type(amount) is not int or amount <= 0:
        raise DomainError("INVALID_AMOUNT", "amount_cents must be positive integer cents")
    channel = request["channel"]
    if channel not in {"normal", "loan", "travel"}:
        raise DomainError("UNSUPPORTED_CHANNEL", "unsupported transaction channel")
    entity_id = None
    if channel == "normal":
        if amount > state["pool_cents"]:
            raise DomainError("INSUFFICIENT_POOL", "period pool is insufficient", 409)
    elif channel == "loan":
        outstanding = sum(
            loan["principal_remaining_cents"] for loan in state["loans"].values()
        )
        if outstanding + amount > state["config"]["loan_cap"]:
            raise DomainError("LOAN_CAP_EXCEEDED", "outstanding principal exceeds loan_cap", 409)
        entity_id = f"loan:{request['entry_id']}"
    else:
        entity_id = request.get("travel_id")
        travel = state["travels"].get(entity_id)
        if not travel:
            raise DomainError("TRAVEL_NOT_FOUND", "travel not found", 404)
        if travel["status"] != "open":
            raise DomainError("TRAVEL_CLOSED", "travel is already settled", 409)
    return {
        "event_type": "transaction",
        "occurred_at": now,
        "amount_cents": amount,
        "channel": channel,
        "category": request["category"],
        "entity_id": entity_id,
        "note": request.get("note", ""),
        "payload": {},
    }


def _positive_amount(amount: int) -> int:
    if type(amount) is not int or amount <= 0:
        raise DomainError("INVALID_AMOUNT", "amount_cents must be positive integer cents")
    return amount


def _nonzero_amount(amount: int) -> int:
    if type(amount) is not int or amount == 0:
        raise DomainError("INVALID_AMOUNT", "amount_cents must be non-zero integer cents")
    return amount


def _validated_reason(request: dict) -> str:
    reason = request.get("reason", "")
    if not isinstance(reason, str) or not reason.strip():
        raise DomainError("INVALID_REASON", "reason must not be blank")
    return reason.strip()


def _validate_normal_correction_target(state: dict, original: dict) -> dict | None:
    if original["event_type"] != "transaction" or original.get("channel") != "normal":
        raise DomainError(
            "UNSUPPORTED_CORRECTION", "only normal transactions can be corrected", 409
        )
    return state.get("corrections", {}).get(str(original["seq"]))


def _correction_payload(original: dict, reason: str) -> dict:
    return {
        "original_seq": original["seq"],
        "original_amount_cents": original["amount_cents"],
        "original_occurred_at": original["occurred_at"],
        "reason": reason,
    }


def validate_correction_reference(event: dict, previous_events: dict[int, dict]) -> None:
    if event["event_type"] not in {"transaction_reverse", "transaction_refund"}:
        return
    payload = event.get("payload", {})
    original_seq = payload.get("original_seq")
    original = previous_events.get(original_seq) if type(original_seq) is int else None
    if (
        original is None
        or original["event_type"] != "transaction"
        or original.get("channel") != "normal"
    ):
        raise DomainError(
            "REPLAY_MISMATCH", "correction target is not an earlier normal transaction", 500
        )
    if (
        payload.get("original_amount_cents") != original["amount_cents"]
        or payload.get("original_occurred_at") != original["occurred_at"]
        or event.get("channel") != "normal"
        or event.get("category") != original["category"]
        or event.get("entity_id") != original.get("entity_id")
        or event.get("note") != payload.get("reason")
    ):
        raise DomainError(
            "REPLAY_MISMATCH", "correction details do not match original transaction", 500
        )


def build_transaction_reverse_event(
    state: dict, original: dict, request: dict, now: int
) -> dict:
    _require_active_period(state, now)
    reason = _validated_reason(request)
    correction = _validate_normal_correction_target(state, original)
    if correction and correction["reversed"]:
        raise DomainError("ALREADY_REVERSED", "transaction is already reversed", 409)
    if correction and correction["refunded_cents"]:
        raise DomainError(
            "TRANSACTION_REFUNDED", "refunded transaction cannot be reversed", 409
        )
    return {
        "event_type": "transaction_reverse",
        "occurred_at": now,
        "amount_cents": original["amount_cents"],
        "channel": "normal",
        "category": original["category"],
        "entity_id": original.get("entity_id"),
        "note": reason,
        "payload": _correction_payload(original, reason),
    }


def build_transaction_refund_event(
    state: dict, original: dict, request: dict, now: int
) -> dict:
    _require_active_period(state, now)
    reason = _validated_reason(request)
    amount = _positive_amount(request["amount_cents"])
    correction = _validate_normal_correction_target(state, original)
    if correction and correction["reversed"]:
        raise DomainError("ALREADY_REVERSED", "transaction is already reversed", 409)
    refunded = correction["refunded_cents"] if correction else 0
    if refunded + amount > original["amount_cents"]:
        raise DomainError(
            "REFUND_EXCEEDS_ORIGINAL", "cumulative refund exceeds original amount", 409
        )
    return {
        "event_type": "transaction_refund",
        "occurred_at": now,
        "amount_cents": amount,
        "channel": "normal",
        "category": original["category"],
        "entity_id": original.get("entity_id"),
        "note": reason,
        "payload": _correction_payload(original, reason),
    }


def build_net_asset_adjustment_event(state: dict, request: dict, now: int) -> dict:
    _require_initialized(state)
    reason = _validated_reason(request)
    amount = _nonzero_amount(request["amount_cents"])
    return {
        "event_type": "net_asset_adjustment",
        "occurred_at": now,
        "amount_cents": amount,
        "channel": None,
        "category": None,
        "entity_id": None,
        "note": reason,
        "payload": {"reason": reason},
    }


def _apply_transaction(state: dict, event: dict) -> None:
    channel = event["channel"]
    amount = event["amount_cents"]
    category = event["category"]
    if channel == "normal":
        if amount > state["pool_cents"]:
            raise DomainError("INSUFFICIENT_POOL", "period pool is insufficient", 409)
        state["pool_cents"] -= amount
        state["week"]["pool_spent_cents"] += amount
        state["week"]["pacing_delta_cents"] -= amount
    elif channel == "loan":
        outstanding = sum(
            loan["principal_remaining_cents"] for loan in state["loans"].values()
        )
        if outstanding + amount > state["config"]["loan_cap"]:
            raise DomainError("LOAN_CAP_EXCEEDED", "outstanding principal exceeds loan_cap", 409)
        rate = state["config"]["loan_rate"]
        repay_weeks = state["config"]["repay_weeks"]
        interest = _interest_cents(amount, rate)
        state["next_loan_order"] += 1
        state["loans"][event["entity_id"]] = {
            "order": state["next_loan_order"],
            "principal_remaining_cents": amount,
            "principal_schedule": _split_cents(amount, repay_weeks),
            "interest_schedule": _split_cents(interest, repay_weeks),
            "interest_total_cents": interest,
            "next_installment": 0,
            "created_week": state["current_week"],
            "last_due_week": state["current_week"],
            "unpaid_penalty_cents": 0,
            "status": "open",
        }
        state["period_stats"]["loan_cents"] += amount
    elif channel == "travel":
        travel = state["travels"].get(event["entity_id"])
        if not travel:
            raise DomainError("TRAVEL_NOT_FOUND", "travel not found", 404)
        if travel["status"] != "open":
            raise DomainError("TRAVEL_CLOSED", "travel is already settled", 409)
        travel["spent_cents"] += amount
        return
    else:
        raise DomainError("UNSUPPORTED_CHANNEL", "unsupported transaction channel")
    state["net_assets_cents"] -= amount
    state["week"][f"{category}_cents"] += amount
    state["period_stats"][f"{category}_cents"] += amount


def _validate_correction_event(state: dict, event: dict) -> None:
    _require_initialized(state)
    payload = event["payload"]
    reason = _validated_reason(payload)
    original_seq = payload.get("original_seq")
    if (
        type(original_seq) is not int
        or original_seq <= 0
        or event.get("channel") != "normal"
        or event.get("category") not in {"food", "other"}
        or event.get("note") != reason
    ):
        raise DomainError("REPLAY_MISMATCH", "invalid correction event", 500)


def _correction_record(state: dict, event: dict) -> dict:
    payload = event["payload"]
    original_amount = payload.get("original_amount_cents")
    if type(original_amount) is not int or original_amount <= 0:
        raise DomainError("REPLAY_MISMATCH", "invalid original amount", 500)
    corrections = state.setdefault("corrections", {})
    key = str(payload["original_seq"])
    record = corrections.get(key)
    if record is None:
        record = {
            "original_amount_cents": payload["original_amount_cents"],
            "reversed": False,
            "refunded_cents": 0,
        }
        corrections[key] = record
    elif record["original_amount_cents"] != payload["original_amount_cents"]:
        raise DomainError(
            "REPLAY_MISMATCH", "correction does not match original amount", 500
        )
    return record


def _apply_transaction_reverse(state: dict, event: dict) -> None:
    _validate_correction_event(state, event)
    _positive_amount(event["amount_cents"])
    payload = event["payload"]
    if event["amount_cents"] != payload["original_amount_cents"]:
        raise DomainError(
            "REPLAY_MISMATCH", "reversal must match original amount", 500
        )
    record = _correction_record(state, event)
    if record["reversed"]:
        raise DomainError("ALREADY_REVERSED", "transaction is already reversed", 409)
    if record["refunded_cents"]:
        raise DomainError(
            "TRANSACTION_REFUNDED", "refunded transaction cannot be reversed", 409
        )

    amount = event["amount_cents"]
    state["net_assets_cents"] += amount
    state["pool_cents"] += amount
    record["reversed"] = True

    elapsed = payload["original_occurred_at"] - state["period_start_at"]
    original_week = elapsed // WEEK_SECONDS + 1
    original_period = elapsed // (4 * WEEK_SECONDS) + 1
    category = event["category"]
    if original_period == state["current_period"]:
        state["period_stats"][f"{category}_cents"] -= amount
    if original_week == state["current_week"]:
        state["week"][f"{category}_cents"] -= amount
        state["week"]["pool_spent_cents"] -= amount
        state["week"]["pacing_delta_cents"] += amount


def _apply_transaction_refund(state: dict, event: dict) -> None:
    _validate_correction_event(state, event)
    _positive_amount(event["amount_cents"])
    record = _correction_record(state, event)
    if record["reversed"]:
        raise DomainError("ALREADY_REVERSED", "transaction is already reversed", 409)
    amount = event["amount_cents"]
    if record["refunded_cents"] + amount > record["original_amount_cents"]:
        raise DomainError(
            "REFUND_EXCEEDS_ORIGINAL", "cumulative refund exceeds original amount", 409
        )
    state["net_assets_cents"] += amount
    state["savings_cents"] += amount
    record["refunded_cents"] += amount


def _apply_net_asset_adjustment(state: dict, event: dict) -> None:
    _require_initialized(state)
    amount = _nonzero_amount(event["amount_cents"])
    reason = _validated_reason(event["payload"])
    if event.get("note") != reason:
        raise DomainError("REPLAY_MISMATCH", "adjustment note does not match reason", 500)
    state["net_assets_cents"] += amount


def _apply_action(state: dict, action: dict) -> dict:
    kind = action["type"]
    if kind == "close_period":
        saved = state["pool_cents"]
        state["savings_cents"] += saved
        state["pool_cents"] = 0
        return {"saved_cents": saved}
    if kind == "open_period":
        period = action["period"]
        config = {
            key: state["config"][key]
            for key in ("period_budget", "fixed_budget", "food_budget", "other_budget")
        }
        state["period_configs"][str(period)] = config
        state["current_period"] = period
        state["current_week"] = action["week"]
        state["pool_cents"] = config["period_budget"] - config["fixed_budget"]
        state["net_assets_cents"] -= config["fixed_budget"]
        state["period_stats"] = {"food_cents": 0, "other_cents": 0, "loan_cents": 0}
        _reset_week(state, action["week"])
        return {
            "fixed_budget_cents": config["fixed_budget"],
            "pool_cents": state["pool_cents"],
        }
    if kind == "close_week":
        state["current_week"] = action["week"]
        _reset_week(state, action["week"])
        return {}
    if kind == "loan_due":
        return _apply_loan_due(state, action)
    raise DomainError("UNKNOWN_ACTION", f"unsupported action: {kind}", 500)


def _apply_recorded_action(state: dict, action: dict) -> None:
    actual = _apply_action(state, action)
    if "result" in action and action["result"] != actual:
        raise DomainError(
            "REPLAY_MISMATCH", "action result does not match state transition", 500
        )


def _apply_loan_due(state: dict, action: dict) -> dict:
    loan = state["loans"][action["loan_id"]]
    week = action["week"]
    if loan["last_due_week"] >= week or loan["status"] != "open":
        return {
            "status": "unchanged",
            "paid_cents": 0,
            "principal_cents": 0,
            "interest_cents": 0,
            "penalty_paid_cents": 0,
            "new_penalty_cents": 0,
        }
    due_count = min(week - loan["created_week"], len(loan["principal_schedule"]))
    paid = loan["next_installment"]
    principal = sum(loan["principal_schedule"][paid:due_count])
    interest = sum(loan["interest_schedule"][paid:due_count])
    penalty = loan["unpaid_penalty_cents"]
    total = principal + interest + penalty
    if state["pool_cents"] >= total:
        state["pool_cents"] -= total
        state["week"]["pool_spent_cents"] += total
        state["week"]["pacing_delta_cents"] -= total
        state["savings_cents"] += interest + penalty
        loan["principal_remaining_cents"] -= principal
        loan["next_installment"] = due_count
        loan["unpaid_penalty_cents"] = 0
        if due_count == len(loan["principal_schedule"]):
            loan["status"] = "settled"
        result_status = "paid"
        new_penalty = 0
    else:
        new_penalty = state["config"]["defer_penalty"]
        loan["unpaid_penalty_cents"] += new_penalty
        result_status = "deferred"
        principal = 0
        interest = 0
        penalty = 0
        total = 0
    loan["last_due_week"] = week
    return {
        "status": result_status,
        "paid_cents": total,
        "principal_cents": principal,
        "interest_cents": interest,
        "penalty_paid_cents": penalty,
        "new_penalty_cents": new_penalty,
    }


def _reset_week(state: dict, week: int) -> None:
    config = state["period_configs"][str(state["current_period"])]
    references = _split_cents(config["period_budget"] - config["fixed_budget"], 4)
    reference = references[(week - 1) % 4]
    state["week"] = {
        "food_cents": 0,
        "other_cents": 0,
        "pool_spent_cents": 0,
        "reference_cents": reference,
        "pacing_delta_cents": reference,
    }


def _split_cents(total: int, parts: int) -> list[int]:
    head, tail = divmod(total, parts)
    return [head] * (parts - 1) + [head + tail]


def _interest_cents(principal: int, rate_basis_points: int) -> int:
    return (principal * rate_basis_points + 5000) // 10000


def _week_boundary(state: dict, week: int) -> int:
    return state["period_start_at"] + (week - 1) * WEEK_SECONDS


def _action(kind: str, week: int, period: int, occurred_at: int) -> dict:
    return {"type": kind, "week": week, "period": period, "occurred_at": occurred_at}


def _require_initialized(state: dict) -> None:
    if not state["initialized"]:
        raise DomainError("NOT_INITIALIZED", "initialize the ledger first", 409)


def _require_active_period(state: dict, now: int) -> None:
    _require_initialized(state)
    if now < state["period_start_at"]:
        raise DomainError("PRESTART", "ledger has not started", 409)
    if state["current_period"] == 0:
        raise DomainError("ALIGNMENT_REQUIRED", "apply due period actions first", 409)
