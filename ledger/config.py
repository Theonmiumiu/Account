import hashlib
import json


DEFAULT_CONFIG = {
    "period_budget": 160000,
    "food_budget": 100000,
    "other_budget": 40000,
    "fixed_budget": 20000,
    "loan_cap": 50000,
    "loan_rate": 2000,
    "repay_weeks": 4,
    "defer_penalty": 1000,
}


class DomainError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def request_hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def validate_config(changes: dict[str, int]) -> dict[str, int]:
    if not changes:
        raise DomainError("INVALID_CONFIG", "at least one config value is required")
    for key, value in changes.items():
        if key not in DEFAULT_CONFIG or type(value) is not int:
            raise DomainError("INVALID_CONFIG", f"invalid config entry: {key}")
        if key == "repay_weeks" and value <= 0:
            raise DomainError("INVALID_CONFIG", "repay_weeks must be positive")
        if key != "repay_weeks" and value < 0:
            raise DomainError("INVALID_CONFIG", f"{key} cannot be negative")
    return dict(changes)
