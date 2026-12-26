import unittest

from ledger.config import DEFAULT_CONFIG, DomainError, canonical_json, validate_config


class ConfigTests(unittest.TestCase):
    def test_defaults_are_integer_cents(self):
        self.assertEqual(DEFAULT_CONFIG["period_budget"], 160000)
        self.assertEqual(DEFAULT_CONFIG["loan_rate"], 2000)
        self.assertEqual(DEFAULT_CONFIG["defer_penalty"], 1000)

    def test_validation_rejects_invalid_values(self):
        with self.assertRaises(DomainError) as caught:
            validate_config({"repay_weeks": 0})
        self.assertEqual(caught.exception.code, "INVALID_CONFIG")
        with self.assertRaises(DomainError):
            validate_config({"fixed_budget": -1})
        with self.assertRaises(DomainError):
            validate_config({"unknown": 1})

    def test_canonical_json_is_stable(self):
        self.assertEqual(canonical_json({"b": 1, "a": 2}), '{"a":2,"b":1}')


if __name__ == "__main__":
    unittest.main()
