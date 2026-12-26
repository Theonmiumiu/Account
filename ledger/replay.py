import hashlib
from collections.abc import Iterable

from ledger.config import canonical_json
from ledger.domain import apply_event, empty_state, validate_correction_reference


def replay(events: Iterable[dict]) -> dict:
    state = empty_state()
    previous_events = {}
    for event in events:
        validate_correction_reference(event, previous_events)
        state = apply_event(state, event)
        if "seq" in event:
            previous_events[event["seq"]] = event
    return state


def state_hash(state: dict) -> str:
    return hashlib.sha256(canonical_json(state).encode()).hexdigest()


def verify_snapshot(events: Iterable[dict], snapshot: dict) -> bool:
    return state_hash(replay(events)) == state_hash(snapshot)
